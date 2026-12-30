"""One owner-scoped, production-only observation loop. No subscriber or bot dependency."""
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from time import perf_counter
import zlib

from . import collection_host, collection_wal, context_feed, qqq_health
from .collection_diagnostics import diagnostics
from .context_options import ContextOptions
from .context_participation import Participation, equity_session
from .context_scanner import Scanner
from .nasdaq_gex_store import DailyWalls, MARK_TTL, store_path
from .probabilistic_shadow import cache_root
from .public_indices import IndexFeed
from .qqq_collector import RecorderDelay, collector, recorder
from .qqq_levels import CONTRACT, Quote, TRADING_TZ, number
from .webull_tape import PURPOSE, Latency, owner_hash, report

STORE = "webull-context-v1"
LIMIT = 32*1024**3
FLOOR = 15*1024**3
latest = None


def view(owner, contract, now):
    active = latest
    empty = dict(status="unavailable", server_time=now)
    if not active or owner != active[0]:
        return empty
    _, frame, health = active
    sampled = frame["sampled"]
    if not sampled <= frame["at"] <= now < sampled+8:
        return dict(empty, status="stale")
    current = frame["contract"]
    if not current or CONTRACT.fullmatch(current)[1] != CONTRACT.fullmatch(contract)[1]:
        return dict(empty, health=health)
    result = dict(status="active", server_time=now, contract=contract, at=sampled,
                  health=health, options=frame["options"], participation=frame["participation"])
    # A cash observation is independent of the option-IV comparison. In
    # particular it must never scale VIX gamma across distinct expirations.
    cash = frame.get("index_cash", {}).get("VIX")
    if cash and 0 < cash["at"] <= sampled and now-cash["at"] < 4:
        result["vix_cash"] = dict(at=cash["at"], price=cash["price"])
    return result


class Archive:
    def __init__(self, folder):
        self.folder = folder
        self.db = None
        self.saved = self.failed = 0
        self.status = "starting"
        self.retry = 0.

    def close(self):
        if self.db:
            self.db.close()
            self.db = None

    def open(self):
        self.db = sqlite3.connect(self.folder/"context.sqlite3", timeout=.25)
        db = self.db
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise OSError("WAL unavailable")
        collection_wal.configure(db)
        page = db.execute("PRAGMA page_size").fetchone()[0]
        if db.execute(f"PRAGMA max_page_count={LIMIT//page}").fetchone()[0] > LIMIT//page:
            raise OSError("Context capacity")
        db.executescript("""
          CREATE TABLE IF NOT EXISTS frames(at REAL PRIMARY KEY, payload BLOB NOT NULL);
          CREATE TABLE IF NOT EXISTS availability_v2(
            at REAL PRIMARY KEY, calculated REAL NOT NULL, committed REAL NOT NULL, published REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS prints(
            symbol TEXT, trade_ms INTEGER, price REAL, volume INTEGER, side TEXT, occurrence INTEGER,
            received REAL NOT NULL, PRIMARY KEY(symbol,trade_ms,price,volume,side,occurrence)) WITHOUT ROWID;
        """)

    def published(self, at, calculated, committed, published):
        if committed is None:
            return
        try:
            with self.db:
                self.db.execute("INSERT INTO availability_v2 VALUES(?,?,?,?)",
                                (at, calculated, committed, published))
        except sqlite3.Error:
            self.status = "timing_error"
            self.failed += 1

    def save(self, frame, prints):
        if frame["at"] < self.retry:
            self.failed += 1
            return
        try:
            if shutil.disk_usage(self.folder).free < FLOOR:
                raise OSError("Reserve reached")
            if not self.db:
                self.open()
            payload = zlib.compress(json.dumps(frame, separators=(",", ":"), allow_nan=False).encode(), 1)
            with self.db:
                self.db.execute("INSERT INTO frames VALUES(?,?)", (frame["at"], payload))
                self.db.executemany("INSERT INTO prints VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING", prints)
            committed = time.time()
            self.saved += 1
            self.status = "recording"
            return committed
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            self.failed += 1
            self.status = "storage_error"
            self.retry = frame["at"]+30
            self.close()


