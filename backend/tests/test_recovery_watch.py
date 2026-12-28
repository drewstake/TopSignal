import hashlib
import json
import sys
import time
from datetime import datetime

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


@pytest.fixture
def daily(tmp_path, receiver):
    watch.replace(tmp_path / "host.json", dict(daily_email_summary=True, mute_backup_emails=True))

    def check(when, *failed):
        now = datetime.fromisoformat(when).timestamp()
        checks = {key: key not in failed for key in watch.CHECKS}
        host.cycle(tmp_path, {} if "offline" in failed else dict(at=now, checks=checks), now)
        return watch.read(tmp_path / "state/status.json")

    return check


def test_weekend_alerts_become_one_monday_email_at_five_eastern(tmp_path, receiver, daily):
    local, mail = receiver
    for minute in range(13):
        daily(f"2026-12-26T12:{minute:02}:00-05:00", "trade_progress")
        daily(f"2026-12-26T12:{minute:02}:30-05:00")
    daily("2026-12-26T17:00-05:00", "worker", "execution_backup")
    daily("2026-12-27T18:00-05:00", "worker")
    daily("2026-12-28T21:59:59Z", "worker")
    assert mail == [] and len(local) == 29
    status = daily("2026-12-28T22:00:10Z", "worker")
    assert status["daily_email_summary"] and status["last_summary"] == "2026-12-28"
    daily("2026-12-28T22:00:40Z")
    daily("2026-12-28T23:59:59-05:00")
    assert len(mail) == 1
    assert mail[0]["open"] == ["worker"]
    assert set(mail[0]["totals"]) == {"worker"}
    subject, body = host.message(mail[0])
    assert subject == "TopSignal Daily Summary | 2026-12-28 | 1 open"
    assert "1 alert · 0 recoveries" in body
    assert "Trade progress recording" not in body
    assert "Still open\n- Worker lease and heartbeat" in body
    assert "backup" not in body.lower()
    daily("2026-12-29T17:00-05:00")
    assert len(mail) == 2 and mail[1]["open"] == []
    assert "0 alerts · 1 recovery" in host.message(mail[1])[1]
    assert watch.read(tmp_path / "state/email.json")["summary"]["totals"] == {}


@pytest.mark.parametrize("key", ["trade_progress", "recorder", "transport", "depth_data",
                                 "durable_write", "book_totals", "capacity"])
def test_only_individual_recording_faults_lasting_two_minutes_count(receiver, daily, key):
    local, mail = receiver
    daily("2026-12-28T14:00:00-05:00", key)
    daily("2026-12-28T14:01:59.999-05:00")
    daily("2026-12-28T14:02:00-05:00", key)
    daily("2026-12-28T14:03:59-05:00")
    daily("2026-12-28T15:00:00-05:00", key)
    daily("2026-12-28T15:02:00-05:00")
    daily("2026-12-28T16:59:30-05:00", key)
    status = daily("2026-12-28T17:00:00-05:00", key)
    assert len(local) == 7 and status["open"] == [key]
    assert status["recording_min_seconds"] == 120
    assert len(mail) == 1 and mail[0]["open"] == []
    assert mail[0]["totals"] == {key: dict(alert=1, recovered=1, at=local[5]["at"])}
    daily("2026-12-28T17:00:30-05:00")
    daily("2026-12-29T17:00:00-05:00")
    assert mail[1]["totals"] == {} and mail[1]["open"] == []


def test_open_recording_timers_survive_summary_and_restart_without_delaying_orders(tmp_path, receiver, daily):
    local, mail = receiver
    daily("2026-12-28T16:58:00-05:00", "trade_progress")
    daily("2026-12-28T16:59:30-05:00", "trade_progress", "recorder", "exposure_resolved")
    assert len(mail) == 1 and mail[0]["incident"] == "exposure_resolved" and mail[0]["state"] == "alert"
    daily("2026-12-28T17:00:00-05:00", "trade_progress", "recorder")
    assert mail[1]["open"] == ["trade_progress"]
    assert set(mail[1]["totals"]) == {"trade_progress", "exposure_resolved"}
    assert mail[1]["totals"]["trade_progress"] == dict(alert=1, recovered=0, at=local[0]["at"])
    assert watch.read(tmp_path / "state/email.json")["recording_since"] == {"recorder": local[2]["at"]}
    daily("2026-12-28T17:01:30-05:00", "trade_progress", "recorder")
    daily("2026-12-28T17:02:00-05:00", "recorder")
    daily("2026-12-29T17:00:00-05:00", "recorder")
    assert len(mail) == 3 and mail[2]["open"] == ["recorder"]
    assert mail[2]["totals"]["recorder"] == dict(alert=1, recovered=0, at=local[2]["at"])
    assert mail[2]["totals"]["trade_progress"] == dict(alert=0, recovered=1, at=local[-1]["at"])
    assert watch.read(tmp_path / "state/email.json")["recording_since"] == {}


