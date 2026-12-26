import hashlib
import json
import sys
import time

import pytest

from tools import recovery_watch as watch
from tools import recovery_host as host


def test_host_delivery_is_independent_and_resumes_from_disk(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    local, email = [], []
    monkeypatch.setattr(host, "event_log", local.append)
    monkeypatch.setattr(host, "email_adapter", lambda _: pytest.fail("email not yet authorized"))
    healthy = dict.fromkeys(watch.CHECKS, True)
    failed = dict(healthy, exposure_resolved=False)
    host.cycle(tmp_path, dict(at=100, checks=failed), 100)
    assert watch.read(state / "status.json")["email_configured"] is False
    assert len(local) == 1 and not (state / "email.json").exists()
    (tmp_path / "gmail.dpapi").write_bytes(b"fixture")

    def offline(event):
        raise OSError("mail offline")
    monkeypatch.setattr(host, "email_adapter", offline)
    host.cycle(tmp_path, dict(at=120, checks=failed), 120)
    assert watch.read(state / "status.json")["email"] == "retry"
    host.cycle(tmp_path, dict(at=150, checks=healthy), 150)
    assert [e["state"] for e in local] == ["alert", "recovered"]
    monkeypatch.setattr(host, "email_adapter", email.append)
    for now in (180, 210):
        host.cycle(tmp_path, dict(at=now, checks=healthy), now)
    assert [e["state"] for e in email] == ["alert", "recovered"]
    assert [e["at"] for e in email] == [120, 150]
    assert watch.read(state / "status.json")["open"] == []
    assert set(host.TITLES) == watch.CHECKS | {"host_heartbeat", "test"}


def test_host_email_is_private_and_requires_success_before_replacing_secret(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    smtp = MagicMock()
    monkeypatch.setattr(host.smtplib, "SMTP_SSL", smtp)
    monkeypatch.setattr(host, "dpapi", lambda value, machine: b"protected" if machine else pytest.fail())
    server = smtp.return_value.__enter__.return_value
    server.send_message.return_value = {}
    address = "testfixture@gmail.com"
    (tmp_path / "host.json").write_text(json.dumps(dict(email=address)))
    host.provision(tmp_path, "abcd efgh ijkl mnop")
    server.login.assert_called_once_with(address, "abcdefghijklmnop")
    assert smtp.call_args.args == ("smtp.gmail.com", 465)
    assert smtp.call_args.kwargs["context"].check_hostname
    mail = server.send_message.call_args.args[0]
    assert mail["To"] == mail["From"] == address and "Test" in mail["Subject"]
    assert "abcdefghijklmnop" not in mail.as_string()
    assert (tmp_path / "gmail.dpapi").read_bytes() == b"protected"
    server.send_message.return_value = {address: (550, "refused")}
    monkeypatch.setattr(host, "dpapi", lambda *a, **k: pytest.fail("must retain last good password"))
    with pytest.raises(RuntimeError, match="refused"):
        host.provision(tmp_path, "qrst uvwx yzab cdef")
    with pytest.raises(ValueError):
        host.send_email(address + ",another@gmail.com", "", dict(state="test", incident="test", at=123))
    assert (tmp_path / "gmail.dpapi").read_bytes() == b"protected"


def test_backup_email_mute_preserves_local_evidence_and_every_other_transition(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (tmp_path / "gmail.dpapi").write_bytes(b"fixture")
    (tmp_path / "host.json").write_text('{"mute_backup_emails":true}')
    events, mail = [], []
    monkeypatch.setattr(host, "event_log", events.append)
    monkeypatch.setattr(host, "email_adapter", mail.append)
    backups = {"off_device_backup", "execution_backup"}
    for now, healthy in [(100, False), (130, False), (160, True)]:
        host.cycle(tmp_path, dict(at=now, checks=dict.fromkeys(watch.CHECKS, healthy)), now)
        status = watch.read(state / "status.json")
        assert status["open"] == ([] if healthy else sorted(watch.CHECKS))
        assert status["email_muted"] == sorted(backups)
        assert status["email"] == status["windows"] == "ok"
    # A bad probe must still report the lost heartbeat and its recovery.
    host.cycle(tmp_path, {}, 190)
    host.cycle(tmp_path, dict(at=220, checks=dict.fromkeys(watch.CHECKS, True)), 220)
    assert mail == [e for e in events if e["incident"] not in backups]
    for incident in watch.CHECKS | {"host_heartbeat"}:
        assert [e["state"] for e in events if e["incident"] == incident] == ["alert", "recovered"]


def test_muting_existing_backup_mail_drops_only_its_retries_without_false_recovery(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (tmp_path / "gmail.dpapi").write_bytes(b"fixture")
    config = tmp_path / "host.json"
    config.write_text("{}")
    monkeypatch.setattr(host, "event_log", lambda _: None)
    healthy = dict.fromkeys(watch.CHECKS, True)
    failed = dict(healthy, off_device_backup=False, worker=False)

    def offline(event):
        raise OSError("offline")

    monkeypatch.setattr(host, "email_adapter", offline)
    host.cycle(tmp_path, dict(at=100, checks=failed), 100)
    assert len(watch.read(state / "email.json")["pending"]) == 2
    config.write_text('{"mute_backup_emails":true}')
    mail = []
    monkeypatch.setattr(host, "email_adapter", mail.append)
    host.cycle(tmp_path, dict(at=130, checks=failed), 130)
    assert watch.read(state / "email.json") == {"open": ["worker"], "pending": []}
    host.cycle(tmp_path, dict(at=160, checks=healthy), 160)
    assert mail == [dict(incident="worker", state="alert", at=100),
                    dict(incident="worker", state="recovered", at=160)]
    config.write_text('{"mute_backup_emails":false}')
    host.cycle(tmp_path, dict(at=190, checks=dict(healthy, execution_backup=False)), 190)
    assert mail[-1] == dict(incident="execution_backup", state="alert", at=190)


@pytest.fixture
def receiver(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "gmail.dpapi").write_bytes(b"fixture")
    (tmp_path / "host.json").write_text('{"mute_backup_emails":true}')
    local, mail = [], []
    monkeypatch.setattr(host, "event_log", local.append)
    monkeypatch.setattr(host, "email_adapter", mail.append)
    return local, mail


def test_switch_logs_restart_without_alert_or_orphan_recovery(tmp_path, receiver):
    local, mail = receiver
    notice = tmp_path / "release-switch.json"
    watch.replace(notice, dict(commit="a"*40, started=100))
    healthy = dict.fromkeys(watch.CHECKS, True)
    interrupted = dict(healthy, worker=False, trade_progress=False)
    host.cycle(tmp_path, dict(at=110, checks=interrupted), 110)
    status = watch.read(tmp_path / "state/status.json")
    assert status["release_switch"] == "a"*40
    assert status["open"] == ["trade_progress", "worker"]
    assert status["email_muted"] == ["execution_backup", "off_device_backup"]
    # The switch ends during a probe. Only a fresh post-switch observation counts.
    start = host.release_notice(tmp_path)
    notice.unlink()
    host.cycle(tmp_path, dict(at=140, checks=interrupted), 141, notice_at_start=start)
    host.cycle(tmp_path, dict(at=170, checks=healthy), 170)
    assert [e["state"] for e in local] == ["alert", "alert", "recovered", "recovered"]
    assert mail == []
    assert watch.read(tmp_path / "state/email.json") == {"open": [], "pending": []}
    assert watch.read(tmp_path / "state/status.json")["release_switch"] is None


@pytest.mark.parametrize("end", ["finished", "crashed"])
def test_failed_restart_alerts_once_then_recovers(tmp_path, receiver, end):
    _, mail = receiver
    notice = tmp_path / "release-switch.json"
    watch.replace(notice, dict(commit="b"*40, started=100))
    now = 160 if end == "finished" else 100 + host.MAX_SWITCH_SECONDS
    healthy = dict.fromkeys(watch.CHECKS, True)
    interrupted = dict(healthy, worker=False, trade_progress=False)
    host.cycle(tmp_path, dict(at=now-30, checks=interrupted), now-30)
    assert mail == []
    if end == "finished":
        notice.unlink()
    for at in (now, now+30):
        host.cycle(tmp_path, dict(at=at, checks=interrupted), at)
    host.cycle(tmp_path, dict(at=now+60, checks=healthy), now+60)
    assert mail == [dict(incident=key, state=state, at=at)
                    for state, at in [("alert", now), ("recovered", now+60)]
                    for key in ("trade_progress", "worker")]


def test_switch_keeps_prior_incidents_retries_and_unrelated_alerts(tmp_path, receiver, monkeypatch):
    _, mail = receiver
    healthy = dict.fromkeys(watch.CHECKS, True)

    def offline(event):
        raise OSError("offline")

    monkeypatch.setattr(host, "email_adapter", offline)
    host.cycle(tmp_path, dict(at=80, checks=dict(healthy, worker=False)), 80)
    monkeypatch.setattr(host, "email_adapter", mail.append)
    watch.replace(tmp_path / "release-switch.json", dict(commit="c"*40, started=100))
    host.cycle(tmp_path, dict(at=110, checks=dict.fromkeys(watch.CHECKS, False)), 110)
    host.cycle(tmp_path, {}, 140)
    host.cycle(tmp_path, dict(at=170, checks=healthy), 170)
    assert mail[0] == dict(incident="worker", state="alert", at=80)
    assert {e["incident"] for e in mail} == {
        "worker", "recorder", "transport", "depth_data", "durable_write",
        "capacity", "exposure_resolved", "host_heartbeat",
    }
    for key in {e["incident"] for e in mail}:
        assert [e["state"] for e in mail if e["incident"] == key] == ["alert", "recovered"]


@pytest.mark.parametrize("notice", ["{", "[]", '{"started":100}', '{"commit":"bad","started":100}',
                                    json.dumps(dict(commit="a"*40, started=101)),
                                    json.dumps(dict(commit="a"*40, started="100"))])
def test_invalid_switch_notice_leaves_alerts_on(tmp_path, receiver, notice):
    _, mail = receiver
    (tmp_path / "release-switch.json").write_text(notice)
    host.cycle(tmp_path, dict(at=100, checks=dict(dict.fromkeys(watch.CHECKS, True), worker=False)), 100)
    assert mail == [dict(incident="worker", state="alert", at=100)]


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