class Equities:
    def __init__(self):
        self.marks = {}
        self.trades = {}
        self.period = None
        self.receipts = {}
        self.latency = Latency()

    def delivered(self, kind, received, provider):
        self.receipts.setdefault("since", received)
        self.receipts[kind] = received
        self.latency.record(kind, (received-provider)*1000)

    def http_health(self, now):
        period = equity_session(now)
        state = "closed" if period == "closed" else "polling"
        if period == "regular" and any(now-self.receipts.get(k, 0) > 8 for k in ("quote", "tick")):
            state = "degraded"
        return dict(self.receipts, state=state, latency=self.latency.snapshot())

    def mark(self, symbol, stamp, received, price, source):
        if symbol not in context_feed.EQUITIES or not 0 <= received-stamp <= 3:
            return
        if stamp >= self.marks.get(symbol, {}).get("at", 0):
            self.marks[symbol] = dict(at=stamp, received=received, price=price, source=source)

    def session(self, received):
        period = equity_session(received)
        if period != self.period:
            self.trades.clear()
            self.period = period
        return period

    def trade(self, symbol, received, price, volume, side):
        trade = self.trades.setdefault(symbol, Counter())
        trade["trade_received"] = max(received, trade["trade_received"])
        trade["volume"] += volume
        trade["turnover"] += volume*price
        trade["buy"] += volume if side == "B" else 0
        trade["sell"] += volume if side == "S" else 0

    def stock_ticks(self, symbol, received, rows):
        period = self.session(received)
        if symbol not in context_feed.BASKET or period == "closed":
            return
        latest = 0
        for executed, price, volume, side in rows:
            if 0 <= received-executed <= 3 and equity_session(executed) == period:
                self.trade(symbol, received, price, volume, side)
                self.mark(symbol, executed, received, price, "rest")
                latest = max(latest, executed)
        if latest:
            self.delivered("tick", received, latest)

    def stream(self, kind, symbol, received, row):
        if symbol != "QQQ":
            return
        stamp = number(row[2], 1e14)/1000
        period = self.session(received)
        if period == "closed" or not 0 <= received-stamp <= 3 or equity_session(stamp) != period:
            return
        if kind == "quote":
            bid, ask = (number(row[i], 1e5) for i in (9, 11))
            if not 0 < ask-bid <= max(.10, bid*.001):
                return
            price = (bid+ask)/2
        else:
            clock = row[5]
            if clock and clock.isdigit():
                executed = int(clock)/1000
            elif clock:
                local = datetime.fromtimestamp(stamp, TRADING_TZ)
                executed = datetime.combine(local.date(), datetime.strptime(clock, "%H:%M:%S").time(),
                                            TRADING_TZ).timestamp()
            else:
                return
            if not 0 <= received-executed <= 3 or equity_session(executed) != period:
                return
            price, volume = number(row[6], 1e5), number(row[7], 1e9)
            self.trade(symbol, received, price, volume, row[8])
        self.mark(symbol, stamp, received, price, kind)

    def snapshots(self, rows, received):
        period = equity_session(received)
        if period == "closed":
            return
        extended = period != "regular"
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or str(row.get("delay_minutes", 0)) != "0":
                continue
            symbol = row.get("symbol")
            if symbol not in context_feed.BASKET or symbol in seen:
                continue
            seen.add(symbol)
            newest = 0
            # Prefer the newest validated observation, using midpoint for ties.
            for quote in (False, True):
                try:
                    if quote:
                        stamp = number(row["quote_time"], 1e14)/1000
                        bid, ask = (number(row[i], 1e5) for i in ("bid", "ask"))
                        if not 0 < ask-bid <= max(.10, bid*.001):
                            continue
                        price = (bid+ask)/2
                    else:
                        stamp = number(row["extend_hour_last_trade_time" if extended else "last_trade_time"], 1e14)/1000
                        price = number(row["extend_hour_last_price" if extended else "price"], 1e5)
                    if 0 <= received-stamp <= 3 and equity_session(stamp) == period:
                        self.mark(symbol, stamp, received, price, "midpoint" if quote else "snapshot")
                        newest = max(newest, stamp)
                except (ValueError, TypeError, KeyError, OverflowError):
                    continue
            if newest:
                self.delivered("quote", received, newest)

    def sample(self, now):
        period = equity_session(now)
        if self.period != period:
            self.trades.clear()
        output = {s: dict(mark, **self.trades.get(s, {})) for s, mark in self.marks.items()
                  if period != "closed" and 0 <= now-mark["at"] <= 3 and equity_session(mark["at"]) == period}
        self.trades.clear()
        return output


