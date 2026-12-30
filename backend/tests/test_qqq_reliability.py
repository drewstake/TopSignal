"""Offline load, clock and publication regressions for Webull Basic + Public."""
import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import sqlite3
from threading import Event, Thread
import time
from types import SimpleNamespace
import zlib

import pytest

from app.services import public_qqq as public, qqq_chain as chain, qqq_collector as feed
from app.services import qqq_health as metrics, qqq_history as history, webull_chain as webull
from app.services import webull_tape as tape, topbot_reclaim as reclaim
from app.services.webull_options import Schedule
from app.services.qqq_levels import Option, Quote, session, trading
from app.services.qqq_writer import SnapshotWriter
from app.services.terminal_options import qqq_detail, qqq_inputs
from app.services.webull_rotation import PriorityRotation

DAY = date(2026, 12, 17)
NEXT = DAY + timedelta(days=1)
AT = session(DAY)[0]+300
OWNER = "1"*64
CONTRACT = "CON.F.US.MNQ.H27"
ROW = Option("C", DAY, 641, 500, .075, .32, AT-1, volume=100, bid=1.1, ask=1.2)
OPRA = replace(ROW, source="webull")
CODE = chain.symbol(ROW)
PUT = chain.symbol(replace(ROW, side="P"))


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    chain.book.cache_clear()
    tape.quotes.reset(None)
    monkeypatch.setattr(chain, "capacity", lambda _: None)
    monkeypatch.setattr(feed.shutil, "disk_usage", lambda _: SimpleNamespace(free=20*1024**3))
    monkeypatch.setattr(feed, "health", metrics.Health())
    yield
    chain.book.cache_clear()
    tape.quotes.reset(None)


class SimulatedClock:
    now = 1000.

    def monotonic(self):
        return self.now

    def time(self):
        return self.now+AT

    def wait(self, delay):
        self.now += delay
        return False


@pytest.mark.parametrize("limit,target,precise", [(300, 270, False), (60, 48, False), (300, 270, True)])
def test_shared_endpoint_sustained_rolling_budget_recovery_and_no_burst(monkeypatch, limit, target, precise):
    clock = SimulatedClock()
    clock.perf_counter = lambda: clock.now
    clock.sleep = clock.wait
    if precise:
        clock.monotonic = lambda: clock.now+65000
    monkeypatch.setattr(metrics, "time", clock)
    gate = metrics.Endpoint(limit, target, precise=precise)
    other = metrics.Endpoint(300, 270)
    starts = []
    for n in range(12*target):
        if n == 2*target:
            gate.finish(clock.now, "http_429", 71)
            assert other.admit(clock)
            assert gate.snapshot(clock.now)["retry"] == 71
        if n == 4*target:
            clock.wait(17)
        assert gate.admit(clock)
        starts.append(clock.now)
        gate.finish(clock.now)
        if n >= target:
            assert starts[n]-starts[n-target] >= 60-1e-8
        if n:
            assert starts[n]-starts[n-1] >= 60/target-1e-8
    assert starts[2*target]-starts[2*target-1] >= 71
    assert gate.snapshot(clock.now)["throttles"] == 1
    assert gate.snapshot(clock.now)["rpm"] <= target
    assert gate.total == 12*target and len(gate.durations) == 120


def test_short_wait_honors_shutdown_and_metrics_use_the_endpoint_clock(monkeypatch):
    clock = SimulatedClock()
    gate = metrics.Endpoint(300, 270, precise=True)
    stop = Event()
    clock.monotonic = lambda: clock.now+65000
    clock.perf_counter = lambda: clock.now
    clock.sleep = lambda delay: stop.set()
    monkeypatch.setattr(metrics, "time", clock)
    monkeypatch.setattr(metrics, "webull", dict(snapshots=gate))
    assert gate.admit(stop)
    started = gate.clock()
    clock.wait(.043)
    gate.finish(started)
    assert not gate.admit(stop)
    assert gate.total == 1 and stop.is_set()
    sample = metrics.Health().view()["webull"]["snapshots"]
    assert sample["rpm"] == 1 and sample["median_ms"] == 43
    clock.wait(60)
    assert metrics.Health().view()["webull"]["snapshots"]["rpm"] == 0


def inventory():
    front = {f"QQQ261217{side}{k*1000:08d}": DAY for side in "CP" for k in range(545,738)}
    later = {f"QQQ261218{side}{k*1000:08d}": NEXT for side in "CP" for k in range(500,900)}
    state = chain.Book(DAY)
    state.install(front | later)
    return state, front, later


def test_dynamic_walls_and_spot_move_fairness_under_sustained_load():
    state, front, later = inventory()
    state.anchor = Quote(641, AT)
    walls = ("QQQ261217C00660000", "QQQ261217P00615000", "QQQ261217C00661000", "QQQ261217P00612000")
    state.walls = walls
    high = replace(OPRA, strike=686, gamma=.25, oi=15000)
    state.observe("webull", {chain.symbol(high): high}, AT)
    schedule = PriorityRotation()
    times = defaultdict(list)
    for i in range(320):
        now = i*60/270
        if i == 20:
            state.anchor = Quote(650, AT+now)
            state.walls = ("QQQ261217P00668000",)
        codes = schedule.next(state, OWNER, now, AT+now)
        assert len(codes) == len(set(codes)) == 20
        if not i:
            assert {CODE, PUT} <= set(codes[:2])
            assert set(walls) | {chain.symbol(high)} <= set(codes)
        if i in (20, 21) and "QQQ261217C00650000" in codes:
            assert set(state.walls) <= set(codes)
        for code in codes:
            times[code].append(now)
        schedule.complete(codes, codes, DAY)
    assert set(times) == front.keys() | later.keys()
    assert min(times["QQQ261217P00668000"]) <= 21*60/270
    near = [t for t in times["QQQ261217C00650000"] if t >= 20*60/270]
    assert max(b-a for a, b in zip(near, near[1:])) <= 3
    assert schedule.passes >= 8 and schedule.duration <= 10
    assert sum(len(times[k]) for k in later) >= .25*320*20


