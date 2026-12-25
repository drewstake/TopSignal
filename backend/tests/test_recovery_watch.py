import hashlib
import json
import sys
import time

import pytest

from tools import recovery_watch as watch


def test_no_viewer_or_api_required_for_host_outage_and_recovery(tmp_path):
    sample = tmp_path / "private.json"
    log = tmp_path / "alerts"
    config = {
        "state": str(tmp_path / "receiver.json"),
        "probe": [sys.executable, "-c", "import sys;print(open(sys.argv[1]).read())", str(sample)],
        "notify": [sys.executable, "-c",
                   "import sys;open(sys.argv[1],'a').write(sys.stdin.read()+'\\n')", str(log)],
    }
    checks = dict.fromkeys(watch.CHECKS, True)
    for value in [None, "corrupt", json.dumps({"at": time.time()-100, "checks": checks}),
                  json.dumps({"at": time.time(), "checks": checks})]:
        if value:
            sample.write_text(value)
        watch.watch(config)
    events = [json.loads(row) for row in log.read_text().splitlines()]
    assert [(e["incident"], e["state"]) for e in events] == [
        ("host_heartbeat", "alert"), ("host_heartbeat", "recovered")]


def test_independent_incidents_survive_outage_and_delivery_failure(tmp_path):
    state = tmp_path / "watch.json"
    ok = dict.fromkeys(watch.CHECKS, True)
    bad = dict(ok, exposure_resolved=False, worker=False, execution_backup=False, trade_progress=False)
    events = []
    with pytest.raises(OSError):
        watch.observe(state, dict(at=100, checks=bad), 100, lambda event: (_ for _ in ()).throw(OSError()))
    watch.observe(state, {}, 103, events.append)
    watch.observe(state, dict(at=104, checks=bad), 104, events.append)
    assert [e["incident"] for e in events if e["state"] == "recovered"] == ["host_heartbeat"]
    watch.observe(state, dict(at=105, checks=ok), 105, events.append)
    assert len(events) == 10
    assert not json.loads(state.read_bytes())["open"]


def test_only_real_depth_and_successful_writes_count_during_session():
    status = dict(state="recording", at=200, last_frame_at=200,
                  storage=dict(budget_bytes=20*watch.GIB, bytes=19*watch.GIB,
                               free_bytes=30*watch.GIB, reserve_bytes=10*watch.GIB, scan_stalled=False),
                  recording=dict(last_depth_at=0, last_durable_at=0))
    assert watch.recorder(status, 200, True) == dict(recorder=True, transport=True, depth_data=False,
                                                      durable_write=False, capacity=False)
    status["storage"]["bytes"] = 100
    assert all(watch.recorder(status, 200, False).values())
    status["recording"] = dict(last_depth_at=199, last_durable_at=198)
    assert all(watch.recorder(status, 200, True).values())


def test_receipt_never_promotes_one_scope_to_full_recovery(tmp_path):
    generation = "a"*32
    directory = tmp_path / "restore-checks" / (generation+"-1")
    directory.mkdir(parents=True)
    manifest = directory / "backup-manifest.json"
    manifest.write_text(json.dumps(dict(created_at="day", files={"trade-progress-v1/progress.sqlite3": {"bytes": 21}})))
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    (tmp_path / "latest-verified.json").write_text(json.dumps(dict(identity=generation, sha256=digest)))
    (tmp_path / "backup-receipts").mkdir()
    (tmp_path / "backup-receipts" / (generation+".json")).write_text(json.dumps(dict(
        status="verified", restore=dict(restored_to=str(directory), verified=True), manifest_sha256=digest,
        last_verified_at="day", last_restore_at="day", verified_files=1, verified_bytes=21)))
    rows = watch.inventory(tmp_path)
    assert rows["progress"]["verified"] == "day"
    assert rows["postgres"]["verified"] is None
    assert rows["options"]["missing"]
    manifest.write_text("{}")
    with pytest.raises(ValueError, match="pin"):
        watch.inventory(tmp_path)