class NativeComparison:
    """At most one read in flight. A slow private SQLite reader must never pace recording."""
    def __init__(self, path, pool):
        self.reader = DailyWalls(path)
        self.pool = pool
        self.pending = None
        self.delivery = None
        self.next = 0
        self.levels = []
        self.valid_until = 0
        self.latency_ms = None

    def read(self, contract, cutoff):
        started = time.monotonic()
        walls = self.reader.optional(contract, cutoff)
        return contract, cutoff, walls, round((time.monotonic()-started)*1000), time.time()

    def prices(self, contract, now):
        if self.delivery != contract:
            self.delivery = contract
            self.levels = []
            self.next = 0
        if self.pending and self.pending.done():
            try:
                delivery, cutoff, walls, elapsed, completed = self.pending.result()
                if completed > now:
                    return []
                self.pending = None
                self.latency_ms = elapsed
                self.levels = []
                if delivery == contract and walls and cutoff <= completed <= now < cutoff+15:
                    self.valid_until = cutoff+min(15, MARK_TTL-walls["mark_age"])
                    self.levels = [w["price"] for w in walls["walls"]]
            except Exception:
                self.pending = None
                self.levels = []
                self.latency_ms = None
        if not self.pending and now >= self.next:
            self.pending = self.pool.submit(self.read, contract, now)
            self.next = now+15
        return self.levels if now < self.valid_until else []


