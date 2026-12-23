"""Independent Webull option snapshot rotation and paged contract directory."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from itertools import islice
from datetime import date, datetime, timezone
from decimal import Decimal
import sqlite3
import threading
import time
from uuid import uuid4
import zlib

import requests

from . import context_feed
from .public_qqq import retry_delay
from .qqq_chain import STORE, book, closing_progress, save
from .qqq_health import directory as listing, health, snapshots
from .qqq_writer import SnapshotWriter
from .webull_rotation import PriorityRotation
from .qqq_levels import OSI, TRADING_TZ, Option, greek, optional, session, signed_delta, size
from .webull_qqq import HOST, PATH, headers
from .webull_tape import FeedFailure, load_config, owner_hash, report

LIST = "/trading/instruments/options/contracts/list"


def snapshot(raw, requested, now):
    code = raw["symbol"]
    match = OSI.fullmatch(code)
    if not match or code not in requested or str(raw.get("delay_minutes")) != "0":
        raise ValueError("Unverified contract")
    expiry, side, strike = match.groups()
    day = datetime.strptime(expiry, "%y%m%d").date()
    raw_oi = raw.get("open_interest")
    oi = size(raw_oi)
    if (oi is None and raw_oi not in ("", None)) or Decimal(raw["strike_price"])*1000 != int(strike):
        raise ValueError("Invalid contract fields")
    def clock(key):
        stamp = optional(raw.get(key), 1e14)
        return stamp/1000 if stamp and stamp/1000 <= now+2 else None
    bid, ask = (optional(raw.get(k), 1e4, zero=True) for k in ("bid", "ask"))
    quote = clock("quote_time")
    if not (bid or ask) or (bid and ask and bid > ask):
        quote = None
    return Option(side, day, int(strike)/1000, oi, optional(raw.get("gamma"), 10, zero=True),
                  optional(raw.get("imp_vol"), 6), quote, signed_delta(raw.get("delta"), side),
                  size(raw.get("volume")), optional(raw.get("price"), 1e4), clock("last_trade_time"),
                  bid, ask, quote if bid else None, quote if ask else None, "webull",
                  size(raw.get("bid_size")), size(raw.get("ask_size")),
                  *(greek(raw.get(k)) for k in ("theta", "vega", "rho")))


def parse(raw, codes, now):
    if not isinstance(raw, list) or len(raw) > len(codes):
        raise ValueError("Invalid batch")
    rows = {}
    for item in raw:
        try:
            row = snapshot(item, codes, now)
        except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
            continue
        code = item["symbol"]
        if code in rows:
            raise ValueError("Repeated snapshot")
        rows[code] = row
    return rows


def listed(raw, day):
    code = raw["symbol"]
    match = OSI.fullmatch(code)
    expiry = date.fromisoformat(raw["expiration_date"])
    if (match and raw["root_symbol"] == raw["underlying_symbol"] == "QQQ"
            and expiry >= day and match[1] == expiry.strftime("%y%m%d")
            and Decimal(raw["multiplier"]) == 100 and Decimal(raw["strike_price"])*1000 == int(match[3])
            and raw["option_type"] == {"C": "CALL", "P": "PUT"}[match[2]]):
        return code, expiry


class Rotation:
    """Alternate a fast front expiration with a full fair pass, including quiet contracts."""
    def __init__(self):
        self.fast, self.wide = deque(), deque()
        self.fast_turn = True
        self.passes = 0
        self.turn = 0
        self.fast_weight = 1
        self.started = None

    def resume(self, path, state, now, receipts):
        codes = state.universe()
        try:
            seen, active = closing_progress(path, state, codes, now)
        except (OSError, sqlite3.Error, zlib.error, KeyError, TypeError, ValueError):
            # A fresh pass can still succeed if the old archive was unreadable.
            receipts["resume_failed"] = True
            return
        if not seen:
            return
        # The trade reader independently excludes successful closing polls.
        # A crash between the snapshot and the poll must not lose its activity.
        with state.lock:
            for code, activity in active.items():
                state.pending.setdefault(code, activity)
        self.wide.extend(c for c in codes if c not in seen)
        self.passes = 1
        receipts.update(resumed=len(seen), contracts=len(seen), pass_number=1, remaining=len(self.wide))

    def next(self, state, backfill):
        if not self.wide:
            codes = state.universe()
            if not codes:
                return []
            self.wide.extend(codes)
            self.passes += 1
        if backfill:
            return list(islice(self.wide, 20))
        if not self.fast:
            codes = state.universe()
            front = [c for c in codes if c[:9] == codes[0][:9]]
            self.fast.extend(dict.fromkeys((*state.core, *front)))
            # Aim for a fresh front expiry within the 15 s valuation limit.
            # Even during slow responses, give the wider chain at least one in four starts.
            now = time.monotonic()
            if self.started is not None:
                elapsed = now-self.started
                if elapsed > 13:
                    self.fast_weight = min(3, self.fast_weight+1)
                elif elapsed < 9:
                    self.fast_weight = max(1, self.fast_weight-1)
            self.started = now
        queue = self.fast if self.fast_turn else self.wide
        return list(islice(queue, 20))

    def advance(self, count, backfill):
        target = self.wide if backfill or not self.fast_turn else self.fast
        for _ in range(count):
            target.popleft()
        self.turn = (self.turn+1) % (self.fast_weight+1)
        self.fast_turn = self.turn < self.fast_weight


class ReceiptClock:
    """Admit decoded snapshots at distinct real clock readings (SQLite primary key)."""
    def __init__(self):
        self.lock = threading.Lock()
        self.last = 0

    def __call__(self):
        with self.lock:
            # Windows Python 3.12 can give two completions the same 15.6 ms
            # tick. Wait for the OS clock, never invent an earlier/later stamp.
            for _ in range(50):
                now = time.time_ns()
                if now > self.last:
                    self.last = now
                    return now
                time.sleep(.002)
            raise FeedFailure("local_clock")


def get(http, stop, gate, cfg, endpoint, query, *, clock=None):
    if not gate.admit(stop):
        raise FeedFailure("stopped")
    started = gate.clock()
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        signed = headers(cfg, query, stamp, uuid4().hex, path=endpoint)
        with http.get("https://"+HOST+endpoint, params=query, headers=signed,
                      timeout=(2, 4), allow_redirects=False) as response:
            if response.status_code != 200:
                retry = max(60, retry_delay(response.headers.get("Retry-After"))) if response.status_code == 429 else 0
                raise FeedFailure("http_"+str(response.status_code), retry)
            raw = response.json()
            received = clock() if clock else time.time_ns()
    except Exception as exc:
        gate.finish(started, str(exc) if isinstance(exc, FeedFailure) else "unavailable",
                    getattr(exc, "retry", 0))
        raise
    gate.finish(started)
    return raw, received, started


def pipeline(stop, root, owner, state, cfg, folder, receipts):
    """The dispatcher never waits on a different batch's HTTP response or SQLite commit."""
    scheduler = PriorityRotation()
    clock = ReceiptClock()
    local = threading.local()
    pending = {}
    streak = 0
    verify_at = ready = 0.
    with ExitStack() as sessions, SnapshotWriter(folder.parent) as writer, ThreadPoolExecutor(
            max_workers=3, thread_name_prefix="qqq-snapshot") as pool:
        def fetch(codes):
            if not hasattr(local, "http"):
                local.http = sessions.enter_context(requests.Session())
                local.http.trust_env = False
            query = dict(category="US_OPTION", symbols=",".join(codes))
            raw, received, started = get(local.http, stop, snapshots, cfg, PATH, query, clock=clock)
            return parse(raw, codes, received/1e9), received, started

        while True:
            running = not stop.is_set() and time.time() < state.end+90
            now = snapshots.clock()
            if running and now >= verify_at:
                if owner_hash(root) != owner:
                    raise FeedFailure("owner_changed")
                verify_at = now+5
            if running and now >= ready and len(pending) < 3:
                codes = scheduler.next(state, owner, now, time.time())
                if codes:
                    pending[pool.submit(fetch, codes)] = codes
                    # Leave a slot for a slow response. The endpoint itself
                    # enforces every start, including 429 and repair traffic.
                    ready = now+60/snapshots.target
                else:
                    ready = now+.1
            if not pending:
                if not running:
                    break
                snapshots.wait(stop, min(1., max(0., ready-snapshots.clock())))
                continue
            timeout = None if len(pending) == 3 or not running else max(0., ready-snapshots.clock())
            finished, _ = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            for task in finished:
                codes = pending.pop(task)
                try:
                    rows, received, started = task.result()
                except Exception as exc:
                    scheduler.complete(codes, {}, state.day)
                    if stop.is_set():
                        continue
                    receipts["failures"] += 1
                    streak += 1
                    delay = max(getattr(exc, "retry", 0), min(30, .5*2**min(streak-1, 6)))
                    ready = max(ready, snapshots.clock()+delay)
                    health.scanner = dict(scheduler.stats(), failures=receipts["failures"], retry=delay)
                    report(folder, receipts, str(exc) if isinstance(exc, FeedFailure) else "unavailable")
                    continue
                # A one-off damaged row can be repaired promptly. Do not
                # hammer series with persistently unknown daily OI or Greeks.
                incomplete = {code for code, row in rows.items()
                              if (row.gamma is None or row.oi is None or not row.quoted)
                              and (prior := state.webull.get(code)) is not None
                              and prior.gamma is not None and prior.oi is not None and prior.quoted}
                scheduler.complete(codes, rows, state.day, snapshots.clock(), incomplete)
                streak = 0
                state.observe("webull", rows, received/1e9, started=started)
                if context_feed.active:
                    core = set(state.core) | set(state.walls)
                    observed = {k: v for k, v in rows.items() if k in core}
                    if observed:
                        context_feed.offer(owner, "snapshots", "QQQ", received/1e9, observed)
                writer.submit(received, codes, rows)
                receipts["batches"] += 1
                receipts["returned"] += len(rows)
                receipts["missing"] += len(codes)-len(rows)
                stats = scheduler.stats()
                stats.update(pending=writer.queue.qsize(), recorded=writer.saved, archive_lost=writer.failed,
                             failures=receipts["failures"], missing=receipts["missing"], at=received/1e9)
                health.scanner = stats
                if receipts["batches"] % 40 == 1:
                    receipts.update(contracts=len(state.webull), **stats)
                    report(folder, dict(receipts, health=health.view(), commits=list(health.commits)),
                           "storage_error" if writer.failed else "collecting")
    receipts.update(recorded=writer.saved, archive_lost=writer.failed, pending=0)
    report(folder, dict(receipts, health=health.view(), commits=list(health.commits)),
           "storage_error" if writer.failed else "drained")