def test_upgrade_excludes_untimed_recording_counts_and_preserves_other_mail(tmp_path, receiver, daily):
    _, mail = receiver
    now = datetime.fromisoformat("2026-12-28T16:59:00-05:00").timestamp()
    brief = dict(alert=1, recovered=1, at=now-300)
    totals = dict(trade_progress=brief, worker=brief, recorder=dict(alert=1, recovered=0, at=now-70))
    watch.replace(tmp_path / "state/email.json",
                  dict(open=["recorder"], pending=[], summary=dict(since=now-600, totals=totals)))
    daily("2026-12-28T16:59:00-05:00", "recorder")
    daily("2026-12-28T17:00:00-05:00", "recorder")
    assert mail[0]["open"] == ["recorder"]
    assert mail[0]["totals"] == {"worker": brief, "recorder": totals["recorder"]}


def test_missing_probe_cannot_promote_a_new_recording_issue(receiver, daily):
    _, mail = receiver
    daily("2026-12-28T16:58:00-05:00", "depth_data")
    daily("2026-12-28T17:00:00-05:00", "offline")
    assert mail[0]["open"] == ["host_heartbeat"]
    assert set(mail[0]["totals"]) == {"host_heartbeat"}
    daily("2026-12-28T17:00:30-05:00", "depth_data")
    daily("2026-12-28T17:01:00-05:00")
    daily("2026-12-29T17:00:00-05:00")
    assert mail[1]["totals"]["depth_data"]["alert"] == mail[1]["totals"]["depth_data"]["recovered"] == 1


def test_critical_order_warning_is_immediate_even_on_weekends_recovery_is_summarized(
        receiver, daily, monkeypatch):
    local, mail = receiver
    attempts = []

    def offline(event):
        attempts.append(event)
        raise OSError("mail offline")

    monkeypatch.setattr(host, "email_adapter", offline)
    status = daily("2026-12-26T10:00-05:00", *watch.CHECKS)
    assert status["email"] == "retry" and len(local) == len(watch.CHECKS)
    monkeypatch.setattr(host, "email_adapter", mail.append)
    daily("2026-12-26T10:01-05:00", "offline")
    daily("2026-12-26T10:02-05:00", "exposure_resolved")
    daily("2026-12-27T17:00-05:00")
    assert mail == attempts and len(mail) == 1
    assert mail[0]["incident"] == "exposure_resolved" and mail[0]["state"] == "alert"
    assert "ProjectX" in host.message(mail[0])[1]
    daily("2026-12-28T17:00-05:00")
    assert len(mail) == 2 and mail[1]["state"] == "summary"
    assert mail[1]["totals"]["exposure_resolved"]["alert"] == 1
    assert mail[1]["totals"]["exposure_resolved"]["recovered"] == 1
    assert mail[1]["totals"]["host_heartbeat"]["alert"] == 1
    assert "ProjectX" in host.message(mail[1])[1]


def test_digest_uses_eastern_dst_and_skips_full_closures_but_reports_quiet_days(receiver, daily):
    _, mail = receiver
    daily("2026-07-02T20:59:59Z")
    assert mail == []
    daily("2026-07-02T21:00:00Z")
    daily("2026-07-03T21:00:00Z")  # Shortened session
    daily("2026-07-04T21:00:00Z")
    daily("2026-07-05T21:00:00Z")
    daily("2026-12-25T22:00:00Z")  # Full closure
    assert len(mail) == 2
    assert "No alerts or recoveries" in host.message(mail[0])[1]
    daily("2026-12-28T22:00:00Z")
    assert [e["date"] for e in mail] == ["2026-07-02", "2026-07-03", "2026-12-28"]


