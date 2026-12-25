import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import sqlite3
from threading import Event
from types import SimpleNamespace

from fastapi import HTTPException, Response
import pytest

from app.nasdaq_gex_routes import terminal_context
from app.services import context_feed, webull_context as study, webull_tape as tape
from app.services.probabilistic_shadow import scope_hash
from app.services.qqq_levels import TRADING_TZ, Option, Quote
from tools import context_report

OWNER = scope_hash("viewer")
CONTRACT = "CON.F.US.MNQ.H27"
CASH = CONTRACT.replace("MNQ", "NQ")
NOW = datetime(2026, 12, 22, 19, 5, tzinfo=TRADING_TZ).timestamp()


def emit(batch, symbol, kind, now=NOW, dup=False, **kw):
    message = tape.MESSAGES[kind.title()](
        basic=dict(symbol=symbol, trading_session="ATH", timestamp=str(int(now*1000))), **kw)
    batch.receive(None, None, SimpleNamespace(topic=kind, payload=message.SerializeToString(), dup=dup))


def test_dedicated_qqq_and_http_basket_measure_sampled_pressure(monkeypatch):
    inbox = context_feed.Inbox(OWNER)
    monkeypatch.setattr(context_feed, "active", inbox)
    monkeypatch.setattr(tape, "time", SimpleNamespace(time_ns=lambda: int((NOW+.1)*1e9)))
    batch = tape.Batch(dict(rejected=0), OWNER)
    quote = dict(bids=[dict(price="499.99", size="50")], asks=[dict(price="500.01", size="30")])
    emit(batch, "NVDA", "quote", **quote)
    assert not batch.activity and not batch.rows
    emit(batch, "QQQ", "quote", **quote)
    emit(batch, "XYZ", "quote", **quote)
    batch.receive(None, None, SimpleNamespace(topic="notice", payload=b'{"type":1001,"drop":1}'))
    assert len(batch.rows) == 1 and batch.health["rejected"] == 2
    assert batch.health["provider_drop"] == 1 and batch.health["heartbeat"] > NOW
    meter = study.Equities()
    for args in inbox.drain():
        meter.stream(*args)
    meter.stock_ticks("NVDA", NOW+.1, [(NOW, 500.01, 30, "B"), (NOW-4, 500, 200, "S")])
    marks = meter.sample(NOW+1)
    assert marks["QQQ"]["price"] == 500 and "volume" not in marks["QQQ"]
    assert marks["NVDA"]["buy"] == 30 and marks["NVDA"]["sell"] == 0
    assert marks["NVDA"]["turnover"] == 500.01*30
    assert "volume" not in meter.sample(NOW+2)["NVDA"]
    assert meter.sample(NOW+4) == {}


def test_stock_quote_midpoint_and_trade_receipt_are_independent():
    meter = study.Equities()
    row = dict(symbol="MSFT", quote_time=NOW*1000, bid=100, ask=100.04)
    meter.snapshots([row, dict(row, symbol="QQQ"), dict(row, symbol="NVDA", bid=101),
                     dict(row, symbol="META", delay_minutes=15), dict(row, symbol="AVGO", bid=98)], NOW+.25)
    meter.stock_ticks("MSFT", NOW+.5, [(NOW-.1, 99, 35, "B")])
    meter.stock_ticks("QQQ", NOW+.5, [(NOW-.1, 99, 22, "S")])
    marks = meter.sample(NOW+1)
    assert list(marks) == ["MSFT"]
    assert marks["MSFT"]["trade_received"] == NOW+.5
    assert marks["MSFT"]["volume"] == 35 and marks["MSFT"]["price"] == pytest.approx(100.02)
    feed = meter.http_health(NOW+1)
    assert feed["quote"] == NOW+.25 and feed["tick"] == NOW+.5
    assert feed["latency"]["quote"]["last_ms"] == 250


