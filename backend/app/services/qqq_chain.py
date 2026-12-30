"""Owner-bound tape scheduling, normalized chain observations and QQQ quote selection."""
from collections import Counter
from contextlib import closing
from dataclasses import fields
from datetime import datetime
from functools import lru_cache
import json
from operator import attrgetter
import sqlite3
import threading
import time
import zlib

from . import collection_wal
from .qqq_levels import Option, Quote, TRADING_TZ, session, wall_window
from .qqq_reconciliation import benchmark
from .webull_tape import PURPOSE, capacity, quotes

STORE = "qqq-chain-v1"
MAX_BYTES = 64 * 1024**3  # per source
COLUMNS = tuple(f.name for f in fields(Option) if f.name not in {"source", "day", "strike", "side"})
values = attrgetter(*COLUMNS)


@lru_cache(maxsize=256)
def prefix(day):
    return f"QQQ{day:%y%m%d}"


def symbol(row):
    return f"{prefix(row.day)}{row.side}{round(row.strike*1000):08d}"


def encode(mode, received_ns, codes, rows, receipts=None):
    payload = dict(columns=("symbol", *COLUMNS), missing=sorted(set(codes)-rows.keys()),
                   rows=[[code, *values(row)] for code, row in rows.items()])
    if receipts:
        payload["receipts_ns"] = {day.isoformat(): stamp for day, stamp in receipts.items()}
    blob = zlib.compress(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode(), 1)
    return received_ns, mode, len(codes), len(rows), blob


def connect(folder, source):
    folder.mkdir(parents=True, exist_ok=True)
    capacity(folder)
    db = sqlite3.connect(folder/(source+".sqlite3"), timeout=1)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        collection_wal.configure(db)
        page = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={MAX_BYTES//page}")
        db.execute("""CREATE TABLE IF NOT EXISTS batches(
            received_ns INTEGER PRIMARY KEY, mode TEXT NOT NULL, requested INTEGER NOT NULL,
            returned INTEGER NOT NULL, payload BLOB NOT NULL)""")
        return db
    except BaseException:
        db.close()
        raise


def persist(db, folder, batches):
    """Group durable commits without combining receipt clocks or losing empty responses."""
    capacity(folder)
    for attempt in range(2):
        try:
            with db:
                db.executemany("INSERT INTO batches VALUES(?,?,?,?,?)", batches)
            return
        except sqlite3.OperationalError as exc:
            if attempt or (getattr(exc, "sqlite_errorcode", 0) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            time.sleep(.05)


def save(folder, source, mode, received_ns, codes, rows, receipts=None):
    batch = encode(mode, received_ns, codes, rows, receipts)
    with closing(connect(folder, source)) as db:
        persist(db, folder, [batch])


def closing_progress(path, state, codes, now, targets=None):
    """Recover post-grace work only. Never restore a quote into a valuation cache."""
    seen, active = set(), {}
    if now < state.end+90 or not path.is_file():
        return seen, active
    expected = set(codes)
    columns = ["symbol", *COLUMNS]
    volume, traded = columns.index("volume"), columns.index("traded")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.25)) as db:
        rows = db.execute("""SELECT received_ns,returned,payload FROM batches
            WHERE mode='backfill' AND received_ns BETWEEN ? AND ?
            ORDER BY received_ns DESC LIMIT 2048""", (int((state.end+90)*1e9), int(now*1e9)))
        for stamp, returned, payload in rows:
            batch = json.loads(zlib.decompress(payload))
            if batch["columns"] != columns or len(batch["rows"]) != returned:
                raise ValueError("Unrecognized closing batch")
            for row in batch["rows"]:
                if not isinstance(row, list) or len(row) != len(columns):
                    raise ValueError("Invalid closing row")
                code = row[0]
                if code not in expected:
                    continue
                seen.add(code)
                if row[volume] or (row[traded] and row[traded] >= state.start):
                    active.setdefault(code, (stamp/1e9, 1))
                    if targets is not None:
                        target = benchmark(row[volume], row[traded], stamp/1e9, state.start, state.end)
                        if target:
                            targets.setdefault(code, target)
            if seen == expected:
                break
    return seen, active


