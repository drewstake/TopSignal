"""Observer only. No broker, account selection, new authentication or strategy callbacks."""
import asyncio
from contextlib import closing
from datetime import datetime
import re
import shutil
import sqlite3
import threading
import time

import requests

from .qqq_health import Endpoint
from .qqq_levels import Basis, CONTRACT, EQUITY_CLOSE_LEAD, Quote, TRADING_TZ, mapped, number, parse_chain, session
from .webull_chain import get
from .webull_tape import PURPOSE, load_config, owner_hash, report

STORE = "spy-walls-v1"
DEPTH = "/market-data/stocks/depths/list"
QUERY = dict(symbol="SPY", category="US_STOCK", depth="1", overnight_required="false")
SPY = dict(symbol="SPY", type="EQUITY")
LIMIT = 2 * 1024**3
FLOOR = 10 * 1024**3


def active_day(now):
    day = datetime.fromtimestamp(now, TRADING_TZ).date()
    hours = session(day)
    if hours and hours[0] <= now < hours[1]-EQUITY_CLOSE_LEAD:
        return day


def midpoint(raw, received):
    at = number(raw["quote_time"], 1e14)/1000
    bid, ask = (number(raw[key][0]["price"], 1e4) for key in ("bids", "asks"))
    if (raw["symbol"] != "SPY" or str(raw.get("delay_minutes", 0)) != "0"
            or not 0 <= received-at <= 2 or not 0 <= ask-bid <= .05
            or not active_day(at) or active_day(received) != active_day(at)):
        raise ValueError("Unusable SPY quote")
    return at, bid, ask


def rank(raw, received, spot):
    """At one spot and expiry all series share the same positive dollar conversion."""
    day = active_day(received)
    if not day:
        raise ValueError("Outside SPY session")
    rows, counts = parse_chain(raw, day, underlying="SPY")
    if counts["invalid"]:
        raise ValueError("Incomplete SPY chain")
    start = session(day)[0]
    valid = [r for r in rows if r.oi is not None and r.gamma is not None and r.quoted
             and 0 <= received-r.quoted <= 15 and r.quoted >= start]
    # Public can omit Greeks on distant series. Require fresh coverage on both
    # sides near spot and never infer a zero from an absent wall.
    walls = []
    for side in "CP":
        near = [r for r in rows if r.side == side and abs(r.strike-spot) <= spot*.01]
        used = [r for r in valid if r.side == side]
        if len(near) < 5 or sum(abs(r.strike-spot) <= spot*.01 for r in used) < .9*len(near):
            raise ValueError("Insufficient near-spot coverage")
        best = min((r for r in used if r.oi and r.gamma),
                   key=lambda r: (-r.gamma*r.oi, abs(r.strike-spot), r.strike))
        walls.append(best.strike)
    return (*walls, min(r.quoted for r in valid)+30, len(valid), len(rows))


