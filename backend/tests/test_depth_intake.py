import asyncio
from concurrent.futures import Future
import gzip
import json
from threading import Event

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