def test_large_expiry_finishes_before_rows_age_out_and_preserves_broad_rotation():
    state, _, later = inventory()
    front = {f"QQQ261217{side}{k*1000:08d}": DAY for side in "CP" for k in range(435, 850)}
    state.install(front | later)
    state.walls = ("QQQ261217C00660000", "QQQ261217P00615000", "QQQ261217C00661000", "QQQ261217P00612000")
    schedule = PriorityRotation()
    times = defaultdict(list)
    durations = []
    remaining = set(front)
    started = 0
    # Replay the observed sustained cadence, including timer overhead.
    for i in range(400):
        now = i*60/250
        state.anchor = Quote(641, AT+now)
        codes = schedule.next(state, OWNER, now, AT+now)
        assert len(set(codes)) == len(codes) == 20
        for code in codes:
            times[code].append(now)
        schedule.complete(codes, codes, DAY, now)
        remaining.difference_update(codes)
        if not remaining:
            durations.append(now-started)
            started = now
            remaining = set(front)
    assert len(durations) >= 6 and max(durations) < 14
    assert set(times) == front.keys() | later.keys()
    assert sum(len(times[k]) for k in later) >= 400*20/8
    for code in (CODE, PUT, *state.walls):
        assert max(b-a for a, b in zip(times[code], times[code][1:])) <= 3


def test_steady_trade_activity_outranks_an_old_queue_without_adding_feeds():
    state = chain.Book(DAY)
    state.observe("public", {CODE: replace(ROW, volume=2000), PUT: replace(ROW, side="P", volume=5)}, AT)
    state.observe("webull", {CODE: replace(OPRA, volume=12000)}, AT+1)
    state.consumed(CODE, AT+2)
    for i in range(1, 61):
        at = AT+5400+10*i
        state.observe("public", {CODE: replace(ROW, volume=2000+10*i)}, at)
        state.observe("webull", {CODE: replace(OPRA, volume=12000+10*i)}, at+1)
    assert state.pending[CODE] == (AT+5410, 10)
    assert state.unread_volume[CODE] == 600
    assert state.select(1, set(), at+1, burst=True) == [CODE]
    assert state.select(1, set(), at+1) == [PUT]
    assert state.select(1, {CODE}, at+1, burst=True) == [PUT]
    # A repeated volume, a correction or an out-of-order response cannot
    # increment the activity estimate again.
    for stamp, vol in [(at+2, 2600), (at+3, 2580), (at+4, 2600), (at+2, 5000)]:
        state.observe("public", {CODE: replace(ROW, volume=vol)}, stamp)
    assert state.unread_volume[CODE] == 600
    state.consumed(CODE, at+5)
    assert all(CODE not in values for values in state.volume_base.values())
    assert CODE not in state.unread_volume
    state.observe("webull", {CODE: replace(OPRA, volume=12607)}, at+6)
    assert state.unread_volume[CODE] == 7


def test_first_volume_after_a_trade_read_does_not_count_the_whole_session():
    state = chain.Book(DAY)
    state.consumed(CODE, AT)
    state.observe("public", {CODE: replace(ROW, volume=9000, traded=AT+1)}, AT+2)
    assert state.pending[CODE][1] == 1 and state.unread_volume[CODE] == 0
    state.observe("public", {CODE: replace(ROW, volume=9050)}, AT+3)
    assert state.unread_volume[CODE] == 50
    state.observe("webull", {CODE: replace(OPRA, volume=500, traded=AT+4)}, AT+5)
    assert state.unread_volume[CODE] == 50


def test_cumulative_volume_uses_only_three_burst_slots_and_never_displaces_core():
    state, front, later = inventory()
    core = sorted(front)[:44]
    steady = sorted(later)[:5]
    bursts = sorted(later)[5:20]
    state.pending.update({k: (AT, 1) for k in steady})
    state.pending.update({k: (AT, 1000) for k in bursts})
    state.unread_volume.update({k: 600+i for i, k in enumerate(steady)})
    state.unread_volume[core[0]] = 5000
    state.pending[core[0]] = (AT, 5000)
    batch = Schedule().batch(state, core, AT+10, "session")
    assert len(batch) == len(set(batch)) == 66
    assert batch[:44] == core
    assert batch[44:47] == steady[::-1][:3]
    assert set(batch[47:54]) <= set(bursts)
    assert state.select(1, set(core), AT+10, burst=True) == [steady[-1]]
    assert not state.select(0, set(), AT+10, burst=True)


def test_hot_core_revisit_keeps_budget_first_reads_repairs_and_rotation(monkeypatch):
    state, front, later = inventory()
    core = sorted(front)[:44]
    other = sorted(later)[:30]
    state.pending.update({code: (AT, i) for i, code in enumerate(other)})
    scheduler = Schedule()
    scheduler.repairs[other[0]] = AT
    clock = [AT]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    batch = scheduler.batch(state, core, AT, "session")
    observed = []
    for code in scheduler.poll_order(batch, core, state, "session"):
        observed.append(code)
        if code in core[:6] and observed.count(code) == 2:
            assert code in scheduler.catchup
        scheduler.committed(code, round(clock[0]*1e9), None, 0, 502 if code in core[:6] else 0,
                            code in scheduler.repairing, "session")
        clock[0] += .85
    assert len(observed) == len(batch) == 66
    assert [c for c in dict.fromkeys(observed) if c in core] == core
    assert [c for c in observed if c not in core] == batch[44:51]+batch[54:]
    assert other[0] in observed
    assert all(observed.count(c) <= 2 for c in core)
    assert observed.count(core[0]) == 2 and observed.index(core[0], 1) == 22
    for code in batch[51:54]:
        assert code in state.pending and (code in scheduler.rotation or code in scheduler.deferred)
    assert list(scheduler.poll_order(batch, core, state, "backfill")) == batch


def test_revisit_needs_fresh_pressure_or_a_due_repair_and_never_repeats_a_repair():
    state, front, _ = inventory()
    core = sorted(front)[:44]
    s = Schedule()
    code = core[0]
    s.recent[code] = (AT, 239)
    assert s.revisit(core, state, set(), AT+30) is None
    state.unread_volume[code] = 600
    assert s.revisit(core, state, set(), AT+6) is None
    assert s.revisit(core, state, set(), AT+7) == code
    s.repairs[code] = AT+10
    assert s.revisit(core, state, set(), AT+9) is None
    assert s.revisit(core, state, set(), AT+10) == code
    s.repairing.add(code)
    assert s.revisit(core, state, set(), AT+12) is None
    s.batch(state, core, AT+15, "session")
    assert not s.recent and not s.spare


