"""Owner-scoped QQQ option prints. Market data and instrument lookup only."""
import asyncio
from collections import Counter, defaultdict, deque
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import sqlite3
import threading
import time

import requests

from . import collection_wal, context_feed, qqq_reconciliation
from .collection_diagnostics import diagnostics
from .probabilistic_shadow import cache_root
from .qqq_chain import book, midpoint
from .qqq_health import Endpoint, directory, health as telemetry, ticks
from .webull_chain import LIST as CONTRACTS, get as market_get, listed, scan
from .qqq_levels import TRADING_TZ, session
from .webull_http import market_config as load_config
from .webull_tape import PURPOSE, FeedFailure, capacity, numeric, owner_hash, report

TICKS = "/market-data/options/ticks/list"
STORE = "webull-qqq-options-v1"
MAX_BYTES = 24 * 1024**3
LIMIT = 1200
# Bounded early overlaps, finishing before the regular directory starts.
EARLY_READS = (5400, 3600, 1800, 900, 295)
CORE_WIDTHS = (15, 7)
EARLY_WIDTHS = (21, 21)


def symbols(data, day, spot, *, widths=CORE_WIDTHS):
    """Keep complete, standard call/put pairs only, sorted nearest first."""
    pairs = (listed(item, day) for item in data)
    codes = [pair[0] for pair in pairs if pair and pair[1] <= day+timedelta(days=7)]
    result = nearest(codes, spot, widths=widths)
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
    def __init__(self, http, stop, trade_gate=None):
        self.http = http
        self.http.trust_env = False
        self.stop = stop
        self.trades = trade_gate or Endpoint(300, 270)

    @property
    def ready(self):
        deadline = max(self.trades.next, self.trades.paused_until)
        if self.trades.precise:
            return time.monotonic()+max(0., deadline-self.trades.clock())
        return deadline

    def get(self, cfg, path, query):
        if path not in (CONTRACTS, TICKS):
            raise ValueError("Unsupported request")
        gate = directory if path == CONTRACTS else self.trades
        return market_get(self.http, self.stop, gate, cfg, path, query)[0]

    def contracts(self, cfg, day, spot, *, widths=CORE_WIDTHS):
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
                return symbols(rows, day, spot, widths=widths)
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
    collection_wal.configure(db)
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
    qqq_reconciliation.prepare(db)


class PollStore:
    """Keep one WAL handle between sweeps, never a transaction across requests."""
    def __init__(self):
        self.db = None
        self.folder = None

    def close(self):
        if self.db is not None:
            db, self.db = self.db, None
            db.close()

    @contextmanager
    def sweep(self, folder):
        try:
            if self.db is None or self.folder != folder:
                self.close()
                self.folder = folder
                self.db = sqlite3.connect(folder/"options.sqlite3", timeout=1)
                prepare(self.db, folder)
            else:
                capacity(folder)
            yield self.db
        except BaseException:
            self.close()
            raise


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


def premarket_slot(now, start):
    return next((start-lead for lead in EARLY_READS if 0 <= now-(start-lead) < 60), None)


def premarket_pass(db, client, cfg, codes, start, deadline):
    """Save real early prints before they roll out of the 1,200-row overlap.

    This is separate from regular polls, activity, benchmarks and live flow.
    A failure or slow endpoint must never queue a catch-up pass at the open.
    """
    saved = polls = full = 0
    try:
        for code in codes[:2*sum(EARLY_WIDTHS)]:
            if client.stop.is_set() or time.time() >= deadline:
                break
            rows = client.prints(cfg, code, LIMIT)
            received = time.time_ns()
            end = min(start-300.001, received/1e9)
            counts = normalize(rows, (start-7200, end), received)
            with db:
                saved += qqq_reconciliation.insert(db, code, "premarket", received, counts, early=True)
            polls += 1
            full += int(sum(counts.values()) == LIMIT)
    finally:
        diagnostics.event("qqq_premarket", "overlap", polls=polls, inserted=saved, full=full)