def open_store(folder):
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < FLOOR:
        raise OSError("SPY study capacity floor")
    db = sqlite3.connect(folder/"study.sqlite3", timeout=.25)
    try:
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise OSError("SPY study WAL unavailable")
        db.execute("PRAGMA synchronous=FULL")
        db.execute(f"PRAGMA max_page_count={LIMIT//db.execute('PRAGMA page_size').fetchone()[0]}")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS walls(
              available REAL PRIMARY KEY, received REAL, spot REAL, call REAL, put REAL,
              expiry REAL, used INTEGER, total INTEGER);
            CREATE TABLE IF NOT EXISTS quotes(
              received REAL PRIMARY KEY, provider REAL, bid REAL, ask REAL, publication REAL);
        """)
        return db
    except Exception:
        db.close()
        raise


class Study:
    def __init__(self):
        self.stats = dict(quotes=0, chains=0, chain_errors=0, quote_errors=0, storage_errors=0)
        self.stop = threading.Event()
        self.depth = Endpoint(300, 120, precise=True)
        self.public = Endpoint(600, 6)
        self.wall = self.spot = None
        self.quotes = ()
        self.published = None
        self.basis = Basis()
        self.projection = None

    def project(self, contract, future, now):
        # Match by provider time. The recorder can publish several seconds after
        # the book tick, so the most recent SPY midpoint isn't always the match.
        spot = min(self.quotes, key=lambda q: abs(q.at-future.at))
        ratio = self.basis.update(contract, spot, future, now)
        self.projection = (contract, min(spot.at, future.at), ratio)

    async def follow_delivery(self, status, root, owner):
        from .qqq_collector import recorder
        previous = None
        while True:
            try:
                if self.spot and active_day(time.time()):
                    contract, future = await asyncio.to_thread(recorder, status, root, owner)
                    key = (contract, future.received)
                    if key != previous or not self.projection:
                        self.project(contract, future, time.time())
                        previous = key
                else:
                    self.projection = None
            except Exception:
                # A missing basis must never interrupt the raw research capture.
                self.projection = None
            await asyncio.sleep(2)

    def chart(self, contract, now):
        day, wall, quotes = active_day(now), self.published, self.quotes
        if not day:
            return dict(status="closed", server_time=now)
        unavailable = dict(status="unavailable", server_time=now)
        if not self.projection or not wall or wall != self.wall or not self.spot or not quotes:
            return unavailable
        delivery, paired, ratio = self.projection
        if CONTRACT.fullmatch(contract)[1] != CONTRACT.fullmatch(delivery)[1]:
            return unavailable
        start, close = session(day)
        expires = min(wall[5], paired+15, quotes[-1].at+8, close-EQUITY_CLOSE_LEAD)
        if not (start <= min(paired, wall[0]) and max(paired, wall[0], quotes[-1].at) <= now < expires):
            return unavailable
        return dict(status="live", server_time=now, contract=delivery, expires=expires,
                    available=wall[0], ratio=ratio,
                    walls=[dict(side=side, strike=strike, price=mapped(strike, ratio))
                           for side, strike in zip("CP", wall[3:5])])

    async def refresh(self, collector):
        while True:
            now, client = time.time(), collector.public_client
            day, spot = active_day(now), self.spot
            if (not day or not spot or not 0 <= now-spot[0] <= 2 or not client
                    or not client.token or not client.path or client.paused
                    or not client.retry_at <= time.monotonic() < client.renew):
                await asyncio.sleep(.5)
                continue
            try:
                answer = await client.request(client.path+"option-chain",
                                              dict(instrument=SPY, expirationDate=day.isoformat()),
                                              timed=True, research=self.public)
                if answer is None:
                    await asyncio.sleep(.2)
                    continue
                raw, ns = answer
                spot = self.spot
                if not spot or not 0 <= time.time()-spot[0] <= 2 or active_day(spot[0]) != day:
                    raise ValueError("Missing SPY midpoint")
                levels = await asyncio.to_thread(rank, raw, ns/1e9, spot[1])
                now = time.time()
                if not ns/1e9 <= now < levels[2] or active_day(now) != day:
                    raise ValueError("Stale SPY chain")
                self.wall = (now, ns/1e9, spot[1], *levels)
                self.stats.update(chains=self.stats["chains"]+1, last_chain=now)
                delay = 10
            except Exception as exc:
                self.wall = None
                self.stats["chain_errors"] += 1
                delay = max(10, getattr(exc, "retry", 0))
            await asyncio.sleep(delay)

    def record(self, root, owner, path):
        folder = root/STORE/owner
        while not self.stop.is_set():
            try:
                if owner_hash(root) != owner:
                    raise ValueError("Recorder owner changed")
                with closing(open_store(folder)) as db, requests.Session() as http:
                    http.trust_env = False
                    self.poll(db, http, folder, owner, path)
            except Exception:
                self.spot = None
                self.stats["storage_errors"] += 1
                try:
                    report(folder, self.stats, "unavailable")
                except OSError:
                    pass
                self.stop.wait(30)

    def poll(self, db, http, folder, owner, path):
        checkpoint = 0
        day = cfg = None
        while not self.stop.is_set():
            now = time.time()
            today = active_day(now)
            if now >= checkpoint:
                if shutil.disk_usage(folder).free < FLOOR or owner_hash(folder.parents[1]) != owner:
                    raise OSError("Study unavailable")
                recent = now-self.stats.get("last_quote", 0) <= 3 and self.wall and now < self.wall[5]
                report(folder, self.stats, ("recording" if recent else "waiting") if today else "closed")
                checkpoint = now+(5 if today else 60)
            if not today:
                self.stop.wait(2)
                continue
            try:
                if day != today:
                    cfg = load_config(path, owner)
                    day = today
                raw, ns, _ = get(http, self.stop, self.depth, cfg, DEPTH, QUERY)
                received = ns/1e9
                at, bid, ask = midpoint(raw, received)
                self.spot = (at, (bid+ask)/2)
            except Exception as exc:
                self.spot = None
                self.stats["quote_errors"] += 1
                day = None
                self.stop.wait(max(1, getattr(exc, "retry", 0)))
                continue
            wall = self.wall
            if not wall or not wall[0] <= received < wall[5]:
                wall = None
            with db:
                if wall:
                    db.execute("INSERT OR IGNORE INTO walls VALUES (?,?,?,?,?,?,?,?)", wall)
                db.execute("INSERT INTO quotes VALUES (?,?,?,?,?)", (received, at, bid, ask, wall and wall[0]))
            # Publish only committed observations. Swap immutable tuples across threads.
            self.quotes = (*self.quotes[-17:], Quote((bid+ask)/2, at, received))
            self.published = wall
            self.stats.update(quotes=self.stats["quotes"]+1, last_quote=received)


async def capture(collector, root, owner, status):
    if not re.fullmatch("[a-f0-9]{64}", owner):
        return
    study = Study()
    task = asyncio.create_task(asyncio.to_thread(study.record, root, owner, status.parent.parent/(PURPOSE+".fernet")))
    projection = asyncio.create_task(study.follow_delivery(status, root, owner))
    collector.spy_study = (owner, study)
    try:
        await study.refresh(collector)
    finally:
        collector.spy_study = None
        study.stop.set()
        projection.cancel()
        await asyncio.gather(projection, return_exceptions=True)
        await task