def test_summary_retry_carries_over_weekend_and_keeps_new_activity(receiver, daily, monkeypatch):
    _, mail = receiver

    def offline(event):
        assert event["state"] == "summary"
        raise OSError("offline")

    monkeypatch.setattr(host, "email_adapter", offline)
    assert daily("2026-12-18T17:00-05:00", "worker")["email"] == "retry"
    monkeypatch.setattr(host, "email_adapter", mail.append)
    daily("2026-12-19T17:01-05:00")
    daily("2026-12-20T17:00-05:00", "transport")
    daily("2026-12-21T16:59-05:00", "transport")
    assert not mail
    daily("2026-12-21T17:04-05:00", "transport")
    assert len(mail) == 1 and mail[0]["date"] == "2026-12-21"
    assert mail[0]["totals"]["worker"]["recovered"] == 1
    assert mail[0]["open"] == ["transport"]
    daily("2026-12-22T17:00-05:00", "transport")
    assert mail[1]["open"] == ["transport"] and mail[1]["totals"] == {}


def test_summary_retries_with_one_message_id_and_only_clears_on_success(tmp_path, daily, monkeypatch):
    from unittest.mock import MagicMock
    smtp = MagicMock()
    server = smtp.return_value.__enter__.return_value
    server.send_message.side_effect = [OSError("offline"), {}]
    monkeypatch.setattr(host.smtplib, "SMTP_SSL", smtp)
    monkeypatch.setattr(host, "email_adapter", lambda event: host.send_email("fixture@gmail.com", "", event))
    assert daily("2026-12-28T17:00-05:00", "worker")["email"] == "retry"
    assert daily("2026-12-28T17:00:30-05:00")["email"] == "ok"
    daily("2026-12-28T18:00-05:00")
    first, retry = [call.args[0] for call in server.send_message.call_args_list]
    assert first["Message-ID"] == retry["Message-ID"]
    assert "1 alert · 1 recovery" in retry.get_content()
    assert watch.read(tmp_path / "state/email.json")["summary"]["totals"] == {}


def test_summary_remembers_mutes_during_a_config_read_error(tmp_path, daily, receiver):
    local, mail = receiver
    daily("2026-12-26T10:00-05:00")
    (tmp_path / "host.json").write_text("{")
    daily("2026-12-26T10:01-05:00", "trade_progress", "execution_backup")
    assert len(local) == 2 and not mail
    assert watch.read(tmp_path / "state/email.json")["open"] == ["trade_progress"]


def test_summary_migrates_retries_and_preserves_deployment_and_mute_rules(tmp_path, receiver, daily):
    _, mail = receiver
    now = datetime.fromisoformat("2026-12-28T16:59-05:00").timestamp()
    opened = ["transport", "exposure_resolved", "off_device_backup"]
    pending = [dict(incident=key, state="alert", at=now-60) for key in opened]
    watch.replace(tmp_path / "state/email.json", dict(open=opened, pending=pending))
    watch.replace(tmp_path / "release-switch.json", dict(commit="a"*40, started=int(now)))
    daily("2026-12-28T16:59-05:00", "worker", "trade_progress", *opened)
    assert mail == [pending[1]]
    daily("2026-12-28T17:00-05:00")
    assert len(mail) == 2
    assert set(mail[1]["totals"]) == {"transport", "exposure_resolved"}
    assert mail[1]["totals"]["transport"]["recovered"] == 1
    assert mail[1]["since"] == now-60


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
        "worker", "recorder", "transport", "depth_data", "durable_write", "book_totals",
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
                                                      durable_write=False, book_totals=False, capacity=False)
    status["storage"]["bytes"] = 100
    assert all(watch.recorder(status, 200, False).values())
    status["recording"] = dict(last_depth_at=199, last_durable_at=198, run_id="raw",
                               contract_totals=dict(enabled=True, last_durable_at=198,
                                                    latest=dict(received_at=199, source_capture_id="raw")))
    assert all(watch.recorder(status, 200, True).values())


@pytest.mark.parametrize("override", [
    dict(enabled=False), dict(error="totals_backlog"), dict(recovering=True), dict(latest=None),
    dict(last_durable_at=165), dict(latest=dict(received_at=165, source_capture_id="raw")),
    dict(latest=dict(received_at=199, source_capture_id="old")),
])
def test_totals_failure_is_visible_even_when_raw_writes_are_current(override):
    totals = dict(enabled=True, last_durable_at=198, latest=dict(received_at=199, source_capture_id="raw"))
    totals.update(override)
    status = dict(recording=dict(last_depth_at=199, last_durable_at=198, run_id="raw", contract_totals=totals))
    checks = watch.recorder(status, 200, True)
    assert checks["depth_data"] and checks["durable_write"] and not checks["book_totals"]
    assert watch.recorder(status, 200, False)["book_totals"] == ("error" not in override)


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
