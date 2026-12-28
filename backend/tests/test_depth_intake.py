import asyncio
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
import gzip
import json
from threading import Event
import time

from app.services.depth_capture import active_mnq
from tools.depth_recording import SegmentRecorder, verify_segments
from tools.depth_totals import TotalsRecorder
from tools.record_market_depth import OrderedCapture, RollCheck

H = "CON.F.US.MNQ.H27"
M = "CON.F.US.MNQ.M27"


def rows(raw):
    verify_segments(raw.path)
    return [json.loads(line) for file in sorted(raw.path.glob("*.ndjson.gz"))
            for line in gzip.open(file, "rb")]


def wait_until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(.005)


def test_burst_above_old_queue_limit_keeps_all_inputs_in_order(tmp_path, monkeypatch):
    raw = SegmentRecorder(tmp_path, "a"*64)
    pair = TotalsRecorder(raw)
    blocked, release = Event(), Event()
    derive = pair.derive
    seen = []

    def hold(event):
        if not seen:
            blocked.set()
            assert release.wait(10)
        seen.append(event["index"])
        derive(event)

    monkeypatch.setattr(pair, "derive", hold)
    intake = OrderedCapture(raw, pair)
    try:
        intake.append(H, "connect", {})
        assert blocked.wait(3)
        for i in range(2000):
            intake.append(H, "quote", dict(seq=i))
        wait_until(lambda: raw.index == 2001)
        assert intake.status()["skipped_derivations"] == 0
    finally:
        release.set()
        intake.close()
    assert seen == list(range(1, 2002))
    assert intake.status()["contract_totals"]["backlog_bytes"] == 0
    assert len(rows(raw)) == 2001


def test_full_totals_queue_resets_before_resuming_and_masks_old_samples(tmp_path, monkeypatch):
    raw = SegmentRecorder(tmp_path, "a"*64)
    pair = TotalsRecorder(raw)
    blocked, release = Event(), Event()
    derive = pair.derive
    start = datetime.now(timezone.utc)

    def hold(event):
        if event["index"] == 4:
            blocked.set()
            assert release.wait(10)
        derive(event)

    monkeypatch.setattr(pair, "derive", hold)
    intake = OrderedCapture(raw, pair, totals_limit=3)

    def send(i, kind="quote", **payload):
        stamp = (start + timedelta(milliseconds=i*300)).isoformat()
        intake.append(H, kind, dict(timestamp=stamp, **payload), received_at=stamp, monotonic_ns=i*300_000_000)

    try:
        send(1, "depth", type=2, price=100, volume=20)
        send(2, "depth", type=1, price=101, volume=30)
        send(3, "trade", price=100, volume=1)
        wait_until(lambda: pair.latest and pair.latest["source_index"] == 3)
        assert not pair.latest["quality_flags"]
        send(4)
        assert blocked.wait(3)
        for i in range(5, 8):
            send(i)
        send(8, "depth", type=2, price=100, volume=0)
        send(9, "trade", price=101, volume=1)
        wait_until(lambda: intake.status()["skipped_derivations"] == 2)
        assert intake.status()["contract_totals"]["latest"] is None
        release.set()
        wait_until(lambda: pair.latest["source_index"] == 7)
        assert intake.status()["contract_totals"]["recovering"]
        assert intake.status()["contract_totals"]["latest"] is None
        send(10, "depth", type=2, price=98, volume=7)
        send(11, "depth", type=1, price=99, volume=8)
        wait_until(lambda: pair.latest["source_index"] == 11)
        current = intake.status()["contract_totals"]
        assert current["enabled"] and not current["recovering"] and current["backlog_gaps"] == 1
        assert not current["latest"]["quality_flags"]
        assert current["latest"]["last_trade_price"] is None
        assert current["latest"]["bid_contracts"] == 7 and current["latest"]["ask_contracts"] == 8
        assert current["latest"]["features"]["baseline_warmup"]
    finally:
        release.set()
        intake.close()
    assert [row["index"] for row in rows(raw)] == list(range(1, 12))
    assert intake.status()["dropped_events"] == 0
    measurements = [r["payload"] for r in rows(pair.totals)]
    boundary, first, second = measurements[-3:]
    assert "gap" in boundary["quality_flags"] and "missing_side" in first["quality_flags"]
    assert boundary["derivation_gap"] == dict(reason="totals_backlog", first_index=8, last_index=9,
                                             through=(start + timedelta(milliseconds=2700)).isoformat())
    assert not boundary["execution_interval"]["valid"] and boundary["execution_interval"]["after_source_index"] is None
    assert boundary["generation"] == second["generation"] == measurements[-4]["generation"] + 1