def test_independent_http_health_and_primary_privacy(monkeypatch):
    at = NOW-8*3600
    monkeypatch.setattr(study.qqq_health.health, "stream", dict(state="subscribed", since=at,
                        heartbeat=at, capture="private", owner=OWNER, latency={"tick": {"late": 1}}))
    meter = study.Equities()
    obj = SimpleNamespace(equities=meter)
    assert study.Observer.connections(obj, at)["basket"]["state"] == "degraded"
    meter.snapshots([dict(symbol="MSFT", price=10, last_trade_time=at*1000)], at+.1)
    meter.stock_ticks("MSFT", at+.4, [(at, 10, 12, "S")])
    feeds = study.Observer.connections(obj, at+1)
    assert feeds["qqq"]["state"] == "subscribed" and feeds["qqq"]["latency"]["tick"]["late"] == 1
    assert feeds["basket"]["state"] == "polling"
    assert "private" not in json.dumps(feeds) and OWNER not in json.dumps(feeds)
    assert meter.http_health(at+10)["state"] == "degraded"


def test_fallback_distinguishes_afternoon_close_from_evening():
    marks = study.Equities()
    row = dict(symbol="AAPL", price=100, last_trade_time=int(NOW*1000))
    marks.snapshots([row, dict(row, symbol="NVDA", extend_hour_last_trade_time=int(NOW*1000),
                               extend_hour_last_price=50)], NOW+.1)
    snapshot = marks.sample(NOW+1)
    assert list(snapshot) == ["NVDA"] and snapshot["NVDA"]["price"] == 50
    assert not marks.sample(NOW+3600)


def test_archive_and_authenticated_read_are_independent_of_user_activity(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "FLOOR", 0)
    monkeypatch.setattr(study, "time", SimpleNamespace(time=lambda: NOW+.1))
    monkeypatch.setattr(study, "recorder", lambda *a, **kw: (CONTRACT, Quote(22000, NOW, NOW, NOW), 21999.75, 22000.25))
    monkeypatch.setattr("app.nasdaq_gex_routes.time", lambda: NOW+.2)
    folder = tmp_path/study.STORE/OWNER
    folder.mkdir(parents=True)
    receipt = tmp_path/"depth-recordings-v1"/"recording-health.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps(dict(owner_hash=OWNER)))
    archive = study.Archive(folder)
    inbox = context_feed.Inbox(OWNER)
    scanner = study.Scanner(Event(), tmp_path, tmp_path/"unused", inbox)
    pool = ThreadPoolExecutor(max_workers=1)
    observer = study.Observer(tmp_path, tmp_path/"status", scanner, archive, pool)
    inbox.push(("stocks", None, NOW, [dict(symbol="NVDA", extend_hour_last_trade_time=NOW*1000,
                                          extend_hour_last_price="112.5")]))
    try:
        frame = observer.sample()
        assert archive.saved == 1 and frame["future"]["ask"] == 22000.25
        assert frame["options"]["NDX"]["status"] == "closed"
        assert frame["participation"]["stocks"][0]["symbol"] == "NVDA"
        monkeypatch.setattr(study, "latest", (OWNER, frame, observer.health(NOW+.2)))
        response = Response()
        result = asyncio.run(terminal_context(response, contract=CASH, user="viewer"))
        assert response.headers["Cache-Control"] == "private, no-store"
        assert result["contract"] == CASH and result["status"] == "active"
        frame["index_cash"]["VIX"] = dict(price=17.25, at=NOW)
        assert study.view(OWNER, CONTRACT, NOW+1)["vix_cash"] == dict(at=NOW, price=17.25)
        assert "vix_cash" not in study.view(OWNER, CONTRACT, NOW+4)
        assert "vix_cash" not in study.view("another", CONTRACT, NOW+1)
        assert "health" not in asyncio.run(terminal_context(Response(), contract=CASH, user="another"))
        assert study.view(OWNER, CONTRACT.replace("H27", "M27"), NOW+1)["status"] == "unavailable"
        assert study.view(OWNER, CONTRACT, NOW+9)["status"] == "stale"
        monkeypatch.setattr(study, "latest", (OWNER, dict(frame, sampled=NOW-6), {}))
        assert study.view(OWNER, CONTRACT, NOW+1)["at"] == NOW-6
        assert study.view(OWNER, CONTRACT, NOW+2)["status"] == "stale"
        assert OWNER not in json.dumps(result, allow_nan=False)
        with pytest.raises(HTTPException):
            asyncio.run(terminal_context(Response(), contract="CON.F.US.MES.H27", user="viewer"))
        restored, = context_report.frames(tmp_path, NOW, NOW+1)
        assert restored["future"] == frame["future"]
        assert restored["options"] == frame["options"]
        assert archive.saved == 1
    finally:
        pool.shutdown()
        archive.close()