def poll(db, client, cfg, code, hours, mode, *, owner=None, schedule=None, target=None):
    last = db.execute("SELECT max(trade_ms) FROM prints WHERE symbol=? AND trade_ms>=?",
                      (code, int(hours[0]*1000))).fetchone()[0]
    repair = schedule is not None and code in schedule.repairing
    gap = schedule and schedule.last_poll and time.time()-schedule.last_poll > 5
    deep = repair or gap or (schedule and (code in schedule.catchup or code in schedule.busy))
    limit = 100 if last and mode == "session" and not deep else LIMIT
    request_start = time.perf_counter()
    rows = client.prints(cfg, code, limit)
    if limit < LIMIT and len(rows) == limit and int(rows[-1]["time"]) >= last:
        limit = LIMIT
        rows = client.prints(cfg, code, limit)
    received = time.time_ns()
    elapsed = time.perf_counter()-request_start
    counts = normalize(rows, hours, received)
    # A current-day premarket execution can be returned in the first regular
    # window. Preserve it separately, excluding the 09:25–09:30 break.
    early = {}
    if rows and int(rows[-1]["time"]) < hours[0]*1000:
        try:
            early = normalize(rows, (hours[0]-7200, hours[0]-300.001), received)
        except (KeyError, TypeError, ValueError, InvalidOperation):
            diagnostics.event("trades", "invalid_premarket")
    oldest = min((key[0] for key in counts), default=None)
    newest = max((key[0] for key in counts), default=None)
    cut = len(rows) == limit and oldest is not None and int(rows[-1]["time"]) >= (last or hours[0]*1000)
    with db:
        added = qqq_reconciliation.insert(db, code, mode, received, counts)
        early_added = qqq_reconciliation.insert(db, code, mode, received, early, early=True)
        db.execute("""INSERT INTO polls(symbol,received_ns,mode,returned,inserted,oldest_ms,newest_ms,window_cut)
            VALUES(?,?,?,?,?,?,?,?)""", (code, received, mode, len(rows), added, oldest, newest, int(cut)))
        due, event = qqq_reconciliation.reconcile(db, code, hours, received, target, counts, early_added, cut,
                                                  repair=repair, final=mode == "backfill")
        if mode == "session" and schedule and schedule.last_poll and received/1e9-schedule.last_poll > 5:
            db.execute("INSERT INTO poll_gaps VALUES(?,?,?)",
                       (int(hours[0]*1000), schedule.last_ns, received))
    if event:
        diagnostics.event("qqq_reconciliation", inserted=added, **event)
    if schedule is not None:
        if added >= 80:
            schedule.busy.add(code)
        else:
            schedule.busy.discard(code)
        if mode == "session" and schedule.last_ns and received-schedule.last_ns > 5_000_000_000:
            diagnostics.event("trades", "gap_timing", read_ms=round(elapsed*1000),
                              previous_commit_ms=schedule.commit_ms)
        schedule.commit_ms = round(1000*(time.perf_counter()-request_start-elapsed))
        schedule.committed(code, received, due, early_added, added, repair, mode)
    if added and owner and mode == "session":
        current = [r for r in rows if hours[0]*1000 <= int(r["time"]) <= hours[1]*1000]
        context_feed.offer(owner, "prints", code, received/1e9, current)
    return added, int(cut), newest