def test_totals_byte_limit_recovers_repeatedly_and_seals_trailing_gap(tmp_path):
    raw = SegmentRecorder(tmp_path, "a"*64)
    pair = TotalsRecorder(raw)
    intake = OrderedCapture(raw, pair, totals_byte_limit=128)
    for i in range(1, 6):
        intake.append(H, "quote", {"large": "x"*150} if i % 2 else {}, monotonic_ns=i*300_000_000)
    intake.close()
    assert len(rows(raw)) == 5
    assert intake.status()["skipped_derivations"] == 3
    assert intake.status()["contract_totals"]["recovering"]
    assert intake.status()["contract_totals"]["latest"] is None
    result = [row["payload"] for row in rows(pair.totals)]
    assert [row["source_index"] for row in result] == list(range(1, 6))
    assert [row["source_index"] for row in result if "derivation_gap" in row] == [1, 3, 5]


def test_stalled_disk_keeps_order_and_counts_loss_before_resuming(tmp_path, monkeypatch):
    blocked, release = Event(), Event()
    raw = SegmentRecorder(tmp_path, "a"*64)
    write = raw.append

    def delay(*args, **kwargs):
        blocked.set()
        assert release.wait(5)
        return write(*args, **kwargs)

    monkeypatch.setattr(raw, "append", delay)
    intake = OrderedCapture(raw, limit=3)
    intake.append(H, "quote", {"seq": 0})
    assert blocked.wait(2)
    for i in range(1, 10):
        intake.append(H, "quote", {"seq": i})
    assert intake.status()["raw_backlog"] == 3
    assert intake.status()["dropped_events"] == 6
    release.set()
    intake.seal()
    intake.close()
    result = rows(raw)
    assert [r["payload"]["seq"] for r in result[:-1]] == [0, 1, 2, 3]
    assert result[-1]["kind"] == "gap"
    assert result[-1]["payload"]["lost"] == 6
    assert [r["index"] for r in result] == list(range(1, 6))


def test_stalled_and_failed_optional_derivation_cannot_interrupt_raw(tmp_path, monkeypatch):
    raw = SegmentRecorder(tmp_path, "a"*64)
    pair = TotalsRecorder(raw)
    blocked, release, finished = Event(), Event(), Event()

    def fail(event):
        blocked.set()
        assert release.wait(5)
        raise RuntimeError("private detail")

    monkeypatch.setattr(pair.book, "apply", fail)
    write = raw.append

    def write_and_mark(*args, **kwargs):
        event = write(*args, **kwargs)
        if event["index"] == 100:
            finished.set()
        return event

    monkeypatch.setattr(raw, "append", write_and_mark)
    intake = OrderedCapture(raw, pair)
    intake.append(H, "connect", {})
    assert blocked.wait(2)
    for seq in range(99):
        intake.append(H, "trade", dict(seq=seq))
    assert finished.wait(2)
    release.set()
    intake.close()
    assert [r["payload"]["seq"] for r in rows(raw)[1:]] == list(range(99))
    assert intake.status()["contract_totals"]["error"] == "RuntimeError"
    assert "private detail" not in json.dumps(intake.status())


def test_slow_and_failed_discovery_then_verified_roll(tmp_path):
    async def run():
        client = type("Client", (), {})()
        replies = [Future(), Future()]
        client.search_contracts = lambda **_: replies.pop(0).result()
        first, second = replies
        raw = SegmentRecorder(tmp_path, "a"*64)
        intake = OrderedCapture(raw)
        roll = RollCheck(client, active_mnq, H, 0)
        assert roll.poll(300, intake) is None
        await asyncio.sleep(0)
        assert roll.poll(306, intake) is None
        intake.append(H, "trade", dict(contractId=H, seq=1))
        first.set_exception(ConnectionError("private"))
        await asyncio.wait([roll.task], timeout=2)
        assert roll.poll(307, intake) is None and roll.uncertain_since
        assert roll.poll(337, intake) is None
        intake.append(H, "trade", dict(contractId=M, seq=2))
        intake.append(H, "trade", dict(contractId=H, seq=3))
        second.set_result([dict(id=M, active_contract=True, tick_size=.25, tick_value=.5)])
        await asyncio.wait([roll.task], timeout=2)
        assert roll.poll(338, intake) == M and not roll.uncertain_since
        intake.close()
        events = rows(raw)
        assert [r["payload"]["seq"] for r in events if r["kind"] == "trade"] == [1, 3]
        assert [r["payload"]["reason"] for r in events if r["kind"] == "gap"] == [
            "roll_unverified", "delivery_mismatch", "roll_reverified"]

    asyncio.run(run())