def test_context_keeps_mnq_transport_distinct_from_book_quality(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "FLOOR", 0)
    clock = NOW
    monkeypatch.setattr(study, "time", SimpleNamespace(time=lambda: clock))
    monkeypatch.setattr("app.services.qqq_collector.time", SimpleNamespace(time=lambda: clock))
    folder = tmp_path/study.STORE/OWNER
    folder.mkdir(parents=True)
    health = tmp_path/"depth-recordings-v1"/"recording-health.json"
    health.parent.mkdir()
    status = tmp_path/"status.json"
    def stamp(offset):
        return datetime.fromtimestamp(clock+offset, TRADING_TZ).isoformat()
    def publish(state, book_age, owner=OWNER, last_frame=None, errors=11):
        common = dict(at=stamp(0), pid=42, started_at="start", state=state, connection_started_at=stamp(-60))
        sample = dict(received_at=stamp(-book_age), source_capture_id="capture",
                      provider_age_ms=dict(bid=100, ask=200), best_bid=21000, best_ask=21000.5, quality_flags=[])
        health.write_text(json.dumps(dict(common, owner_hash=owner)))
        status.write_text(json.dumps(dict(common, data_live=False, contract_id=CONTRACT,
            reconnects=11, errors=errors, last_frame_at=last_frame or stamp(-.5), last_error="private",
            recording=dict(run_id="capture", contract_totals=dict(latest=sample)))))
    archive = study.Archive(folder)
    scanner = study.Scanner(Event(), tmp_path, tmp_path/"unused", context_feed.Inbox(OWNER))
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            observer = study.Observer(tmp_path, status, scanner, archive, pool)
            publish("subscribing", 10)
            first = observer.sample()
            assert first["future"] is None and first["mnq"]["status"] == "recorder_reconnect"
            assert first["mnq"]["read_ms"] >= 0 and first["mnq"]["reconnects"] == 11
            clock += 1
            publish("recording", 10)
            second = observer.sample()
            assert second["future"] is None and second["mnq"]["status"] == "recorder_sample"
            assert second["mnq"]["book_age_ms"] == 10000 and second["mnq"]["frame_age_ms"] == 500
            clock += 1
            publish("recording", 1, last_frame="private", errors="private")
            third = observer.sample()
            assert third["future"] and third["mnq"]["status"] == "valid"
            assert not {"frame_age_ms", "errors"}.intersection(third["mnq"])
            clock += 1
            publish("recording", 1, owner="b"*64)
            last = observer.sample()
            assert last["future"] is None and last["mnq"]["status"] == "unavailable"
            assert set(last["mnq"]) == {"status", "read_ms"}
            publish("recording", 1)  # The report resolves its path from the current recorder owner.
            saved = [r["mnq"] for r in context_report.frames(tmp_path, NOW, NOW+4)]
            assert saved == [r["mnq"] for r in (first, second, third, last)]
            assert "private" not in json.dumps(saved)
    finally:
        archive.close()


