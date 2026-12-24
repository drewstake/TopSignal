from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
import json
import sqlite3
from threading import Barrier, Event, Lock
import time
from types import SimpleNamespace
import zlib

import pytest
import requests

from app.services import (collection_diagnostics as audit, collection_host, qqq_chain, qqq_health, qqq_reconciliation,
                          webull_context, webull_http as http, webull_options as op)
from app.services.webull_tape import FeedFailure

DAY = date(2026, 12, 23)
HOURS = op.session(DAY)
START = int(HOURS[0]*1000)
CODE = "QQQ261223C00675000"
OTHER = CODE.replace("C", "P")


class Reply:
    def __init__(self, status, **headers):
        self.status_code = status
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def json(self):
        return {"message": "Header x-access-token is invalid PRIVATE", "code": "PRIVATE"}


@pytest.fixture
def access(tmp_path, monkeypatch):
    path = tmp_path/"sealed"
    path.touch()
    calls = []
    def read(file, owner):
        assert file == path and owner == "owner"
        calls.append(owner)
        return dict(app_key="PRIVATE", app_secret="PRIVATE", access_token="token"+str(len(calls)))
    monkeypatch.setattr(http, "load_config", read)
    return http.market_config(path, "owner"), calls


def test_concurrent_denials_share_one_reload_and_one_probe(access):
    cfg, loads = access
    assert cfg is http.market_config(cfg.path, "owner")
    both = Barrier(2)
    lock = Lock()
    seen = []
    def get(url, headers, **kwargs):
        with lock:
            seen.append(headers)
            index = len(seen)
        if index <= 2:
            both.wait(timeout=3)
            return Reply(401)
        if index == 3:
            time.sleep(.15)
            assert len(seen) == 3
        return Reply(200)
    gates = [qqq_health.Endpoint(300, 270, label="trades") for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(http.get, SimpleNamespace(get=get), Event(), gate, cfg, op.TICKS, {})
                for gate in gates]
        for job in jobs:
            job.result(timeout=4)
    assert len(loads) == 2 and len(seen) == 4 and cfg.denials == 0
    assert len({h["x-signature-nonce"] for h in seen}) == len({h["x-signature"] for h in seen}) == 4
    assert [h["x-access-token"] for h in seen] == ["token1", "token1", "token2", "token2"]
    assert all(h["x-timestamp"].endswith("Z") for h in seen)
    assert all(g.total == 2 and g.errors == 1 for g in gates)


def test_persistent_401_suppresses_other_starts_and_ignores_old_success(access):
    cfg, loads = access
    gate = qqq_health.Endpoint(300)
    with pytest.raises(FeedFailure, match="http_401") as denied:
        http.get(SimpleNamespace(get=lambda *a, **kw: Reply(401)), Event(), gate, cfg, op.TICKS, {})
    assert gate.total == len(loads) == 2 and denied.value.retry == 2
    cfg.complete(0, "ok", 0)
    assert cfg.denials == 2
    other = qqq_health.Endpoint(300)
    with pytest.raises(FeedFailure, match="auth_backoff"):
        http.get(None, Event(), other, cfg, op.TICKS, {})
    assert other.total == 0


@pytest.mark.parametrize("status,delay", [(403, 300), (417, 0), (429, 91), (503, 91), (401, 91)])
def test_long_provider_delays_and_nonretryable_denials(access, status, delay):
    cfg, _ = access
    gate = qqq_health.Endpoint(300, 270)
    auxiliary = gate.reserve(24)
    headers = {"Retry-After": "91"} if delay == 91 else {}
    with pytest.raises(FeedFailure) as exc:
        http.get(SimpleNamespace(get=lambda *a, **kw: Reply(status, **headers)),
                 Event(), gate, cfg, op.TICKS, {})
    assert exc.value.retry == delay and gate.total == 1
    assert (auxiliary.paused_until > gate.clock()+89) == (status == 429)
    assert gate.throttles == int(status == 429)