class Observer:
    def __init__(self, root, status, scanner, archive, pool, indices=None):
        self.root, self.status, self.scanner, self.archive = root, status, scanner, archive
        self.inbox = scanner.inbox
        self.owner = self.inbox.owner
        self.indices = indices or IndexFeed(self.owner)
        self.next_rates = 0.
        self.equities = Equities()
        self.options = ContextOptions()
        self.participation = Participation()
        self.native = NativeComparison(store_path(self.owner, root), pool)
        self.last = self.gaps = self.rejected = 0
        self.contract = None
        self.connection = None
        self.missing = set()

    def drain(self):
        inputs, prints = [], []
        for kind, name, stamp, rows in self.inbox.drain():
            try:
                if kind in ("quote", "tick"):
                    self.equities.stream(kind, name, stamp, rows)
                elif kind == "stocks":
                    self.equities.snapshots(rows, stamp)
                elif kind == "stock_ticks":
                    self.equities.stock_ticks(name, stamp, rows)
                elif kind == "snapshots":
                    accepted = self.options.snapshots(name, rows, stamp)
                    if name != "QQQ":
                        inputs.append((stamp, name, accepted))
                elif kind == "prints":
                    accepted = self.options.prints(name, rows, stamp)
                    if not name.startswith("QQQ"):
                        prints.extend((*row, stamp) for row in accepted)
            except (TypeError, KeyError, ValueError, AttributeError, ArithmeticError):
                self.rejected += 1
        return inputs, prints

    def comparisons(self, now):
        if not self.contract:
            return [], []
        try:
            data = collector.view(self.owner, self.contract, "auto", now)
            qqq = [w["price"] for w in data["snapshot"]["walls"]] if data["status"] == "live" else []
        except (KeyError, TypeError, RuntimeError, ValueError):
            # A concurrent publication may change the optional model mid-read.
            qqq = []
        return qqq, self.native.prices(self.contract, now)

    def sample(self):
        connection = context_feed.connection
        if self.connection and self.connection != connection:
            self.gaps += 1
            self.equities.marks.pop("QQQ", None)
            self.equities.trades.pop("QQQ", None)
            self.participation = Participation()
        self.connection = connection
        inputs, prints = self.drain()
        chains = []
        for symbol, day, received, rows in self.indices.drain():
            count = self.options.public_chain(symbol, rows, received)
            chains.append((symbol, day.isoformat(), received, count))
        book = future = None
        mnq = {"status": "unavailable"}
        started = perf_counter()
        try:
            contract, future, bid, ask = recorder(self.status, self.root, self.owner,
                                                  include_book=True, observation=mnq)
            self.contract = contract
            book = dict(contract=contract, price=future.price, bid=bid, ask=ask,
                        at=future.at, received=future.received, published=future.published)
            mnq["status"] = "valid"
        except RecorderDelay as exc:
            if exc.args and exc.args[0] in ("recorder_reconnect", "recorder_publication", "recorder_quality",
                                           "recorder_provider_age", "recorder_spread", "recorder_sample"):
                mnq["status"] = exc.args[0]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        mnq["read_ms"] = round(1000*(perf_counter()-started), 2)
        now = time.time()
        if self.last and not 0 < now-self.last < 2.5:
            self.gaps += 1
        self.last = now
        equities = self.equities.sample(now)
        missing = set(context_feed.EQUITIES)-equities.keys() if equity_session(now) != "closed" else set()
        self.gaps += len(missing-self.missing)
        self.missing = missing
        spots = {k: Quote(v["price"], v["at"], v["received"]) for k, v in equities.items()
                 if k in ("SPY", "QQQ")}
        cash = {s: q for s, q in self.indices.cash.items() if q.at <= q.received <= now < q.at+4}
        spots.update(cash)
        qqq, native = self.comparisons(now)
        options = self.options.view(now, spots=spots, contract=self.contract, future=future,
                                    qqq_levels=qqq, nq_levels=native)
        participation = self.participation.update(now, book, equities, options)
        frame = dict(at=time.time(), sampled=now, contract=self.contract, future=book, mnq=mnq,
                     index_cash={s: vars(q) for s, q in cash.items()}, public_chains=chains,
                     participation=participation, equities=equities, options=options, inputs=inputs,
                     qqq_levels=qqq, nq_levels=native, gaps=self.gaps, dropped=self.inbox.dropped,
                     cuts=self.scanner.rotation.cuts, omitted=self.scanner.rotation.missing,
                     stock_tick_cuts=self.scanner.stock_tick_cuts, connections=self.connections(now),
                     stock_expanded=self.scanner.stock_expanded, stock_beyond_200=self.scanner.stock_beyond_200,
                     expanded=self.scanner.rotation.expanded, beyond_200=self.scanner.rotation.beyond_200,
                     rejected=self.rejected, provider_drop=qqq_health.health.stream.get("dropped"),
                     absent=sorted(missing), failed=self.archive.failed, native_ms=self.native.latency_ms)
        if frame["at"] < now:
            raise ValueError("Clock regression")
        if equity_session(now) == "regular":
            stream = frame["connections"]["qqq"]
            last = max(stream.get(k) or 0 for k in ("since", "quote", "tick"))
            if (last and now-last > 2.5 and
                    all(g.success and now-g.success > 2.5 for g in (qqq_health.snapshots, qqq_health.ticks))):
                diagnostics.stall()
            counters = collection_host.sample()
            if counters:
                frame["collection_host"] = counters
        events, lost = diagnostics.read()
        if events:
            frame["collection_events"] = events
        if now >= self.next_rates:
            rates = self.scanner.endpoints()
            meters = dict(qqq_health.public, account=qqq_health.public_account, indices=self.indices.meter)
            spy = collector.spy_study
            if spy and spy[0] == self.owner:
                meters["spy"] = spy[1].public
            rates.update({"public_"+key: gate.snapshot(gate.clock()) for key, gate in meters.items()})
            frame["collection_rates"] = rates
            frame["diagnostic_drops"] = lost
            self.next_rates = now+10
        saved = self.archive.saved
        before = perf_counter()
        self.calculated = time.time()
        self.committed = self.archive.save(frame, prints)
        elapsed = perf_counter()-before
        if elapsed >= 1:
            diagnostics.event("context", "slow_save", elapsed_ms=round(1000*elapsed),
                              saved=int(self.archive.saved > saved))
        if events and self.archive.saved > saved:
            diagnostics.committed(events[-1]["id"])
        return frame

    def connections(self, now):
        stream = qqq_health.health.stream
        primary = {k: stream[k] for k in ("since", "heartbeat", "quote", "tick", "latency",
                                           "dropped", "failures", "rejected") if k in stream}
        state = stream.get("state", "connecting")
        if state == "subscribed" and now-max(primary.get(k) or 0 for k in (
                "since", "heartbeat", "quote", "tick")) > 100:
            state = "degraded"
        return dict(qqq=dict(primary, state=state), basket=self.equities.http_health(now))

    def health(self, now):
        feeds = self.connections(now)
        stream = feeds["qqq"]
        state = stream["state"]
        if state == "subscribed" and (not self.connection or feeds["basket"]["state"] == "degraded"):
            state = "degraded"
        if state == "subscribed":
            if equity_session(now) == "closed":
                state = "closed"
            elif self.missing:
                state = "degraded"
        rotation = self.scanner.rotation
        cuts = rotation.cuts+self.scanner.stock_tick_cuts
        return dict(stream=state, heartbeat=stream.get("heartbeat"), storage=self.archive.status,
                    public_index=self.indices.status,
                    connections=feeds, premium=stream["state"] == "subscribed" and feeds["basket"]["state"] == "polling",
                    expanded=rotation.expanded, beyond_200=rotation.beyond_200,
                    stock_expanded=self.scanner.stock_expanded, stock_beyond_200=self.scanner.stock_beyond_200,
                    endpoints=self.scanner.endpoints(), saved=self.archive.saved, failed=self.archive.failed,
                    dropped=self.inbox.dropped+sum(v.get("dropped") or 0 for v in feeds.values()),
                    rejected=self.rejected, stock_tick_cuts=self.scanner.stock_tick_cuts,
                    gaps=self.gaps+cuts, cuts=cuts, absent=sorted(self.missing),
                    omitted=rotation.missing, workers=self.scanner.states.copy(), failures=dict(self.scanner.errors))