def test_public_receipts_cash_mapping_and_webull_tape_are_recorded_separately(tmp_path, monkeypatch):
    at = NOW-8*3600
    day = datetime.fromtimestamp(at, TRADING_TZ).date()
    monkeypatch.setattr(study, "time", SimpleNamespace(time=lambda: at+.2))
    monkeypatch.setattr(study, "recorder", lambda *_a, **_k: (CONTRACT, Quote(26100, at, at), 26099.75, 26100.25))
    monkeypatch.setattr(study, "FLOOR", 0)
    folder = tmp_path/study.STORE/OWNER
    folder.mkdir(parents=True)
    receipt = tmp_path/"depth-recordings-v1"/"recording-health.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps(dict(owner_hash=OWNER)))
    archive = study.Archive(folder)
    inbox = context_feed.Inbox(OWNER)
    scanner = study.Scanner(Event(), tmp_path, tmp_path/"unused", inbox)
    feed = study.IndexFeed(OWNER)
    with ThreadPoolExecutor(max_workers=1) as pool:
        observer = study.Observer(tmp_path, tmp_path/"status", scanner, archive, pool, feed)
        try:
            for _ in range(3):
                at += 5
                rows = {f"NDXP{day:%y%m%d}{side}{strike*1000:08d}":
                        Option(side, day, strike, 10, .01, .22, at, bid=1, ask=2, bid_at=at, ask_at=at)
                        for strike in (25995, 26000, 26005) for side in "CP"}
                feed.cash = {"NDX": Quote(26000, at, at+.1), "SPX": Quote(6000, at-4, at)}
                feed.pending.put_nowait(("NDX", day, at+.1, rows))
                frame = observer.sample()
                assert frame["public_chains"] == [("NDX", day.isoformat(), at+.1, 6)]
                assert frame["inputs"] == [] and list(frame["index_cash"]) == ["NDX"]
                assert frame["index_cash"]["NDX"]["at"] == at
                assert not frame["options"]["NDX"]["flow"]
            model = frame["options"]["NDX"]
            assert model["sources"] == {"public": 6, "webull": 0}
            assert model["spot_source"] == "cash" and model["basis"] == 100
            assert model["walls"][0]["price"] == model["walls"][0]["strike"]+100
            assert archive.db.execute("SELECT count(*) FROM prints").fetchone()[0] == 0
            assert archive.saved == 3
            at += 5
            assert not observer.sample()["index_cash"]
            saved = list(context_report.frames(tmp_path, at-25, at+1))
            assert saved[-2]["options"]["NDX"] == model
            assert saved[-2]["public_chains"][0][-1] == 6
            assert all(code not in json.dumps(saved) for code in rows)
        finally:
            archive.close()


def test_slow_native_read_never_blocks_recorder_or_crosses_deliveries(tmp_path, monkeypatch):
    started, release = Event(), Event()
    calls = []
    monkeypatch.setattr(study, "time", SimpleNamespace(time=lambda: calls[-1][1]+.2, monotonic=lambda: 1.))

    def slow(contract, cutoff):
        calls.append((contract, cutoff))
        started.set()
        release.wait(3)
        return dict(mark_age=85, walls=[dict(price=21000)])

    with ThreadPoolExecutor(max_workers=1) as pool:
        native = study.NativeComparison(tmp_path/"unused", pool)
        native.reader.optional = slow
        assert native.prices(CONTRACT, NOW) == []
        assert started.wait(1)
        try:
            for offset in range(1, 21):
                assert native.prices(CONTRACT, NOW+offset) == []
            assert not native.pending.done() and len(calls) == 1
        finally:
            release.set()
        native.pending.result(timeout=1)
        rollover = CONTRACT.replace("H27", "M27")
        assert native.prices(rollover, NOW+21) == []
        native.pending.result(timeout=1)
        assert native.prices(rollover, NOW+22) == [21000]
        assert native.prices(rollover, NOW+26) == []
        assert native.prices(CONTRACT, NOW+27) == []
        native.pending.result(timeout=1)
        assert native.prices(rollover, NOW+28) == []


def test_restarts_preserve_first_observation_and_storage_floor(tmp_path, monkeypatch):
    row = ("SPXW261223C07300000", int(NOW*1000), 10., 250, "B", 1)
    archive = study.Archive(tmp_path)
    monkeypatch.setattr(study, "FLOOR", 0)
    for t in (NOW, NOW+1):
        archive.save({"at": t}, [(*row, t)])
        archive.close()
    monkeypatch.setattr(study, "FLOOR", 10**30)
    archive.save({"at": NOW+2}, [])
    assert archive.saved == 2 and archive.failed == 1 and archive.status == "storage_error"
    db = sqlite3.connect(tmp_path/"context.sqlite3")
    try:
        assert db.execute("SELECT received FROM prints").fetchall() == [(NOW,)]
        assert db.execute("SELECT count(*) FROM frames").fetchone()[0] == 2
    finally:
        db.close()


def test_context_off_host_disabled(monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_ENV", "test")
    monkeypatch.setattr(study, "cache_root", lambda: pytest.fail("no private store reads"))
    asyncio.run(study.supervise())
