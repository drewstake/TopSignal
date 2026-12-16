"""Owner-scoped QQQ option prints. Market data and instrument lookup only."""
import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

import requests

from .probabilistic_shadow import cache_root
from .public_qqq import retry_delay
from .qqq_levels import OSI, TRADING_TZ, session
from .webull_qqq import HOST, headers
from .webull_tape import PURPOSE, FeedFailure, capacity, load_config, numeric, owner_hash, report

CONTRACTS = "/trading/instruments/options/contracts/list"
TICKS = "/market-data/options/ticks/list"
STORE = "webull-qqq-options-v1"
MAX_BYTES = 24 * 1024**3
LIMIT = 1200
SPACING = .25


def symbols(data, day, spot):
    """Keep complete, standard call/put pairs only, sorted nearest first."""
    strikes = defaultdict(lambda: defaultdict(dict))
    for item in data:
        code = item["symbol"]
        match = OSI.fullmatch(code)
        if not match or item["root_symbol"] != "QQQ" or item["underlying_symbol"] != "QQQ":
            continue
        expiry = date.fromisoformat(item["expiration_date"])
        stamp, right, suffix = match.groups()
        strike = int(suffix)/1000
        if (expiry < day or expiry > day+timedelta(days=7) or stamp != expiry.strftime("%y%m%d")
                or Decimal(item["multiplier"]) != 100 or int(suffix) != Decimal(item["strike_price"])*1000
                or item["option_type"] != {"C": "CALL", "P": "PUT"}[right]):
            continue
        strikes[expiry][strike][right] = code
    result = []
    for expiry, width in zip(sorted(strikes), (15, 7)):
        pairs = strikes[expiry]
        ranked = sorted((k for k in pairs if len(pairs[k]) == 2), key=lambda k: (abs(k-spot), k))
        for k in ranked[:width]:
            result.extend((pairs[k]["C"], pairs[k]["P"]))
    if not result:
        raise FeedFailure("no_contracts")
    return result


def reference(path, hours):
    # Use the last observed underlying during the session. On initial enrollment
    # after close the ETF tape may have started late, so permit an after-hours anchor.
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        row = db.execute("""SELECT coalesce(price,bid,ask) FROM events
            WHERE received_ns BETWEEN ? AND ? ORDER BY received_ns DESC LIMIT 1""",
                         (int(hours[0]*1e9), int(hours[1]*1e9))).fetchone()
        if not row:
            row = db.execute("""SELECT coalesce(price,bid,ask) FROM events
                WHERE received_ns>=? ORDER BY received_ns DESC LIMIT 1""",
                             (int((hours[0]-6*3600)*1e9),)).fetchone()
    if not row or not 0 < float(row[0]) < 100000:
        raise FeedFailure("waiting_for_qqq")
    return float(row[0])


class Client:
    def __init__(self, http, stop):
        self.http = http
        self.http.trust_env = False
        self.stop = stop
        self.ready = 0.

    def get(self, cfg, path, query):
        if path not in (CONTRACTS, TICKS):
            raise ValueError("Unsupported request")
        if self.stop.wait(max(0., self.ready-time.monotonic())):
            raise FeedFailure("stopped")
        self.ready = time.monotonic()+SPACING
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        signed = headers(cfg, query, stamp, uuid4().hex, path=path)
        with self.http.get("https://"+HOST+path, headers=signed, params=query,
                           timeout=(2, 4), allow_redirects=False) as response:
            if response.status_code == 429:
                self.ready = time.monotonic()+max(60, retry_delay(response.headers.get("Retry-After")))
            if response.status_code != 200:
                raise FeedFailure("http_"+str(response.status_code))
            return response.json()

    def contracts(self, cfg, day, spot):
        center = round(spot)
        query = dict(
            category="US_OPTION", underlying_symbols="QQQ", start_date=day.isoformat(),
            end_date=(day+timedelta(days=7)).isoformat(),
            strike_price_gte=str(center-10), strike_price_lte=str(center+10))
        rows = []
        for _ in range(4):
            data = self.get(cfg, CONTRACTS, query)
            rows.extend(data["data"])
            key = data.get("pagination_key")
            if not key:
                return symbols(rows, day, spot)
            if not isinstance(key, str) or len(key) > 2048 or key == query.get("pagination_key"):
                break
            query["pagination_key"] = key
        raise FeedFailure("incomplete_chain")

    def prints(self, cfg, code, count):
        data = self.get(cfg, TICKS, dict(category="US_OPTION", symbol=code, count=str(count)))
        if not isinstance(data, dict) or data.get("symbol") != code or str(data.get("delay_minutes")) != "0":
            raise FeedFailure("unverified_feed")
        rows = data["result"]
        if not isinstance(rows, list) or len(rows) > count:
            raise FeedFailure("invalid_window")
        return rows