class Book:
    """One exchange day and owner. Consumers copy immutable rows under a short lock."""
    def __init__(self, day):
        self.day = day
        self.start, self.end = session(day)
        self.lock = threading.Lock()
        self.directory = {}
        self.public = {}
        self.webull = {}
        self.receipts = {"webull": {}, "public": {}}
        self.versions = {}
        self.front = set()
        self.walls = ()
        self.pending = {}
        self.volume_base = {"public": {}, "webull": {}}
        self.unread_volume = {}
        self.targets = {}
        self.polled = {}
        self.core = ()
        self.anchor = None
        self.closed = False

    def observe(self, source, rows, at, *, started=None):
        cache = self.webull if source == "webull" else self.public
        clocks = self.receipts[source]
        with self.lock:
            for code, row in rows.items():
                # A late HTTP response can still be archived. It cannot replace
                # a newer request, rewind activity, or enter an earlier decision.
                if at < clocks.get(code, 0):
                    continue
                if source == "webull" and started is not None:
                    if started < self.versions.get(code, 0):
                        continue
                    self.versions[code] = started
                prior_receipt = clocks.get(code, 0)
                clocks[code] = at
                if row.day == self.day:
                    self.front.add(code)
                old = cache.get(code) if prior_receipt >= self.start else None
                cache[code] = row
                # Warm the directory and quote rotation without creating a
                # regular print backlog or using an early volume baseline.
                if at < self.start:
                    continue
                if source == "webull":
                    target = benchmark(row.volume, row.traded, at, self.start, self.end)
                    if target:
                        self.targets[code] = target
                if not row.volume and not (row.traded and row.traded >= self.start):
                    continue
                if at >= self.end+90:
                    self.pending.setdefault(code, (at, 1))
                    continue
                # Never compare volumes from two vendors. A fresh trade or an increase
                # queues a read even if the increase is below the burst threshold.
                change = (row.volume or 0)-(old.volume or 0) if old else 0
                if change <= 0 and old and (row.traded or 0) <= (old.traded or 0):
                    continue
                if not old and code in self.polled and (row.traded or 0) <= self.polled[code]:
                    continue
                since, score = self.pending.get(code, (at, 0))
                # Many small fills can exhaust a tick window without a large
                # single jump. Keep a separate baseline for each feed until a
                # successful poll. The same activity can appear on both feeds.
                if code in self.polled and row.volume is not None:
                    base = old.volume if old and old.volume is not None else row.volume
                    first = self.volume_base[source].setdefault(code, base)
                    self.unread_volume[code] = max(self.unread_volume.get(code, 0), row.volume-first)
                self.pending[code] = (since, max(score, change, 1))

    def consumed(self, code, at, *, requested=None):
        with self.lock:
            self.polled[code] = at
            if requested and any(clocks.get(code, 0) > requested for clocks in self.receipts.values()):
                return  # An observation raced the poll. Preserve its pending work.
            self.pending.pop(code, None)
            self.unread_volume.pop(code, None)
            for values in self.volume_base.values():
                values.pop(code, None)

    def select(self, count, exclude, now, *, burst=False):
        with self.lock:
            candidates = self.pending.copy()
            if burst:
                volume = self.unread_volume.copy()
        available = [k for k in candidates if k not in exclude]
        if burst:
            # Leave most slots for fresh bursts and long waits. A cumulative
            # increase of 600 contracts could fill half the 1,200-print window.
            steady = [k for k in available if volume.get(k, 0) >= 600]
            urgent = sorted(steady, key=volume.get, reverse=True)[:min(3, count)]
            available.sort(key=lambda k: candidates[k][1]+(now-candidates[k][0])/5, reverse=True)
            other = [k for k in available[:count] if k not in urgent]
            return urgent + other[:count-len(urgent)]
        available.sort(key=lambda k: candidates[k][0])
        return available[:count]

    def universe(self):
        with self.lock:
            codes = self.directory.keys() | self.public.keys() | self.webull.keys()
        return sorted(codes)

    def install(self, directory):
        with self.lock:
            self.directory = directory
            self.front.update(code for code, day in directory.items() if day == self.day)

    def priorities(self):
        def candidate(code):
            primary = self.webull.get(code)
            if primary and primary.gamma is not None and primary.oi is not None:
                return primary
            return self.public.get(code) or primary

        with self.lock:
            return {code: (candidate(code), self.pending.get(code)) for code in self.front}, self.walls, self.anchor

    def merge(self, days, fallback, now, *, same_day=False, inputs=None):
        """Select whole rows. Never present a partial Webull rotation as a complete expiration."""
        window = wall_window(now)
        if not window:
            return [], {}
        start = window[0]
        with self.lock:
            directory = self.directory
            clocks = self.receipts["webull"]
            keys = self.front if same_day else self.webull
            primary = {c: self.webull[c] for c in keys if c in self.webull and start <= clocks.get(c, 0) <= now}
        if same_day:
            directory = {code: d for code, d in directory.items() if d == self.day}
            days = [d for d in days if d == self.day]
        if inputs is not None:
            inputs.update({code: row for code, row in primary.items() if row.day == self.day})
        dates = sorted(set(days) | set(directory.values()))
        result = {}
        by_day = {}
        for code, row in primary.items():
            if (row.quoted and start <= row.quoted <= now and now-row.quoted <= 15
                    and row.oi is not None and row.gamma is not None and (row.bid or row.ask)
                    and not (row.bid and row.ask and row.bid > row.ask)):
                by_day.setdefault(row.day, {})[code] = row
        expected = Counter(directory.values())
        for day in dates:
            selected = by_day.get(day, {})
            if day in fallback and getattr(fallback, "receipts", {}).get(day, 0) <= int(now*1e9):
                others, counts = fallback[day]
                combined = {symbol(row): row for row in others}
                counts = counts.copy()
                for code, row in selected.items():
                    if code not in combined:
                        counts[row.side] += 1
                    combined[code] = row
                result[day] = list(combined.values()), counts
            elif expected[day]:
                listed = [code for code, expiry in directory.items() if expiry == day]
                rows = [primary[c] for c in listed if c in primary]
                # During a Public outage require full inventory and broad recent coverage.
                if len(rows) == len(listed) and sum(c in selected for c in listed) >= .9*len(listed):
                    result[day] = rows, Counter(r.side for r in rows)
        return dates, result


