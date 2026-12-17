"""Owner-bound tape scheduling, normalized chain observations and QQQ quote selection."""
from collections import Counter
from contextlib import closing
from dataclasses import fields
from datetime import datetime
from functools import lru_cache
import json
import sqlite3
import threading
import zlib

from .qqq_levels import Option, Quote, TRADING_TZ, session
from .webull_tape import PURPOSE, capacity

STORE = "qqq-chain-v1"
MAX_BYTES = 64 * 1024**3  # per source
COLUMNS = tuple(f.name for f in fields(Option) if f.name not in {"source", "day", "strike", "side"})


def symbol(row):
    return f"QQQ{row.day:%y%m%d}{row.side}{round(row.strike*1000):08d}"


def save(folder, source, mode, received_ns, codes, rows):
    """One atomic, compressed batch per response or Public sweep, including empty responses."""
    folder.mkdir(parents=True, exist_ok=True)
    capacity(folder)
    payload = dict(columns=("symbol", *COLUMNS), missing=sorted(set(codes)-rows.keys()),
                   rows=[[code, *(getattr(row, k) for k in COLUMNS)] for code, row in rows.items()])
    blob = zlib.compress(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode(), 1)
    with closing(sqlite3.connect(folder/(source+".sqlite3"), timeout=1)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        page = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={MAX_BYTES//page}")
        db.execute("""CREATE TABLE IF NOT EXISTS batches(
            received_ns INTEGER PRIMARY KEY, mode TEXT NOT NULL, requested INTEGER NOT NULL,
            returned INTEGER NOT NULL, payload BLOB NOT NULL)""")
        db.execute("INSERT INTO batches VALUES(?,?,?,?,?)", (received_ns, mode, len(codes), len(rows), blob))


class Book:
    """One exchange day and owner. Consumers copy immutable rows under a short lock."""
    def __init__(self, day):
        self.day = day
        self.start, self.end = session(day)
        self.lock = threading.Lock()
        self.directory = {}
        self.public = {}
        self.webull = {}
        self.pending = {}
        self.polled = {}
        self.core = ()
        self.anchor = None
        self.closed = False

    def observe(self, source, rows, at):
        cache = self.webull if source == "webull" else self.public
        with self.lock:
            for code, row in rows.items():
                old = cache.get(code)
                cache[code] = row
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
                self.pending[code] = (since, max(score, change, 1))

    def consumed(self, code, at):
        with self.lock:
            self.polled[code] = at
            self.pending.pop(code, None)

    def select(self, count, exclude, now, *, burst=False):
        with self.lock:
            candidates = self.pending.copy()
        available = [k for k in candidates if k not in exclude]
        if burst:
            # Largest increases first. Aging gives smaller bursts a turn.
            available.sort(key=lambda k: candidates[k][1]+(now-candidates[k][0])/5, reverse=True)
        else:
            available.sort(key=lambda k: candidates[k][0])
        return available[:count]

    def universe(self):
        with self.lock:
            return sorted(self.directory.keys() | self.public.keys() | self.webull.keys())

    def merge(self, days, fallback, now):
        """Select whole rows. Never present a partial Webull rotation as a complete expiration."""
        with self.lock:
            directory, primary = self.directory, self.webull.copy()
        dates = sorted(set(days) | set(directory.values()))
        result = {}
        by_day = {}
        for code, row in primary.items():
            if (row.quoted and self.start <= row.quoted <= now and now-row.quoted <= 15
                    and row.oi is not None and row.gamma is not None and (row.bid or row.ask)
                    and not (row.bid and row.ask and row.bid > row.ask)):
                by_day.setdefault(row.day, {})[code] = row
        expected = Counter(directory.values())
        for day in dates:
            selected = by_day.get(day, {})
            if day in fallback:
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


def public_sweep(root, owner, chains, received_ns):
    at = received_ns/1e9
    today = datetime.fromtimestamp(at, TRADING_TZ).date()
    rows = {symbol(row): row for group, _ in chains.values() for row in group}
    book(owner, today).observe("public", rows, at)
    save(root/STORE/owner, "public", "session", received_ns, rows, rows)


def midpoint(root, owner, now, future_at=None):
    path = root/PURPOSE/owner/"qqq.sqlite3"
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.2)) as db:
        rows = db.execute("""SELECT bid,ask,provider_time FROM events WHERE kind='quote'
            AND received_ns BETWEEN ? AND ? ORDER BY received_ns DESC LIMIT 32""",
                          (int((now-6)*1e9), int(now*1e9)))
        for row in rows:
            bid, ask, stamp = map(float, row)
            at = stamp/1000
            if not (0 < bid <= ask < 1e4 and ask-bid <= .25 and 0 <= now-at <= 6):
                break
            # ETF ticks can outrun the five-second MNQ publication. Only skip
            # quotes too new for that sample. Basis validates both clocks again.
            if future_at is None or abs(at-future_at) <= 1.5:
                return Quote((bid+ask)/2, at)
            if at < future_at:
                break
    raise ValueError("No recent Webull midpoint")