def prepare(db, folder):
    capacity(folder)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    page = db.execute("PRAGMA page_size").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={MAX_BYTES//page}")
    db.execute("""CREATE TABLE IF NOT EXISTS prints(
        symbol TEXT, trade_ms INTEGER, price TEXT, volume INTEGER, side TEXT, occurrence INTEGER,
        received_ns INTEGER NOT NULL, mode TEXT NOT NULL,
        PRIMARY KEY(symbol,trade_ms,price,volume,side,occurrence)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS polls(
        id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, received_ns INTEGER NOT NULL,
        mode TEXT NOT NULL, returned INTEGER, inserted INTEGER, oldest_ms INTEGER,
        newest_ms INTEGER, window_cut INTEGER NOT NULL)""")


def normalize(rows, hours, received_ns):
    """The API has no execution ID. Preserve multiplicity within each overlap."""
    previous = received_ns//1_000_000 + 5000
    counts = Counter()
    for item in rows:
        stamp = int(item["time"])
        if not 0 < stamp <= previous:
            raise ValueError("Unordered option ticks")
        previous = stamp
        if not hours[0]*1000 <= stamp <= hours[1]*1000:
            continue
        price = format(Decimal(numeric(item["price"])).normalize(), "f")
        volume = Decimal(numeric(item["volume"]))
        side = item.get("side") or ""
        if volume != int(volume) or side not in {"", "B", "S", "G", "L", "N", "NB", "NS"}:
            raise ValueError("Invalid option tick")
        counts[stamp, price, int(volume), side] += 1
    return counts


def poll(db, client, cfg, code, hours, mode):
    last = db.execute("SELECT max(trade_ms) FROM prints WHERE symbol=? AND trade_ms>=?",
                      (code, int(hours[0]*1000))).fetchone()[0]
    limit = 100 if last and mode == "session" else LIMIT
    rows = client.prints(cfg, code, limit)
    if limit < LIMIT and len(rows) == limit and int(rows[-1]["time"]) >= last:
        limit = LIMIT
        rows = client.prints(cfg, code, limit)
    received = time.time_ns()
    counts = normalize(rows, hours, received)
    oldest = min((key[0] for key in counts), default=None)
    newest = max((key[0] for key in counts), default=None)
    cut = len(rows) == limit and oldest is not None and int(rows[-1]["time"]) >= (last or hours[0]*1000)
    with db:
        before = db.total_changes
        db.executemany("""INSERT INTO prints VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT DO NOTHING""", (
            (code, *key, occurrence, received, mode)
            for key, n in counts.items() for occurrence in range(1, n+1)))
        added = db.total_changes-before
        db.execute("""INSERT INTO polls(symbol,received_ns,mode,returned,inserted,oldest_ms,newest_ms,window_cut)
            VALUES(?,?,?,?,?,?,?,?)""", (code, received, mode, len(rows), added, oldest, newest, int(cut)))
    return added, int(cut), newest


def record(stop, path, root):
    health = dict(inserted=0, polls=0, failures=0, window_cuts=0, sweeps=0)
    bound = finished = folder = None
    refresh = 0
    with requests.Session() as http:
        client = Client(http, stop)
        while not stop.is_set():
            now = time.time()
            day = datetime.fromtimestamp(now, TRADING_TZ).date()
            hours = session(day)
            if not hours or now < hours[0] or day == finished:
                stop.wait(5 if hours and 0 < hours[0]-now < 60 else 30)
                continue
            mode = "backfill" if now >= hours[1]+90 else "session"
            try:
                owner = owner_hash(root)
                if bound and owner != bound:
                    raise FeedFailure("owner_changed")
                bound = owner
                folder = root/STORE/owner
                folder.mkdir(parents=True, exist_ok=True)
                cfg = load_config(path, owner)
                if now >= refresh or health.get("mode") != mode or health.get("day") != day.isoformat():
                    spot = reference(root/PURPOSE/owner/"qqq.sqlite3", hours)
                    codes = client.contracts(cfg, day, spot)
                    refresh = now+60
                    health.update(day=day.isoformat(), mode=mode, contracts=len(codes), anchor=spot)
                with closing(sqlite3.connect(folder/"options.sqlite3", timeout=1)) as db:
                    prepare(db, folder)
                    failed = []
                    for i, code in enumerate(codes):
                        if stop.is_set():
                            return
                        if i % 12 == 0:
                            report(folder, health, "collecting")
                        try:
                            added, cut, latest = poll(db, client, cfg, code, hours, mode)
                        except (FeedFailure, KeyError, ValueError, TypeError, InvalidOperation) as exc:
                            if isinstance(exc, FeedFailure) and str(exc) not in {
                                "http_400", "http_404", "http_417", "invalid_window", "unverified_feed"
                            }:
                                raise
                            failed.append(code)
                            health["failures"] += 1
                            continue
                        health["polls"] += 1
                        health["inserted"] += added
                        health["window_cuts"] += cut
                        if latest:
                            health["latest_trade_ms"] = max(latest, health.get("latest_trade_ms", 0))
                health.update(failed_contracts=failed, sweeps=health["sweeps"]+1)
                report(folder, health, "partial" if failed else "closed" if mode == "backfill" else "recording")
                if mode == "backfill" and not failed:
                    finished = day
                if failed:
                    stop.wait(60 if mode == "backfill" or len(failed) == len(codes) else 1)
            except Exception as exc:
                health["failures"] += 1
                state = str(exc) if isinstance(exc, FeedFailure) else "unavailable"
                if isinstance(exc, sqlite3.Error):
                    state = "storage_error"
                if folder:
                    try:
                        report(folder, health, state)
                    except OSError:
                        pass
                stop.wait(60 if state.startswith("http_") or state in {"storage_error", "low_disk"} else 10)


async def supervise():
    status = os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS")
    if not status or not Path(status).is_absolute() or os.getenv("TOPSIGNAL_ENV") != "production":
        return
    path = Path(status).parent.parent/(PURPOSE+".fernet")
    while not await asyncio.to_thread(path.is_file):
        await asyncio.sleep(10)
    stop = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(record, stop, path, cache_root()))
    try:
        await asyncio.shield(worker)
    finally:
        stop.set()
        await worker