def test_successful_trade_poll_counts_only_for_current_rotation():
    state, _, _ = inventory()
    scheduler = Schedule()
    codes = state.universe()
    core = codes[:44]
    assert scheduler.batch(state, core, AT, "session") == codes[:66]
    covered, unpolled, previous = codes[66:69]
    state.consumed(covered, AT+1)
    state.consumed(previous, AT-1)
    second = scheduler.batch(state, core, AT+2, "session")
    assert second[:44] == core and second[44:46] == [unpolled, previous]
    assert len(second) == 66 and covered not in second
    tail = []
    while scheduler.rotation or scheduler.deferred:
        tail.extend(scheduler.batch(state, core, AT+3, "session")[44:])
    assert tail[-1] == covered and tail.count(covered) == 1
    scheduler.batch(state, core, AT+4, "session")
    assert covered in scheduler.batch(state, core, AT+5, "session")


def test_stalled_request_partial_repair_and_no_duplicate_in_flight():
    state, front, later = inventory()
    state.anchor = Quote(641, AT)
    rotation = PriorityRotation()
    first = rotation.next(state, OWNER, 0, AT)
    seen = set()
    for i in range(1, 90):
        codes = rotation.next(state, OWNER, i*.5, AT+i*.5)
        assert not set(codes).intersection(first)
        seen.update(codes)
        rotation.complete(codes, codes, DAY)
    assert set(front)-set(first) <= seen
    assert len(seen & later.keys()) >= 400
    rotation.complete(first, first[1:], DAY)
    assert first[0] in rotation.repair
    for i in range(90, 95):
        codes = rotation.next(state, OWNER, i*.5, AT+i*.5)
        rotation.complete(codes, set(codes)-{first[0]}, DAY)
        if first[0] in codes:
            break
    assert first[0] not in rotation.repair


def test_receipt_cutoff_and_late_snapshot_cannot_rewind_activity():
    state = chain.Book(DAY)
    state.observe("webull", {CODE: OPRA}, AT, started=3)
    state.observe("webull", {CODE: replace(OPRA, gamma=1, volume=500)}, AT+1, started=2)
    assert state.webull[CODE] == OPRA and state.receipts["webull"][CODE] == AT
    backup = public.ChainBatch()
    backup[DAY] = ([ROW], Counter(C=1))
    backup.receipts[DAY] = int((AT-1)*1e9)
    assert state.merge([DAY], backup, AT-.25)[1][DAY][0] == [ROW]
    assert state.merge([DAY], backup, AT)[1][DAY][0] == [OPRA]
    assert not state.merge([DAY], backup, AT-1.1)[1]
    state.observe("webull", {CODE: replace(OPRA, oi=None)}, AT+2, started=4)
    assert state.merge([DAY], backup, AT+2)[1][DAY][0] == [ROW]
    assert not state.merge([DAY], {}, AT+2)[1]


def test_memory_pairs_are_owner_and_connection_scoped_and_never_skip_bad_latest(tmp_path):
    tape.quotes.reset(OWNER)
    for delay in (5, 3, 2, 1, .5):
        tape.quotes.append(OWNER, ("641", "641.10", (AT-delay)*1000, int((AT-delay+.1)*1e9)))
    quote = chain.midpoint(tmp_path, OWNER, AT, AT-2.1)
    assert quote.at == AT-2 and quote.received == pytest.approx(AT-1.9)
    assert not tape.quotes.recent("2"*64)
    with pytest.raises(ValueError):
        chain.midpoint(tmp_path, OWNER, AT+7, AT-2)
    tape.quotes.append(OWNER, ("654", "641", AT*1000, int(AT*1e9)))
    with pytest.raises(ValueError):
        chain.midpoint(tmp_path, OWNER, AT, AT-1)
    tape.quotes.reset(OWNER)
    assert not tape.quotes.recent(OWNER)


def test_silent_quotes_despite_prints_and_shortened_equity_session():
    start, end = session(date(2026, 12, 24))
    assert not trading(start-.01) and trading(start) and not trading(end)
    assert session(date(2026, 12, 25)) is None
    with pytest.raises(tape.FeedFailure, match="quotes_silent"):
        tape.check_activity({"last_tick_ns": int((start+20)*1e9)}, start, start+20)
    tape.check_activity({}, start, end-900)
    assert chain.book(OWNER, DAY) is not chain.book(OWNER, NEXT)