class Schedule:
    def __init__(self):
        self.rotation = deque()
        self.deferred = deque()
        self.rotation_start = 0.
        self.completed = set()
        self.retries = Counter()
        self.unique = set()
        self.repairs = {}
        self.repairing = set()
        self.catchup = set()
        self.busy = set()
        self.recent = {}
        self.spare = range(0)
        self.commit_ms = None
        self.last_ns = 0
        self.gap_start = self.gap_end = 0.
        self.gaps = self.repaired = self.attempts = self.early = 0

    @property
    def last_poll(self):
        return self.last_ns/1e9

    def restore(self, path, start):
        if not path.is_file():
            return
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
            tables = {x[0] for x in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "reconciliation" in tables:
                self.repairs = qqq_reconciliation.restore(db, start)
            if "poll_gaps" in tables:
                gap = db.execute("""SELECT prior_ns,resumed_ns FROM poll_gaps WHERE open_ms=?
                        ORDER BY resumed_ns DESC LIMIT 1""", (int(start*1000),)).fetchone()
                if gap:
                    self.gap_start, self.gap_end = (t/1e9 for t in gap)
                    self.gaps = db.execute("SELECT count(*) FROM poll_gaps WHERE open_ms=?",
                                           (int(start*1000),)).fetchone()[0]
            if "polls" in tables:
                row = db.execute("SELECT received_ns FROM polls ORDER BY id DESC LIMIT 1").fetchone()
                if row and row[0] >= start*1e9:
                    self.last_ns = row[0]

    def committed(self, code, received, due, early, added, repair, mode):
        self.early += early
        if due:
            self.repairs[code] = due
        else:
            self.repairs.pop(code, None)
        if repair:
            self.attempts += 1
            self.repaired += added
        if mode == "session":
            now = received/1e9
            self.recent[code] = now, added
            if self.last_poll and now-self.last_poll > 5:
                self.gap_start, self.gap_end = self.last_poll, now
                self.gaps += 1
                diagnostics.event("trades", "poll_gap", gap_ms=round((now-self.last_poll)*1000))
                diagnostics.pressure()
            self.last_ns = received

    def resume(self, path, close):
        """Resume only successful post-grace reads from this session, newest IDs first."""
        if not path.is_file():
            return
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='polls'").fetchone():
                return
            for code, received, mode in db.execute(
                "SELECT symbol,received_ns,mode FROM polls ORDER BY id DESC LIMIT 50000"
            ):
                if received < int((close+90)*1e9):
                    break
                if mode == "backfill":
                    self.completed.add(code)

    def batch(self, state, core, now, mode):
        self.repairing.clear()
        self.catchup.clear()
        self.recent.clear()
        self.spare = range(0)
        if mode == "backfill":
            excluded = self.completed | {c for c, n in self.retries.items() if n >= 3}
            queued = [code for code in core if code not in excluded]
            queued.extend([c for c in self.repairs if c not in excluded and c not in queued][:48-len(queued)])
            queued.extend(state.select(48-len(queued), excluded | set(queued), now))
            return queued

        # Protected requests for the core. Split spare capacity between bursts,
        # oldest uncollected activity and a fair rotation over all listed series.
        # Use existing activity slots for full-window reads. Never displace
        # the core, consume the fair rotation or increase the route budget.
        due = sorted((at, code) for code, at in self.repairs.items() if at <= now)
        used = set(core)
        repairs = [code for _, code in due if code not in used][:4]
        self.repairing = set(repairs) | {code for _, code in due if code in used}
        used.update(repairs)
        recovery = []
        if self.gap_end and 0 <= now-self.gap_end < 900:
            with state.lock:
                targets = [(target[1], code) for code, target in state.targets.items()
                           if target[1] >= self.gap_start*1000 and state.polled.get(code, 0) < self.gap_end]
            active = [code for _, code in sorted(targets)]
            recovery = [code for code in active if code not in used][:6]
            self.catchup.update(recovery)
            self.catchup.update(set(core).intersection(active))
            used.update(recovery)
        urgent = repairs+recovery
        burst = urgent+state.select(10-len(urgent), used, now, burst=True)
        # Only the last three ordinary burst slots may move. Preserve all
        # repairs, gap recovery, cumulative-volume priority and fair turns.
        end = len(core)+len(burst)
        self.spare = range(max(end-3, len(core)+len(urgent)+3), end)
        used.update(burst)
        active = state.select(16-len(burst), used, now)
        used.update(active)
        if not self.rotation and not self.deferred:
            self.rotation_start = now
            self.rotation.extend(state.universe())
        wide = []
        remaining = 22-len(burst)-len(active)
        while self.rotation and len(wide) < remaining:
            code = self.rotation.popleft()
            if code in used:
                continue
            # Read unseen series first. Only a successful overlapping read
            # can defer a symbol, and only once per pass.
            if state.polled.get(code, -1) >= self.rotation_start:
                self.deferred.append(code)
            else:
                wide.append(code)
        while self.deferred and len(wide) < remaining:
            code = self.deferred.popleft()
            if code not in used:
                wide.append(code)
        return [*core, *burst, *active, *wide]

    def poll_order(self, codes, core, state, mode):
        """Revisit hot front contracts before the next 1,200-print window rolls off."""
        if mode != "session" or not self.spare:
            yield from codes
            return
        spare_end = self.spare.stop
        revisited = set()
        next_check = max(1, len(core)//2)
        for index, code in enumerate(codes):
            if next_check <= index < spare_end and spare_end > self.spare.start:
                repeat = self.revisit(core, state, revisited, time.time())
                if repeat:
                    spare_end -= 1
                    # This symbol remains pending. If planning already passed
                    # it on the fair rotation, give it a turn before resetting.
                    skipped = codes[spare_end]
                    if skipped not in self.rotation and skipped not in self.deferred:
                        self.deferred.append(skipped)
                    revisited.add(repeat)
                    self.catchup.add(repeat)
                    if repeat in self.repairs:
                        self.repairing.add(repeat)
                    diagnostics.event("trades", "early_revisit", repair=int(repeat in self.repairs))
                    yield repeat
                    next_check = index+6
            if spare_end <= index < self.spare.stop:
                continue
            yield code

    def revisit(self, core, state, revisited, now):
        candidates = []
        with state.lock:
            for code in core:
                if code in revisited or code in self.repairing or code not in self.recent:
                    continue
                at, added = self.recent[code]
                age = now-at
                due = self.repairs.get(code)
                unread = state.unread_volume.get(code, 0)
                if age < 0 or (due is not None and now < due):
                    continue
                if due is not None or (age >= 7 and (added >= 240 or unread >= 600)):
                    candidates.append((due is not None, max(added, unread), age, code))
        return max(candidates)[-1] if candidates else None


def nearest(codes, spot, *, widths=CORE_WIDTHS):
    strikes = defaultdict(lambda: defaultdict(dict))
    for code in codes:
        strike = int(code[-8:])/1000
        strikes[code[:9]][strike][code[9]] = code
    result = []
    for expiry, width in zip(sorted(strikes), widths):
        pairs = strikes[expiry]
        ranked = sorted((k for k in pairs if len(pairs[k]) == 2), key=lambda k: (abs(k-spot), k))
        for k in ranked[:width]:
            result.extend((pairs[k]["C"], pairs[k]["P"]))
    return result


def record(stop, path, root, *, scanning=False):
    health = dict(inserted=0, polls=0, failures=0, window_cuts=0, sweeps=0)
    bound = finished = folder = None
    refresh = 0
    schedule = Schedule()
    attempted_slot = None
    failures = 0
    with requests.Session() as http, closing(PollStore()) as store:
        client = Client(http, stop, ticks)
        while not stop.is_set():
            now = time.time()
            day = datetime.fromtimestamp(now, TRADING_TZ).date()
            hours = session(day)
            slot = premarket_slot(now, hours[0]) if scanning and hours else None
            if not hours or (now < hours[0] and (not slot or slot == attempted_slot)) or day == finished:
                store.close()
                stop.wait(min(5, hours[0]-now) if hours and 0 < hours[0]-now < 60 else 30)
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
                if slot:
                    attempted_slot = slot
                    spot = midpoint(root, owner, now)
                    # Two wider overlaps include next-expiry wings without
                    # changing the small regular core or directory query.
                    widths = EARLY_WIDTHS if hours[0]-slot in (3600, 295) else CORE_WIDTHS
                    codes = client.contracts(cfg, day, spot.price, widths=widths)
                    with closing(sqlite3.connect(folder/"options.sqlite3", timeout=1)) as db:
                        prepare(db, folder)
                        premarket_pass(db, client, cfg, codes, hours[0], slot+90)
                    failures = 0
                    continue
                shared = book(owner, day)
                if health.get("day") != day.isoformat():
                    schedule = Schedule()
                    schedule.restore(folder/"options.sqlite3", hours[0])
                    if scanning and mode == "backfill":
                        schedule.resume(folder/"options.sqlite3", hours[1])
                    health.clear()
                    health.update(resumed=len(schedule.completed), unique_contracts=0,
                                  poll_gaps=schedule.gaps, repair_pending=len(schedule.repairs))
                    health.update(day=day.isoformat(), inserted=0, polls=0, failures=0, window_cuts=0, sweeps=0)
                    failures = 0
                    refresh = 0
                if now >= refresh or health.get("mode") != mode:
                    universe = shared.universe()
                    try:
                        spot = reference(root/PURPOSE/owner/"qqq.sqlite3", hours)
                    except (sqlite3.Error, ValueError, TypeError, FeedFailure):
                        if not universe:
                            raise
                        spot = None
                    if shared.anchor and 0 <= now-shared.anchor.at <= 25:
                        spot = shared.anchor.price
                    if not universe:
                        core = client.contracts(cfg, day, spot)
                    else:
                        core = nearest(universe, spot) if spot else []
                    shared.core = tuple(core)
                    refresh = now+60
                    health.update(mode=mode, contracts=len(core), anchor=spot)
                codes = schedule.batch(shared, core, now, mode)
                if mode == "backfill" and scanning and not shared.closed:
                    # The final volume benchmark must precede the final deep read.
                    with shared.lock:
                        codes = [c for c in codes if shared.receipts["webull"].get(c, 0) >= hours[1]+90
                                 or shared.targets.get(c, (0,))[0] >= (hours[1]+90)*1e9]
                with shared.lock:
                    if mode == "backfill":
                        for code in schedule.completed.intersection(shared.pending):
                            shared.pending.pop(code, None)
                    health.update(universe=len(shared.directory), pending=len(shared.pending), core=len(core))
                if not codes:
                    if mode == "backfill" and (not scanning or shared.closed):
                        if schedule.batch(shared, core, now, mode):
                            continue
                        path_db = folder/"options.sqlite3"
                        if path_db.is_file():
                            with closing(sqlite3.connect(path_db.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
                                if db.execute("SELECT 1 FROM sqlite_master WHERE name='reconciliation'").fetchone():
                                    health["reconciliation"] = qqq_reconciliation.summary(db, hours[0])
                        partial = schedule.retries or (scanning and set(health.get("reconciliation", {}))-{"matched"})
                        report(folder, health, "partial" if partial else "closed")
                        finished = day
                    else:
                        report(folder, health, "waiting_for_snapshots")
                        stop.wait(2)
                    continue
                with store.sweep(folder) as db:
                    failed = []
                    for i, code in enumerate(schedule.poll_order(codes, core, shared, mode)):
                        if stop.is_set():
                            return
                        if i % 12 == 0:
                            report(folder, health, "collecting")
                            telemetry.trades = dict(pending=len(shared.pending), failures=health["failures"],
                                                    polls=health["polls"], cuts=health["window_cuts"])
                        try:
                            requested = time.time()
                            with shared.lock:
                                target = shared.targets.get(code)
                            added, cut, latest = poll(db, client, cfg, code, hours, mode, owner=owner,
                                                      schedule=schedule, target=target)
                        except (FeedFailure, KeyError, ValueError, TypeError, InvalidOperation) as exc:
                            if isinstance(exc, FeedFailure) and str(exc) not in {
                                "http_400", "http_404", "http_417", "invalid_window", "unverified_feed"
                            }:
                                raise
                            if mode == "backfill":
                                schedule.retries[code] += 1
                            failed.append(code)
                            health["failures"] += 1
                            continue
                        shared.consumed(code, time.time(), requested=requested)
                        failures = 0
                        schedule.unique.add(code)
                        health["unique_contracts"] = len(schedule.unique)
                        if mode == "backfill":
                            schedule.completed.add(code)
                            schedule.retries.pop(code, None)
                        health["polls"] += 1
                        health["inserted"] += added
                        health["window_cuts"] += cut
                        if latest:
                            health["latest_trade_ms"] = max(latest, health.get("latest_trade_ms", 0))
                health.update(failed_contracts=list(schedule.retries)[:50] or failed,
                              poll_gaps=schedule.gaps, repair_pending=len(schedule.repairs),
                              repair_attempts=schedule.attempts, repair_inserted=schedule.repaired,
                              premarket_inserted=schedule.early,
                              sweeps=health["sweeps"]+1, pending=len(shared.pending))
                report(folder, health, "partial" if failed else "recording")
                if failed:
                    stop.wait(60 if len(failed) == len(codes) else 1)
            except Exception as exc:
                store.close()
                if slot:
                    diagnostics.event("qqq_premarket", "unavailable")
                health["failures"] += 1
                state = str(exc) if isinstance(exc, FeedFailure) else "unavailable"
                if isinstance(exc, sqlite3.Error):
                    state = "storage_error"
                if folder:
                    try:
                        report(folder, health, state)
                    except OSError:
                        pass
                failures = min(failures+1, 7)
                delay = min(30, .5*2**(failures-1))
                if state in {"storage_error", "low_disk"}:
                    delay = 60
                stop.wait(max(delay, getattr(exc, "retry", 0)))


async def supervise():
    status = os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS")
    if not status or not Path(status).is_absolute() or os.getenv("TOPSIGNAL_ENV") != "production":
        return
    path = Path(status).parent.parent/(PURPOSE+".fernet")
    while not await asyncio.to_thread(path.is_file):
        await asyncio.sleep(10)
    stop = threading.Event()
    root = cache_root()
    worker = asyncio.gather(asyncio.to_thread(record, stop, path, root, scanning=True),
                            asyncio.to_thread(scan, stop, path, root, directory=True),
                            asyncio.to_thread(scan, stop, path, root))
    try:
        await asyncio.shield(worker)
    finally:
        stop.set()
        await worker