def scan(stop, path, root, *, directory=False):
    """Independent endpoint budgets. Keep directory lookup off the quote and print threads."""
    endpoint = LIST if directory else PATH
    bound = day = done = None
    failures = 0
    with requests.Session() as http:
        http.trust_env = False
        while not stop.is_set():
            now = time.time()
            today = datetime.fromtimestamp(now, TRADING_TZ).date()
            hours = session(today)
            if not hours or now < hours[0]-(120 if directory else 0) or done == today:
                stop.wait(5 if hours and 0 < hours[0]-now < 180 else 30)
                continue
            backfill = now >= hours[1]+90
            folder = None
            try:
                owner = owner_hash(root)
                if bound and owner != bound:
                    raise FeedFailure("owner_changed")
                bound = owner
                state = book(owner, today)
                if day != today:
                    day = today
                    rotation = Rotation()
                    receipts = dict(day=day.isoformat(), batches=0, returned=0, missing=0, failures=0)
                    cfg = load_config(path, owner)
                folder = root/STORE/owner/("directory" if directory else "snapshots")
                folder.mkdir(parents=True, exist_ok=True)
                if directory:
                    if backfill and state.directory and state.closed:
                        done = day
                        continue
                    query = dict(category="US_OPTION", underlying_symbols="QQQ")
                    inventory = {}
                else:
                    if not backfill and state.front:
                        receipts["mode"] = "session"
                        pipeline(stop, root, owner, state, cfg, folder, receipts)
                        continue
                    if backfill and not state.directory:
                        stop.wait(1)
                        continue
                    if backfill and receipts.get("mode") != "backfill":
                        rotation = Rotation()
                        if not receipts["batches"]:
                            rotation.resume(folder.parent/"webull.sqlite3", state, now, receipts)
                            if receipts.get("resumed") and not rotation.wide:
                                receipts["mode"] = "backfill"
                                report(folder, receipts, "closed")
                                state.closed = True
                                done = day
                                continue
                    codes = rotation.next(state, backfill)
                    if not codes:
                        stop.wait(1)
                        continue
                    query = dict(category="US_OPTION", symbols=",".join(codes))
                receipts["mode"] = "backfill" if backfill else "session"
                for page in range(150):
                    try:
                        raw, received, _ = get(http, stop, listing if directory else snapshots, cfg, endpoint, query)
                        failures = 0
                    except FeedFailure as exc:
                        if directory or str(exc) not in ("http_400", "http_404", "http_417"):
                            raise
                        raw, received = [], time.time_ns()
                        receipts["failures"] += 1
                    if not directory:
                        rows = parse(raw, codes, received/1e9)
                        state.observe("webull", rows, received/1e9)
                        if not backfill and context_feed.active:
                            context_feed.offer(owner, "snapshots", "QQQ", received/1e9,
                                               {k: v for k, v in rows.items() if k in state.core})
                        save(root/STORE/owner, "webull", receipts["mode"], received, codes, rows)
                        rotation.advance(len(codes), backfill)
                        receipts["batches"] += 1
                        receipts["returned"] += len(rows)
                        receipts["missing"] += len(codes)-len(rows)
                        receipts.update(contracts=len(state.webull)+receipts.get("resumed", 0),
                                        pass_number=rotation.passes,
                                        remaining=len(rotation.wide))
                        if backfill and not rotation.wide:
                            done = day
                            state.closed = True
                        if receipts["batches"] % 20 == 1 or done == day:
                            result = "partial" if receipts["missing"] else "closed"
                            report(folder, receipts, result if done == day else "collecting")
                        break
                    for item in raw["data"]:
                        pair = listed(item, day)
                        if pair:
                            inventory[pair[0]] = pair[1]
                    # Early pages can seed polling but never authorize a
                    # Webull-only publication before pagination is complete.
                    with state.lock:
                        state.front.update(c for c, d in inventory.items() if d == day)
                    key = raw.get("pagination_key")
                    if not key and inventory:
                        state.install(inventory)
                        receipts.update(contracts=len(inventory), expirations=len(set(inventory.values())),
                                        pages=page+1)
                        report(folder, receipts, "ready")
                        if backfill:
                            done = day
                        else:
                            stop.wait(600)
                        break
                    if not isinstance(key, str) or not key or len(key) > 2048 or key == query.get("pagination_key"):
                        raise FeedFailure("incomplete_chain")
                    query["pagination_key"] = key
                else:
                    raise FeedFailure("incomplete_chain")
            except Exception as exc:
                if folder:
                    receipts["failures"] += 1
                    try:
                        report(folder, receipts, str(exc) if isinstance(exc, FeedFailure) else "unavailable")
                    except OSError:
                        pass
                if not folder:
                    day = None
                failures += 1
                stop.wait(max(getattr(exc, "retry", 0), min(30, 2**min(failures-1, 5))))