def test_transport_failure_uses_one_new_admission_and_sanitizes(access, monkeypatch):
    cfg, _ = access
    calls = []
    events = audit.Diagnostics()
    monkeypatch.setattr(qqq_health, "diagnostics", events)
    def get(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise requests.Timeout("PRIVATE")
        return Reply(200)
    gate = qqq_health.Endpoint(300, label="stocks")
    http.get(SimpleNamespace(get=get), Event(), gate, cfg, op.TICKS, {})
    assert gate.total == 2
    assert [r["reason"] for r in events.read()[0]] == ["timeout", "recovered"]
    assert "PRIVATE" not in json.dumps(events.read())


def test_private_diagnostics_survive_reopen_without_response_text(tmp_path, monkeypatch):
    events = audit.Diagnostics()
    monkeypatch.setattr(qqq_health, "diagnostics", events)
    monkeypatch.setattr(webull_context, "FLOOR", 0)
    gate = qqq_health.Endpoint(300, label="stocks")
    gate.start()
    gate.finish(gate.clock(), "http_401", **audit.error_fields(Reply(401)))
    gate.finish(gate.clock(), "PRIVATE")
    gate.finish(gate.clock())
    rows, lost = events.read()
    assert not lost and rows[0]["token"] == 1 and rows[1]["reason"] == "unavailable"
    archive = webull_context.Archive(tmp_path)
    archive.save(dict(at=HOURS[0], collection_events=rows), [])
    archive.close()
    with closing(sqlite3.connect(tmp_path/"context.sqlite3")) as db:
        raw = zlib.decompress(db.execute("SELECT payload FROM frames").fetchone()[0])
    assert b"PRIVATE" not in raw and json.loads(raw)["collection_events"] == rows
    events.event("trades", "poll_gap", gap_ms=60000)
    events.committed(rows[-1]["id"])
    assert len(events.read()[0]) == 1


def test_host_counters_do_not_sum_virtual_copies_or_collect_identifiers():
    def table(ptr, size, ordered):
        table = ptr._obj
        table.count = 4
        for row, index in zip(table.rows, (20, 5, 3, 2)):
            row.index, row.kind, row.status = index, 6, 5
            row.unicast, row.errors, row.discards = 500, 7, 14
            row.address[0] = 123
        table.rows[2].status = 0
        table.rows[3].kind = 24
        return 0
    def tcp(values, family):
        values[11] = family
        return 0
    kernel = SimpleNamespace(GetSystemTimes=lambda *_: False, GlobalMemoryStatusEx=lambda *_: False)
    ip = SimpleNamespace(GetIfTable=table, GetTcpStatisticsEx=tcp)
    assert collection_host.c.sizeof(collection_host._Interface) == 860
    assert collection_host._counters(kernel, ip) == dict(interface=5, errors=7, discards=14, rx=0, tx=0,
        resets4=0, resets6=0, in4=0, out4=0, in6=0, out6=0, retransmits4=2, retransmits6=23)


def test_qqq_stall_yields_only_optional_work_without_releasing_cooldowns(monkeypatch):
    counters = audit.Diagnostics()
    monkeypatch.setattr(qqq_health, "diagnostics", counters)
    gate = qqq_health.Endpoint(300, 270, label="snapshots")
    auxiliary = gate.reserve(24)
    auxiliary.finish(auxiliary.clock(), "timeout", .5)
    assert not counters.recovering()
    gate.finish(gate.clock(), "timeout", .5)
    assert counters.recovering() and counters.pressure_until >= counters.stall_until
    assert gate.next > gate.clock()
    auxiliary.finish(auxiliary.clock(), "http_429", 120)
    assert gate.paused_until > gate.clock()+119
    deadline = counters.stall_until
    monkeypatch.setattr(audit, "time", SimpleNamespace(monotonic=lambda: deadline))
    assert not counters.recovering()


def tick(offset, qty=1):
    return dict(time=str(START+offset), volume=str(qty), price="1.25", side="B")


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(op, "capacity", lambda _: None)
    monkeypatch.setattr(op.time, "time_ns", lambda: (START+50000)*1_000_000)
    with closing(sqlite3.connect(tmp_path/"options.sqlite3")) as db:
        op.prepare(db, tmp_path)
        yield db


def test_premarket_separate_from_regular_and_asof_volume(db, monkeypatch):
    offered = []
    monkeypatch.setattr(op.context_feed, "offer", lambda *args: offered.extend(args[-1]))
    rows = [tick(42, 500), tick(20, 4), tick(-10), tick(-300000), tick(-300001, 5),
            tick(-7200000, 6), tick(-7200001), tick(-86400000)]
    target = qqq_reconciliation.benchmark(15, HOURS[0]+.020, HOURS[0]+1, *HOURS)
    for _ in range(2):
        op.poll(db, SimpleNamespace(prints=lambda *_: rows), {}, CODE, HOURS, "session",
                owner="test", target=target)
    assert offered == rows[:2]
    assert db.execute("SELECT count(*),sum(volume) FROM prints").fetchone() == (2, 504)
    assert db.execute("SELECT count(*),sum(volume) FROM premarket_prints").fetchone() == (2, 11)
    assert db.execute("SELECT observed,status FROM reconciliation").fetchone() == (15, "matched")
    assert not qqq_reconciliation.benchmark(10, HOURS[0]-86400, HOURS[0], *HOURS)
    assert not qqq_reconciliation.benchmark(10, HOURS[0]+5, HOURS[0], *HOURS)


def test_early_overlap_recovers_rolled_off_quantity_without_touching_regular_flow(db, monkeypatch):
    clock = SimpleNamespace(now=HOURS[0]-1800)
    clock.time = lambda: clock.now
    clock.time_ns = lambda: round(clock.now*1e9)
    clock.perf_counter = time.perf_counter
    monkeypatch.setattr(op, "time", clock)
    early = [tick(-3000000-i) for i in range(1141)]
    current = [tick(i+1) for i in reversed(range(59))]
    lost = tick(-7100000, 298)
    calls = []
    def prints(cfg, code, limit):
        calls.append((code, limit))
        return early+[lost] if clock.now < HOURS[0] else current+early
    client = SimpleNamespace(prints=prints, stop=Event())
    for _ in range(2):
        op.premarket_pass(db, client, {}, [CODE], HOURS[0], clock.now+30)
    assert not db.execute("SELECT 1 FROM prints").fetchone()
    assert not db.execute("SELECT 1 FROM polls").fetchone()
    assert not db.execute("SELECT 1 FROM reconciliation").fetchone()
    clock.now = HOURS[0]+10
    target = qqq_reconciliation.benchmark(1498, HOURS[0]+.059, HOURS[0]+1, *HOURS)
    assert op.poll(db, client, {}, CODE, HOURS, "session", target=target)[:2] == (59, 0)
    assert calls == [(CODE, 1200)]*3
    assert db.execute("SELECT count(*),sum(volume) FROM premarket_prints").fetchone() == (1142, 1439)
    assert db.execute("SELECT observed,status FROM reconciliation").fetchone() == (1498, "matched")
    assert db.execute("SELECT sum(volume) FROM prints").fetchone()[0] == 59


def test_premarket_deadlines_and_session_filters(db, monkeypatch):
    start = HOURS[0]
    for lead in op.EARLY_READS:
        assert op.premarket_slot(start-lead+20, start) == start-lead
        assert op.premarket_slot(start-lead+60, start) is None
    assert op.premarket_slot(start-120, start) is None
    assert op.premarket_slot(start, start) is None
    clock = SimpleNamespace(time=lambda: start-280, time_ns=lambda: int((start-280)*1e9))
    monkeypatch.setattr(op, "time", clock)
    rows = [tick(-290000), tick(-300000), tick(-300001), tick(-7200001)]
    calls = []
    client = SimpleNamespace(stop=Event(), prints=lambda *args: calls.append(args) or rows)
    op.premarket_pass(db, client, {}, [CODE]*100, start, start-205)
    op.premarket_pass(db, client, {}, [CODE], start, start-280)
    client.stop.set()
    op.premarket_pass(db, client, {}, [CODE], start, start-205)
    assert len(calls) == 84
    assert db.execute("SELECT trade_ms FROM premarket_prints").fetchall() == [(START-300001,)]


def test_wide_overlap_includes_next_expiry_wing_without_changing_core():
    symbols = [f"QQQ2612{expiry}{side}{strike*1000:08d}"
               for expiry in (24, 28) for side in "CP" for strike in range(669, 690)]
    core = op.nearest(symbols, 679)
    early = op.nearest(symbols, 679, widths=op.EARLY_WIDTHS)
    assert len(early) == 84 and len(core) == 44 and set(core) < set(early)
    assert "QQQ261228P00669000" in set(early)-set(core)


def test_busy_qqq_contract_skips_redundant_small_read_and_cools(db, monkeypatch):
    monkeypatch.setattr(op.time, "time", lambda: HOURS[0]+50)
    schedule = op.Schedule()
    calls = []
    def prints(cfg, code, count):
        calls.append(count)
        return [tick(100-i) for i in range(100)]
    for _ in range(3):
        op.poll(db, SimpleNamespace(prints=prints), {}, CODE, HOURS, "session", schedule=schedule)
    assert calls == [1200, 1200, 100]
    assert db.execute("SELECT count(*) FROM prints").fetchone()[0] == 100


def test_poll_store_keeps_wal_between_batches_but_commits_each_poll(tmp_path, monkeypatch):
    checks = []
    monkeypatch.setattr(op, "capacity", checks.append)
    monkeypatch.setattr(op.time, "time_ns", lambda: (START+50000)*1_000_000)
    with closing(op.PollStore()) as store:
        with store.sweep(tmp_path) as first:
            assert first.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            assert first.execute("PRAGMA synchronous").fetchone() == (2,)
            assert first.execute("PRAGMA wal_autocheckpoint").fetchone()[0] > 0
            op.poll(first, SimpleNamespace(prints=lambda *_: [tick(1)]), {}, CODE, HOURS, "session")
        assert not first.in_transaction
        path = tmp_path/"options.sqlite3"
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as reader:
            assert reader.execute("SELECT count(*) FROM polls").fetchone() == (1,)
        with store.sweep(tmp_path) as second:
            assert first is second
        assert checks == [tmp_path]*2
        def full(folder):
            raise FeedFailure("low_disk")
        with monkeypatch.context() as change:
            change.setattr(op, "capacity", full)
            with pytest.raises(FeedFailure, match="low_disk"), store.sweep(tmp_path):
                pytest.fail("Low disk allowed another poll")
        with pytest.raises(sqlite3.ProgrammingError):
            first.execute("SELECT 1")
        with store.sweep(tmp_path) as reopened:
            assert reopened.execute("SELECT count(*) FROM prints").fetchone() == (1,)
    with pytest.raises(sqlite3.ProgrammingError):
        reopened.execute("SELECT 1")


def test_missing_print_repaired_after_restart_without_fabricating_or_retiming(db, tmp_path, monkeypatch):
    rows, calls = [tick(20, 3)], []
    def fetch(cfg, code, count):
        calls.append(count)
        return rows
    client = SimpleNamespace(prints=fetch)
    target = qqq_reconciliation.benchmark(8, HOURS[0]+.020, HOURS[0]+1, *HOURS)
    op.poll(db, client, {}, CODE, HOURS, "session", target=target)
    assert db.execute("SELECT expected,observed,status FROM reconciliation").fetchone() == (8, 3, "pending")
    assert db.execute("SELECT sum(volume) FROM prints").fetchone()[0] == 3
    schedule = op.Schedule()
    schedule.restore(tmp_path/"options.sqlite3", HOURS[0])
    state = qqq_chain.Book(DAY)
    assert schedule.batch(state, [OTHER], HOURS[0]+53, "session") == [OTHER, CODE]
    monkeypatch.setattr(op.time, "time_ns", lambda: (START+53000)*1_000_000)
    rows.append(tick(10, 5))
    op.poll(db, client, {}, CODE, HOURS, "session", schedule=schedule)
    assert calls == [1200, 1200] and schedule.repaired == 1 and not schedule.repairs
    assert db.execute("SELECT observed,status FROM reconciliation").fetchone() == (8, "matched")
    assert db.execute("SELECT count(*),count(distinct received_ns) FROM prints").fetchone() == (2, 2)


def test_unrecoverable_difference_stops_after_two_attempts_and_stays_visible(db):
    schedule = op.Schedule()
    state = qqq_chain.Book(DAY)
    target = qqq_reconciliation.benchmark(21455, HOURS[0]+.020, HOURS[0]+1, *HOURS)
    client = SimpleNamespace(prints=lambda *_: [tick(20)])
    for _ in range(3):
        schedule.batch(state, [CODE], HOURS[0]+90, "session")
        op.poll(db, client, {}, CODE, HOURS, "session", schedule=schedule, target=target)
    assert not schedule.repairs and schedule.attempts == 2
    assert db.execute("SELECT expected-observed,status FROM reconciliation").fetchone() == (21454, "unresolved")
    assert db.execute("SELECT count(*) FROM prints").fetchone()[0] == 1


def test_restart_gap_prioritizes_active_series_within_existing_budget(db, tmp_path):
    op.poll(db, SimpleNamespace(prints=lambda *_: []), {}, CODE, HOURS, "session")
    schedule = op.Schedule()
    schedule.restore(tmp_path/"options.sqlite3", HOURS[0])
    schedule.committed(CODE, (START+110883)*1_000_000, None, 0, 0, False, "session")
    assert schedule.gaps == 1
    state = qqq_chain.Book(DAY)
    state.targets[OTHER] = (0, START+70000, 2)
    assert schedule.batch(state, [CODE], HOURS[0]+111, "session") == [CODE, OTHER]
    assert OTHER in schedule.catchup
    state.polled[OTHER] = HOURS[0]+112
    assert schedule.batch(state, [CODE], HOURS[0]+113, "session") == [CODE]


def test_observation_during_poll_remains_pending():
    state = qqq_chain.Book(DAY)
    state.pending[CODE] = (HOURS[0], 5)
    state.receipts["webull"][CODE] = HOURS[0]+.2
    state.consumed(CODE, HOURS[0]+.3, requested=HOURS[0])
    assert CODE in state.pending


def test_window_cut_cannot_be_cleared_by_old_match(db, monkeypatch):
    schedule = op.Schedule()
    target = qqq_reconciliation.benchmark(1, HOURS[0]+.010, HOURS[0]+1, *HOURS)
    rows = [tick(10)]
    client = SimpleNamespace(prints=lambda *_: rows)
    op.poll(db, client, {}, CODE, HOURS, "session", schedule=schedule, target=target)
    rows = [tick(1600-i) for i in range(1200)]
    schedule.catchup.add(CODE)
    assert op.poll(db, client, {}, CODE, HOURS, "session", schedule=schedule, target=target)[1] == 1
    rows = [tick(1600)]
    schedule.repairing.add(CODE)
    op.poll(db, client, {}, CODE, HOURS, "session", schedule=schedule, target=target)
    assert db.execute("SELECT status,cut_ms FROM reconciliation").fetchone() == ("pending", START+1600)
    updated = qqq_reconciliation.benchmark(1201, HOURS[0]+1.6, HOURS[0]+2, *HOURS)
    op.poll(db, client, {}, CODE, HOURS, "session", schedule=schedule, target=updated)
    assert db.execute("SELECT status,cut_ms FROM reconciliation").fetchone() == ("matched", 0)


def test_poll_gap_and_its_window_persist_atomically(db, tmp_path, monkeypatch):
    schedule = op.Schedule()
    client = SimpleNamespace(prints=lambda *_: [tick(20)])
    op.poll(db, client, {}, CODE, HOURS, "session", schedule=schedule)
    monkeypatch.setattr(op.time, "time_ns", lambda: (START+110883)*1_000_000)
    op.poll(db, client, {}, CODE, HOURS, "session", schedule=schedule)
    resumed = op.Schedule()
    resumed.restore(tmp_path/"options.sqlite3", HOURS[0])
    assert resumed.gaps == 1 and resumed.gap_end-resumed.gap_start == pytest.approx(60.883)
    assert db.execute("SELECT count(*) FROM prints").fetchone()[0] == 1


def test_closing_summary_never_treats_unverified_or_excess_volume_as_complete(db, monkeypatch):
    now = HOURS[1]+180
    monkeypatch.setattr(op.time, "time_ns", lambda: int(now*1e9))
    client = SimpleNamespace(prints=lambda *_: [tick(20, 9)])
    op.poll(db, client, {}, CODE, HOURS, "backfill")
    target = qqq_reconciliation.benchmark(8, HOURS[0]+.020, now-1, *HOURS)
    op.poll(db, client, {}, OTHER, HOURS, "backfill", target=target)
    summary = qqq_reconciliation.summary(db, HOURS[0])
    assert summary == {"no_closing_benchmark": {"series": 1, "difference": None},
                       "excess": {"series": 1, "difference": -1}}