@lru_cache(maxsize=2)
def book(owner, day):
    return Book(day)


def public_sweep(root, owner, chains, received_ns, receipts=None):
    at = received_ns/1e9
    today = datetime.fromtimestamp(at, TRADING_TZ).date()
    rows = {symbol(row): row for group, _ in chains.values() for row in group}
    book(owner, today).observe("public", rows, at)
    save(root/STORE/owner, "public", "session", received_ns, rows, rows, receipts)


def match_quote(rows, now, future_at=None, *, nearest=False):
    valid = []
    for bid, ask, stamp, received in rows:
        if received > int(now*1e9):
            continue
        if received < int((now-6)*1e9):
            break
        try:
            bid, ask, at = float(bid), float(ask), float(stamp)/1000
        except (TypeError, ValueError, OverflowError):
            break
        if not (0 < bid <= ask < 1e4 and ask-bid <= .25 and 0 <= now-at <= 6):
            break
        quote = Quote((bid+ask)/2, at, received/1e9)
        if future_at is None:
            return quote
        if abs(at-future_at) <= 1.5:
            if not nearest:
                return quote
            valid.append(quote)
        if at < future_at-1.5:
            break
    if valid:
        return min(valid, key=lambda q: abs(q.at-future_at))
    raise ValueError("No recent Webull midpoint")


def midpoint(root, owner, now, future_at=None):
    window = quotes.recent(owner)
    if window:
        # Do not skip a newly crossed or invalid book by consulting older disk data.
        return match_quote(window, now, future_at, nearest=True)
    path = root/PURPOSE/owner/"qqq.sqlite3"
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.2)) as db:
        rows = db.execute("""SELECT bid,ask,provider_time,received_ns FROM events WHERE kind='quote'
            AND received_ns BETWEEN ? AND ? ORDER BY received_ns DESC LIMIT 32""",
                          (int((now-6)*1e9), int(now*1e9)))
        return match_quote(rows, now, future_at)