def test_archive_backlog_does_not_block_valuation_or_rewrite_receipts(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    original = chain.persist
    def hold(*args):
        entered.set()
        assert release.wait(4)
        original(*args)
    monkeypatch.setattr(chain, "persist", hold)
    ns = int(AT*1e9)
    with SnapshotWriter(tmp_path) as writer:
        try:
            for i in range(10):
                writer.submit(ns+i, [CODE, PUT], {CODE: OPRA})
            assert entered.wait(3)
            assert writer.queue.qsize() and writer.saved == 0
            state = chain.Book(DAY)
            state.observe("webull", {CODE: OPRA}, AT)
            assert state.merge([DAY], {DAY: ([ROW], Counter(C=1))}, AT)[1][DAY][0] == [OPRA]
        finally:
            release.set()
    assert writer.saved == 10 and writer.failed == 0
    with closing(sqlite3.connect(tmp_path/"webull.sqlite3")) as db:
        rows = db.execute("SELECT received_ns,payload FROM batches ORDER BY received_ns").fetchall()
        assert [t for t, _ in rows] == list(range(ns, ns+10))
        assert all(json.loads(zlib.decompress(blob))["missing"] == [PUT] for _, blob in rows)


def test_sqlite_contention_retries_identical_record(tmp_path):
    with closing(chain.connect(tmp_path, "webull")) as db, closing(sqlite3.connect(
            tmp_path/"webull.sqlite3", check_same_thread=False)) as blocker:
        db.execute("PRAGMA busy_timeout=100")
        blocker.execute("BEGIN IMMEDIATE")
        done = Event()
        def unlock():
            done.wait(.125)
            blocker.rollback()
        thread = Thread(target=unlock)
        thread.start()
        batch = chain.encode("session", int(AT*1e9), [CODE], {CODE: OPRA})
        try:
            chain.persist(db, tmp_path, [batch])
        finally:
            done.set()
            thread.join()
        assert db.execute("SELECT * FROM batches").fetchall() == [batch]


def sweep(monkeypatch, *, fail_front=False, fail_wide=False, at=AT):
    collector = feed.Collector()
    collector.owner = OWNER
    collector.delivery = CONTRACT
    monkeypatch.setattr(reclaim, "time", lambda: at)
    monkeypatch.setattr(feed, "collector", collector)
    monkeypatch.setattr(feed, "time", SimpleNamespace(time=lambda: at, time_ns=lambda: int(at*1e9),
                                                       monotonic=time.monotonic, sleep=time.sleep))
    release = asyncio.Event()
    async def active():
        return [DAY, NEXT]
    async def front(day, batch, *, front):
        assert front and day == DAY
        if fail_front:
            raise public.FeedError("Public connection interrupted")
        batch[DAY] = ([replace(ROW, side=side, quoted=at-1) for side in "CP"], Counter(C=1, P=1))
        batch.receipts[DAY] = int((at-.5)*1e9)
    async def tail(days, *, separate_front):
        assert separate_front and days == [NEXT]
        await release.wait()
        if fail_wide:
            raise public.FeedError("Public rate limit", 60)
        result = public.ChainBatch()
        result[NEXT] = ([replace(ROW, day=NEXT, side=side, quoted=at-1) for side in "CP"], Counter(C=1, P=1))
        result.receipts[NEXT] = int((at-.1)*1e9)
        return result
    async def paired(*args):
        return Quote(641, at-1, at-.5), CONTRACT, Quote(26145, at-1.1, at-.8, at-.3)
    monkeypatch.setattr(collector, "paired", paired)
    return collector, SimpleNamespace(active=active, chain=front, chains=tail, front_ms=123, paused=None), release


def test_snapshot_scan_reuses_book_and_drains_at_each_boundary(tmp_path, monkeypatch):
    bell, close = session(DAY)
    clock = SimulatedClock()
    clock.now = bell-7201
    clock.time = lambda: clock.now
    clock.is_set = lambda: clock.now >= close+90
    monkeypatch.setattr(webull, "time", clock)
    monkeypatch.setattr(webull, "owner_hash", lambda root: OWNER)
    monkeypatch.setattr(webull, "load_config", lambda *args: None)
    state = chain.book(OWNER, DAY)
    state.install({CODE: DAY})
    rotations = []

    def rotate(stop, root, owner, book, cfg, folder, receipts, *, until):
        rotations.append((clock.time(), until, book))
        clock.now = until

    monkeypatch.setattr(webull, "pipeline", rotate)
    webull.scan(clock, None, tmp_path)
    assert rotations == [(bell-7200, bell-300, state), (bell, close+90, state)]


def test_early_and_regular_publication_gaps_are_measured_separately():
    from app.services.collection_diagnostics import Diagnostics
    bell = session(DAY)[0]
    events = Diagnostics()
    for at in (bell-314, bell-302, bell+3, bell+13):
        events.publication("qqq_today", at)
    assert [e["gap_ms"] for e in events.read()[0]] == [0, 12000, 0, 10000]


def test_premarket_front_and_wide_commit_for_display_only(tmp_path, monkeypatch):
    bell = session(DAY)[0]
    pause = bell-300
    at = pause-2
    c, client, release = sweep(monkeypatch, at=at)
    state = chain.book(OWNER, DAY)
    state.observe("webull", {CODE: replace(OPRA, quoted=at-1, traded=at-1)}, at-.5)
    path = history.location(tmp_path, OWNER)

    async def exercise():
        await c.cycle(client, None, tmp_path, path)
        release.set()
        await c.wide_task
        await asyncio.gather(*c.public_writes)

    asyncio.run(exercise())
    assert c.committed["premarket"] and c.latest["all"]["premarket"]
    assert c.committed["scopes"]["today"]["coverage"]["webull"] == 1
    assert not state.pending and not state.targets and state.start == bell
    for scope in ("auto", "all"):
        early = c.view(OWNER, CONTRACT, scope, at+.5)
        assert early["status"] == "live" and early["expires"] == pause
        assert c.view(OWNER, CONTRACT, scope, pause)["status"] == "closed"
        assert c.view(OWNER, CONTRACT, scope, bell)["status"] == "stale"
    with closing(history.readonly(path)) as db:
        assert history.context(db, CONTRACT, at+.5, consumer="display")
        assert not history.context(db, CONTRACT, at+.5, consumer="committed")
    assert not reclaim.primary_walls(OWNER, CONTRACT, datetime.fromtimestamp(at+.5, timezone.utc))
    monkeypatch.setattr(feed.time, "time", lambda: pause)
    with pytest.raises(feed.PairUnavailable) as fault:
        feed.publication_time(state, at)
    assert fault.value.phase == "session_boundary"
    state.observe("webull", {CODE: replace(OPRA, quoted=bell)}, bell)
    assert CODE in state.pending and state.pending[CODE] == (bell, 1)


@pytest.mark.parametrize("tail_down", [False, True])
def test_independent_front_commit_survives_late_or_failed_broad_sweep(tmp_path, monkeypatch, tail_down):
    c, client, release = sweep(monkeypatch, fail_wide=tail_down)
    state = chain.book(OWNER, DAY)
    state.observe("webull", {CODE: OPRA}, AT-.5)
    path = history.location(tmp_path, OWNER)
    now = datetime.fromtimestamp(AT+.5, timezone.utc)

    async def exercise():
        await asyncio.wait_for(c.cycle(client, None, tmp_path, path), 3)
        front = c.committed
        assert front and set(front["scopes"]) == {"today", "nearest"}
        assert front["qqq_received"] == AT-.5 and front["recorder_at"] == AT-.3
        assert front["scopes"]["today"]["coverage"]["webull"] == 1
        assert c.view(OWNER, CONTRACT, "auto", AT+.1)["status"] == "live"
        assert c.view("wrong", CONTRACT, "auto", AT+.1).get("health") is None
        assert len(qqq_detail(*qqq_inputs(c, OWNER, CONTRACT, "auto", AT+.1))["series"]) == 2
        assert reclaim.primary_walls(OWNER, CONTRACT, now)
        assert not c.wide_task.done()
        release.set()
        await c.wide_task
        await asyncio.gather(*c.public_writes)
        assert c.committed is front and c.latest["today"] is front
        assert len(c.basis.pairs) == 1
        assert reclaim.primary_walls(OWNER, CONTRACT, now)
        assert not reclaim.primary_walls(OWNER, CONTRACT, now+timedelta(seconds=20))
        if tail_down:
            assert "all" not in c.latest and c.public_retry > time.monotonic()+55
        else:
            assert set(c.latest["all"]["scopes"]) == {"all", "week"}
            assert c.view(OWNER, CONTRACT, "all", AT+.1)["status"] == "live"
            assert len(qqq_detail(*qqq_inputs(c, OWNER, CONTRACT, "all", AT+.1))["series"]) == 4
            assert len(qqq_detail(*qqq_inputs(c, OWNER, CONTRACT, "next", AT+.1))["series"]) == 2
            assert len(qqq_detail(*qqq_inputs(c, OWNER, CONTRACT, "today", AT+.1))["series"]) == 2
    asyncio.run(exercise())
    with closing(history.readonly(path)) as db:
        assert not history.context(db, CONTRACT, AT-.01)
        assert history.context(db, CONTRACT, AT+.5)["available"] == AT
        assert db.execute("SELECT count(*) FROM levels").fetchone() == (1,)
    with closing(history.readonly(tmp_path/chain.STORE/OWNER/"public.sqlite3")) as db:
        batches = db.execute("SELECT received_ns,payload FROM batches").fetchall()
        assert len(batches) == 1
        clocks = json.loads(zlib.decompress(batches[0][1]))["receipts_ns"]
        assert clocks[str(DAY)] == int((AT-.5)*1e9)
        assert batches[0][0] == max(clocks.values())
    assert len(feed.last_observations(path, AT+.5)) == (1 if tail_down else 2)


def test_public_front_outage_needs_complete_inventory_and_ninety_percent(tmp_path, monkeypatch):
    c, client, release = sweep(monkeypatch, fail_front=True)
    state = chain.book(OWNER, DAY)
    state.install({CODE: DAY, PUT: DAY})
    state.observe("webull", {CODE: OPRA, PUT: replace(OPRA, side="P", oi=None)}, AT-1)
    async def exercise():
        release.set()
        with pytest.raises(feed.FeedError):
            await c.cycle(client, None, tmp_path, tmp_path/"levels.sqlite3")
        await c.wide_task
        assert not c.committed
        state.observe("webull", {PUT: replace(OPRA, side="P")}, AT)
        await c.cycle(client, None, tmp_path, tmp_path/"levels.sqlite3")
        await c.wide_task
        await asyncio.gather(*c.public_writes)
        assert c.committed["scopes"]["today"]["coverage"]["webull"] == 2
    asyncio.run(exercise())


def test_recovery_requires_new_valid_pair_and_distinguishes_invalid_samples(monkeypatch, tmp_path):
    c = feed.Collector()
    c.owner = OWNER
    future = Quote(26145, AT-.4)
    monkeypatch.setattr(feed, "time", SimpleNamespace(time=lambda: AT, monotonic=time.monotonic))
    async def latest(*args):
        return Quote(641, AT-.25), CONTRACT, future
    monkeypatch.setattr(c, "read_pair", latest)
    status = tmp_path/"status.json"
    status.write_text(json.dumps(dict(at=datetime.fromtimestamp(AT-5.25, timezone.utc).isoformat())))
    result = asyncio.run(c.synchronized(status, tmp_path, feed.PairUnavailable("recorder_quality"),
                                       None, time.monotonic()))
    assert result[2] == future and len(c.basis.pairs) == 1
    assert feed.health.recoveries == {"recorder_quality": 1}
    with pytest.raises(feed.PairUnavailable) as fault:
        asyncio.run(c.synchronized(status, tmp_path, (Quote(641, AT-3), CONTRACT, future),
                                   None, time.monotonic()))
    assert fault.value.phase == "basis" and len(c.basis.pairs) == 1


@pytest.mark.parametrize("stall,fault,delivery,success", [
    (True, "synchronization", CONTRACT, True),
    (False, "synchronization", CONTRACT, False),
    (True, "recorder_quality", CONTRACT, False),
    (True, "midpoint", "CON.F.US.MNQ.M27", False),
])
def test_shared_stall_allows_one_bounded_local_pair_only(monkeypatch, tmp_path, stall, fault, delivery, success):
    c = feed.Collector()
    c.owner, c.delivery = OWNER, CONTRACT
    clock = SimulatedClock()
    monkeypatch.setattr(feed, "time", clock)
    monkeypatch.setattr(feed.diagnostics, "recovering", lambda: stall)
    async def wait(seconds):
        clock.wait(seconds)
    monkeypatch.setattr(feed.asyncio, "sleep", wait)
    calls = []
    async def read(status, root, client):
        calls.append(client)
        if len(calls) == 1:
            raise feed.PairUnavailable(fault)
        return Quote(641, clock.time()-.25), delivery, Quote(26145, clock.time()-.4)
    monkeypatch.setattr(c, "read_pair", read)
    job = c.synchronized(tmp_path/"absent", tmp_path, feed.PairUnavailable("midpoint"), "public", 990)
    if success:
        assert asyncio.run(job)[1] == CONTRACT
        assert len(c.basis.pairs) == 1
    else:
        with pytest.raises(feed.PairUnavailable):
            asyncio.run(job)
        assert not c.basis.pairs
    assert calls == (["public", None] if stall and fault != "recorder_quality" else ["public"])
    assert clock.now <= 1002.5


@pytest.mark.parametrize("fault", ["different_connection", "preconnect_book", "subscribing",
                                   "missing_clock", "preconnect_health", "reversed_book"])
def test_recorder_reconnect_requires_a_coherent_pair_of_receipts(monkeypatch, tmp_path, fault):
    c = feed.Collector()
    c.owner = OWNER
    monkeypatch.setattr(feed, "time", SimpleNamespace(time=lambda: AT, monotonic=time.monotonic))
    monkeypatch.setattr(chain, "midpoint", lambda root, owner, now, at: Quote(641, at))
    status = tmp_path/"status.json"
    health = tmp_path/"depth-recordings-v1/recording-health.json"
    health.parent.mkdir()
    def stamp(age):
        return datetime.fromtimestamp(AT-age, timezone.utc).isoformat()
    common = dict(state="recording", at=stamp(.25), pid=42, started_at=stamp(600),
                  connection_started_at=stamp(2))
    sample = dict(received_at=stamp(.5), provider_age_ms=dict(bid=250, ask=300), best_bid=26144.75,
                  best_ask=26145.25, quality_flags=[], source_capture_id="one")
    def publish(problem=None):
        h = dict(common, owner_hash=OWNER)
        book = dict(sample)
        s = dict(common, data_live=False, contract_id=CONTRACT,
                 recording=dict(run_id="one", contract_totals=dict(latest=book)))
        if problem == "different_connection":
            h["connection_started_at"] = stamp(600)
        elif problem == "preconnect_book":
            book["received_at"] = stamp(2.1)
        elif problem == "subscribing":
            s["state"] = "subscribing"
        elif problem == "missing_clock":
            del s["connection_started_at"]
        elif problem == "preconnect_health":
            h["at"] = stamp(2.2)
        elif problem == "reversed_book":
            book["received_at"] = stamp(.1)
        health.write_text(json.dumps(h))
        status.write_text(json.dumps(s))
    publish(fault)
    with pytest.raises(feed.PairUnavailable) as error:
        asyncio.run(c.read_pair(status, tmp_path, None))
    expected = "recorder_sample" if fault == "reversed_book" else "recorder_reconnect"
    assert error.value.phase == expected and not c.basis.pairs
    waits = []
    async def next_publication(delay):
        waits.append(delay)
        publish()
    monkeypatch.setattr(feed.asyncio, "sleep", next_publication)
    result = asyncio.run(c.synchronized(status, tmp_path, error.value, None, time.monotonic()))
    assert result[2].at == pytest.approx(AT-.8, abs=1e-6)
    assert len(waits) == len(c.basis.pairs) == 1
    assert 0 < waits[0] <= 5.75 and feed.health.recoveries == {expected: 1}


def test_opening_sample_from_before_the_bell_requires_a_new_pair(monkeypatch, tmp_path):
    opening = session(DAY)[0]
    c = feed.Collector()
    c.owner = OWNER
    monkeypatch.setattr(feed, "time", SimpleNamespace(time=lambda: opening+1, monotonic=time.monotonic))
    state = iter([opening-.25, opening+.5])
    monkeypatch.setattr(feed, "recorder", lambda *_: (CONTRACT, Quote(26145, next(state))))
    monkeypatch.setattr(chain, "midpoint", lambda root, owner, now, at: Quote(641, at))
    status = tmp_path/"status.json"
    status.write_text(json.dumps(dict(at=datetime.fromtimestamp(opening-4.4, timezone.utc).isoformat())))
    with pytest.raises(feed.PairUnavailable) as fault:
        asyncio.run(c.read_pair(status, tmp_path, None))
    assert fault.value.phase == "session_boundary" and not c.basis.pairs
    result = asyncio.run(c.synchronized(status, tmp_path, fault.value, None, time.monotonic()))
    assert result[0].at == result[2].at == opening+.5
    assert len(c.basis.pairs) == 1 and feed.health.recoveries == {"session_boundary": 1}


@pytest.mark.parametrize("day", [DAY, date(2026, 12, 24)])
def test_close_during_valuation_or_calculation_is_a_boundary_miss(monkeypatch, tmp_path, day):
    state = chain.Book(day)
    end = state.end
    c = feed.Collector()
    pair = Quote(641, end-1), CONTRACT, Quote(26145, end-1)
    monkeypatch.setattr(feed, "time", SimpleNamespace(time=lambda: end, monotonic=time.monotonic))
    for missed in (pair, feed.PairUnavailable("session_boundary")):
        with pytest.raises(feed.PairUnavailable) as fault:
            asyncio.run(c.synchronized(None, tmp_path, missed, None, time.monotonic()))
        assert fault.value.phase == "session_boundary"
    assert not c.basis.pairs and not feed.health.recoveries
    with pytest.raises(feed.PairUnavailable) as fault:
        feed.publication_time(state, end-.01)
    assert fault.value.phase == "session_boundary"
    monkeypatch.setattr(feed.time, "time", lambda: end-.1)
    assert feed.publication_time(state, end-.2) == end-.1
    with pytest.raises(feed.PairUnavailable) as fault:
        feed.publication_time(state, end-.05)
    assert fault.value.phase == "clock"


def test_public_rate_limit_stops_other_routes_and_connect_does_not_clear_pause(monkeypatch):
    calls = []
    def denied(*args):
        calls.append(args[0])
        raise public.FeedError("Public rate limit", 67)
    client = public.PublicQQQ("fixture", denied)
    client.path, client.renew = "sample/", float("inf")
    monkeypatch.setattr(public, "trading", lambda _: True)
    async def exercise():
        with pytest.raises(public.FeedError):
            await client.chains([DAY, NEXT])
        with pytest.raises(public.FeedError) as error:
            await client.connect()
        assert error.value.retry >= 65
        with pytest.raises(public.FeedError):
            await client.spot()
    asyncio.run(exercise())
    assert calls == ["sample/option-chain"]


def test_webull_uses_one_shared_contract_budget_and_independent_ticks():
    from app.services import webull_options
    assert webull.listing is webull_options.directory
    assert webull_options.ticks is not webull.snapshots
    assert (webull.listing.limit, webull.snapshots.limit, webull_options.ticks.limit) == (60, 300, 300)
    assert webull.listing.target == 48


def test_windows_shared_status_is_bounded_and_replaced_atomically(tmp_path):
    path = tmp_path/"health.json"
    path.write_text('{"ok": true}')
    assert metrics.status_json(path) == {"ok": True}
    path.write_bytes(b" "*262145)
    with pytest.raises(ValueError):
        metrics.status_json(path)


def test_missing_responses_cannot_starve_quiet_series_or_fake_a_complete_receipt():
    state, front, _ = inventory()
    rotation = PriorityRotation()
    state.anchor = Quote(641, AT)
    seen = set()
    for i in range(150):
        t = i*60/270
        codes = rotation.next(state, OWNER, t, AT+t)
        seen.update(codes)
        rotation.complete(codes, set(codes)-{CODE}, DAY, t+.25)
    assert not front.keys()-seen
    assert rotation.unreceived == {CODE}
    assert rotation.stats()["front_seconds"] is None
    for i in range(150, 200):
        t = i*60/270
        codes = rotation.next(state, OWNER, t, AT+t)
        rotation.complete(codes, codes, DAY, t+.25)
        if CODE in codes:
            break
    assert rotation.stats()["front_seconds"] >= 150*60/270


@pytest.mark.parametrize("precise", [False, True])
def test_pipeline_real_workers_out_of_order_paced_reused_and_drained(tmp_path, monkeypatch, precise):
    # The first response waits for two other requests. No lock is held across I/O.
    owner = OWNER
    state, front, _ = inventory()
    state.end = time.time()+30
    state.anchor = Quote(641, time.time())
    gate = metrics.Endpoint(300, 270, precise=precise)
    monkeypatch.setattr(webull, "snapshots", gate)
    monkeypatch.setattr(webull, "owner_hash", lambda root: owner)
    monkeypatch.setattr(webull, "health", metrics.Health())
    stop, allow_first = Event(), Event()
    begin, finish, sessions, closed = [], [], set(), set()

    class Reply:
        status_code = 200
        def __init__(self, codes, index):
            self.codes, self.index = codes, index
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def json(self):
            if not self.index:
                assert allow_first.wait(5)
            if self.index == 2:
                allow_first.set()
            if self.index >= 6:
                stop.set()
            finish.append(self.index)
            return [dict(symbol=c, delay_minutes=0, strike_price=str(int(c[-8:])/1000),
                         open_interest="200", gamma=".11", bid="1.4", ask="1.5",
                         quote_time=int(time.time()*1000)) for c in self.codes]

    class Http:
        def __enter__(self):
            sessions.add(self)
            return self
        def __exit__(self, *args):
            closed.add(self)
        def get(self, url, params, **kwargs):
            assert url == "https://"+webull.HOST+webull.PATH
            assert not kwargs["allow_redirects"] and not self.trust_env
            codes = params["symbols"].split(",")
            assert len(set(codes)) == len(codes) == 20
            index = len(begin)
            begin.append((time.monotonic(), codes))
            return Reply(codes, index)

    monkeypatch.setattr(webull.requests, "Session", Http)
    folder = tmp_path/"snapshots"
    folder.mkdir()
    receipts = dict(batches=0, missing=0, failures=0, returned=0)
    try:
        webull.pipeline(stop, tmp_path, owner, state, dict(app_key="app", app_secret="fixture"), folder, receipts)
    finally:
        allow_first.set()
    assert finish[0] == 1 and 0 in finish
    assert 2 <= len(sessions) <= 3 and closed == sessions
    assert all(b[0]-a[0] >= .20 for a,b in zip(begin, begin[1:]))
    assert not set(begin[0][1]) & set(begin[1][1]+begin[2][1])
    assert gate.total == len(finish) == receipts["recorded"] == receipts["batches"]
    assert not receipts["archive_lost"] and not receipts["failures"]
    assert state.webull.keys() & front.keys()
    with closing(history.readonly(tmp_path/"webull.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM batches").fetchone() == (len(finish),)


def test_tape_busy_commit_preserves_real_time_quotes_and_durable_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(tape, "MIN_FREE", 0)
    health = dict(quote=0, tick=0, rejected=0, uncommitted=0)
    batch = tape.Batch(health, OWNER)
    tape.quotes.reset(OWNER)
    message = tape.MESSAGES["Quote"](basic=dict(symbol="QQQ", timestamp=str(int(time.time()*1000))),
                                     bids=[dict(price="641", size="5")], asks=[dict(price="641.1", size="7")])
    payload = SimpleNamespace(topic="quote", payload=message.SerializeToString())
    path = tmp_path/"qqq.sqlite3"
    with closing(sqlite3.connect(path, check_same_thread=False)) as db, closing(sqlite3.connect(path)) as blocked:
        tape.prepare(db, tmp_path)
        with tape.ThreadPoolExecutor(max_workers=1) as worker:
            blocked.execute("BEGIN IMMEDIATE")
            try:
                batch.receive(None, None, payload)
                batch.submit(db, worker)
                batch.receive(None, None, payload)
                assert chain.midpoint(tmp_path, OWNER, time.time()+.05).price == pytest.approx(641.05)
                assert not health["quote"] and len(batch.pending) == 1
            finally:
                blocked.rollback()
            batch.submit(db, worker, drain=True)
        assert health["quote"] == 2 and health["uncommitted"] == 0
        assert db.execute("SELECT count(*) FROM events").fetchone() == (2,)


def test_idle_wal_handle_allows_checkpoint_and_never_creates_new_stores(tmp_path):
    path = tmp_path/"webull.sqlite3"
    with closing(chain.connect(tmp_path, "webull")):
        pass
    absent = tmp_path/"no.sqlite3"
    handles = feed.hold_archives((path, absent))
    try:
        assert len(handles) == 1 and not handles[0].in_transaction and not absent.exists()
        chain.save(tmp_path, "webull", "session", 3, [CODE], {CODE: OPRA})
        assert (tmp_path/"webull.sqlite3-wal").is_file()
        with closing(chain.connect(tmp_path, "webull")) as db:
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    finally:
        for db in handles:
            db.close()


def test_simultaneous_snapshot_completions_wait_for_actual_windows_clock(monkeypatch):
    ticks = iter([100, 100, 100, 112])
    delays = []
    monkeypatch.setattr(webull, "time", SimpleNamespace(time_ns=lambda: next(ticks), sleep=delays.append))
    clock = webull.ReceiptClock()
    assert clock() == 100 and clock() == 112 and len(delays) == 2
    monkeypatch.setattr(webull.time, "time_ns", lambda: 20)
    with pytest.raises(tape.FeedFailure, match="local_clock"):
        clock()



def test_small_universe_deduplicates_partial_wide_refills():
    state = chain.Book(DAY)
    state.anchor = Quote(641, AT)
    state.install({CODE: DAY, PUT: DAY, chain.symbol(replace(ROW, day=NEXT)): NEXT})
    rotation = PriorityRotation()
    for i in range(25):
        codes = rotation.next(state, OWNER, i*1.5, AT+i*1.5)
        assert set(codes) == set(state.directory)
        assert len(codes) == 3
        rotation.complete(codes, codes, DAY, i*1.5+.3)


def test_public_account_budget_across_concurrent_routes_and_receipt_before_parse(monkeypatch):
    starts = []
    def transport(path, payload, token):
        starts.append(time.perf_counter())
        return {"receipt": time.time_ns()}
    monkeypatch.setattr(public, "trading", lambda _: True)
    monkeypatch.setattr(public, "public_account", metrics.Endpoint(600, 420))
    client = public.PublicQQQ("fixture", transport)
    client.renew = float("inf")
    async def exercise():
        paths = ["quotes", "option-chain", "option-expirations"]*4
        answers = await asyncio.gather(*(client.request(f"fixture/{p}", timed=True) for p in paths))
        assert all(value["receipt"] <= clock for value, clock in answers)
    asyncio.run(exercise())
    assert len(starts) == 12
    assert all(b-a >= .14 for a,b in zip(starts, starts[1:]))
    assert public.public_account.peak_second(time.monotonic()) <= 7


def test_slow_public_dispatch_keeps_full_spacing_without_waiting_for_http(monkeypatch):
    monkeypatch.setattr(public, "trading", lambda _: True)
    starts = []
    other = Event()
    account = metrics.Endpoint(600, 420)
    original = account.start
    def delayed(stamp):
        if not starts:
            time.sleep(.2)
        original(stamp)
    monkeypatch.setattr(account, "start", delayed)
    monkeypatch.setattr(public, "public_account", account)
    def transport(path, payload, token):
        starts.append((path, time.perf_counter()))
        if path.endswith("quotes"):
            assert other.wait(2)
        else:
            other.set()
        return {}
    client = public.PublicQQQ("fixture", transport)
    async def exercise():
        await asyncio.gather(client.request("test/quotes"), client.request("test/option-chain"))
    asyncio.run(exercise())
    assert [path for path, _ in starts] == ["test/quotes", "test/option-chain"]
    assert starts[1][1]-starts[0][1] >= .14
    assert account.total == 2


def test_public_tail_after_seven_seconds_uses_fresh_local_pair_without_an_extra_vote(tmp_path, monkeypatch):
    c, client, release = sweep(monkeypatch)
    async def exercise():
        await c.cycle(client, None, tmp_path, tmp_path/"levels.sqlite3")
        old = c.committed
        votes = list(c.basis.pairs)
        assert old and len(votes) == 1
        monkeypatch.setattr(feed.time, "time", lambda: AT+8)
        monkeypatch.setattr(feed, "recorder", lambda *args: (CONTRACT, Quote(26145, AT+7.8)))
        monkeypatch.setattr(chain, "midpoint", lambda *args: Quote(641, AT+7.75))
        release.set()
        await c.wide_task
        await asyncio.gather(*c.public_writes)
        assert c.latest["all"]["valued"] == AT+8 and c.latest["all"]["qqq_at"] == AT+7.75
        assert c.committed is old and list(c.basis.pairs) == votes
        assert feed.health.recoveries["wide_expiry"] == 1
    asyncio.run(exercise())


def test_full_sweep_can_progress_while_first_wall_waits_for_durability(tmp_path, monkeypatch):
    c, client, release = sweep(monkeypatch)
    entered, resume = Event(), Event()
    original = feed.archive
    def blocked(path, data):
        if data.get("partition") == "front":
            entered.set()
            assert resume.wait(5)
        return original(path, data)
    monkeypatch.setattr(feed, "archive", blocked)
    async def exercise():
        path = tmp_path/"levels.sqlite3"
        task = asyncio.create_task(c.cycle(client, None, tmp_path, path))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            release.set()
            await asyncio.wait_for(c.wide_task, 3)
            assert c.latest["all"]["partition"] == "wide"
            assert not c.committed and not feed.as_of(path, AT+1)
            assert not reclaim.primary_walls(OWNER, CONTRACT, datetime.fromtimestamp(AT+1, timezone.utc))
        finally:
            resume.set()
            await task
            await asyncio.gather(*c.public_writes)
        assert c.committed and c.committed["partition"] == "front"
        assert len(feed.health.commits) == 1
    asyncio.run(exercise())


def test_failed_front_without_directory_still_archives_later_series(tmp_path, monkeypatch):
    c, client, release = sweep(monkeypatch, fail_front=True)
    async def exercise():
        release.set()
        with pytest.raises(public.FeedError):
            await c.cycle(client, None, tmp_path, tmp_path/"levels.sqlite3")
        await c.wide_task
        await asyncio.gather(*c.public_writes)
        assert not c.committed and not c.latest and feed.health.publications["wide_failed"] == 1
    asyncio.run(exercise())
    with closing(history.readonly(tmp_path/chain.STORE/OWNER/"public.sqlite3")) as db:
        assert db.execute("SELECT returned FROM batches").fetchall() == [(2,)]



def test_transport_outage_does_not_fan_out_or_consume_the_reserved_slot(monkeypatch):
    monkeypatch.setattr(public, "trading", lambda _: True)
    calls = []
    def transport(path, payload, token):
        calls.append(payload["expirationDate"])
        if calls[-1] != DAY.isoformat():
            raise public.TransportError("Public connection interrupted")
        return {"baseSymbol": "QQQ"}
    client = public.PublicQQQ("fixture", transport)
    client.path, client.renew = "fixture/", float("inf")
    async def exercise():
        with pytest.raises(public.FeedError):
            await client.chains([DAY+timedelta(days=i) for i in range(1, 31)], separate_front=True)
        assert len(calls) == 3
        assert await client.request("fixture/option-chain", {"expirationDate": DAY.isoformat()}, front=True)
    asyncio.run(exercise())
    assert len(calls) == 4 and calls[-1] == DAY.isoformat()


def test_failure_in_optional_comparison_does_not_suppress_live_wall(tmp_path, monkeypatch):
    c, client, release = sweep(monkeypatch)
    def damaged(*args):
        raise ValueError("invalid sample")
    monkeypatch.setattr(c.comparison, "observed", damaged)
    async def exercise():
        release.set()
        await c.cycle(client, None, tmp_path, tmp_path/"levels.sqlite3")
        await c.wide_task
        await asyncio.gather(*c.public_writes)
        assert c.comparison.latest["status"] == "unavailable"
        assert c.committed is c.latest["today"] and c.committed is not None
    asyncio.run(exercise())


@pytest.mark.parametrize("partition", ["front", "wide"])
def test_first_wall_write_retries_busy_partition_with_identical_clocks(tmp_path, monkeypatch, partition):
    c, client, release = sweep(monkeypatch)
    path = tmp_path/"levels.sqlite3"
    original = feed._insert
    attempts = []

    def busy_once(path, data, payload):
        if data["partition"] == partition:
            attempts.append(payload)
            if len(attempts) == 1:
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
        original(path, data, payload)

    monkeypatch.setattr(feed, "_insert", busy_once)

    async def exercise():
        try:
            await c.cycle(client, None, tmp_path, path)
        finally:
            release.set()
            await c.wide_task
            await asyncio.gather(*c.public_writes)
        assert c.committed is c.latest["today"] and c.committed["available"] == AT
        assert feed.health.publications == {"today": 1, "wide": 1}

    asyncio.run(exercise())
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    with closing(history.readonly(path)) as db:
        assert db.execute("SELECT available FROM levels").fetchall() == [(AT,)]
        assert db.execute("SELECT available FROM wide_levels").fetchall() == [(AT,)]