def observe(stop, root, status, scanner, pool, indices):
    global latest
    folder = root/STORE/scanner.inbox.owner
    archive = Archive(folder)
    observer = Observer(root, status, scanner, archive, pool, indices)
    receipt = 0
    try:
        while not stop.is_set():
            began = time.monotonic()
            try:
                if owner_hash(root) != observer.owner:
                    stop.set()
                    return
                folder.mkdir(parents=True, exist_ok=True)
                frame = observer.sample()
                health = observer.health(time.time())
                latest = observer.owner, frame, health
                archive.published(frame["at"], observer.calculated, observer.committed, time.time())
                if began >= receipt:
                    states = {k: (v["status"], v.get("contracts", 0), (v.get("flow") or {}).get("contracts", 0))
                              for k, v in frame["options"].items() if k != "comparison"}
                    report(folder, dict(health, options=states, future=bool(frame["future"]),
                                        covered=frame["participation"]["covered"]), archive.status)
                    receipt = began+5
            except Exception:
                observer.gaps += 1
                latest = None
                try:
                    report(folder, {"gaps": observer.gaps}, "observation_error")
                except OSError:
                    pass
            stop.wait(max(.05, 1-(time.monotonic()-began)))
    finally:
        latest = None
        archive.close()


async def supervise():
    status = os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS")
    if not status or not Path(status).is_absolute() or os.getenv("TOPSIGNAL_ENV") != "production":
        return
    status = Path(status)
    path = status.parent.parent/(PURPOSE+".fernet")
    root = cache_root()
    while True:
        try:
            if await asyncio.to_thread(path.is_file):
                owner = await asyncio.to_thread(owner_hash, root)
                break
        except (OSError, ValueError, KeyError, TypeError):
            pass
        await asyncio.sleep(10)
    stop = threading.Event()
    scanner = Scanner(stop, root, path, context_feed.Inbox(owner))
    context_feed.active = scanner.inbox
    loop = asyncio.get_running_loop()
    indices = IndexFeed(owner)
    with ThreadPoolExecutor(max_workers=7, thread_name_prefix="webull-context") as pool:
        tasks = [loop.run_in_executor(pool, scanner.run, role)
                 for role in ("listings", "options", "equities", "stock_trades")]
        index_task = asyncio.create_task(indices.run(collector, stop, pool), name="public-indices")
        worker = asyncio.gather(loop.run_in_executor(pool, observe, stop, root, status, scanner, pool, indices), *tasks)
        try:
            await asyncio.shield(worker)
        finally:
            context_feed.active = None
            stop.set()
            index_task.cancel()
            await asyncio.gather(index_task, return_exceptions=True)
            await worker
