"""Windows host receiver. A separate receiver is still needed for whole-host loss."""
from datetime import datetime, timezone
from email.message import EmailMessage
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.trading_day import TRADING_TZ, futures_holiday_schedule
from tools import recovery_watch as watch
from tools.storage_backup_crypto import dpapi

ROOT = Path(__file__).resolve().parents[2]
BACKUP_INCIDENTS = frozenset({"execution_backup", "off_device_backup"})
RESTART_INCIDENTS = frozenset({"worker", "trade_progress"})
RECORDING_INCIDENTS = frozenset({"trade_progress", "recorder", "transport", "depth_data",
                                 "durable_write", "book_totals", "capacity"})
RECORDING_MIN_SECONDS = 120
MAX_SWITCH_SECONDS = 300
TITLES = {
    "host_heartbeat": "Monitor cannot verify host health",
    "recorder": "Depth recorder heartbeat",
    "transport": "Market connection activity",
    "depth_data": "Usable depth updates",
    "durable_write": "Durable recorder writes",
    "book_totals": "Order-book totals recording",
    "capacity": "Recording storage reserve",
    "trade_progress": "Trade progress recording",
    "worker": "Worker lease and heartbeat",
    "exposure_resolved": "Order or exit reconciliation",
    "execution_backup": "Local execution backup",
    "off_device_backup": "Off-device backup freshness",
    "test": "Email delivery test",
}


def summary_message(event):
    def local(stamp):
        return datetime.fromtimestamp(stamp, TRADING_TZ).strftime("%b %d, %I:%M %p")

    def counts(alerts, recoveries):
        return (f"{alerts} {'alert' if alerts == 1 else 'alerts'} · "
                f"{recoveries} {'recovery' if recoveries == 1 else 'recoveries'}")

    opened = set(event["open"])
    totals = event["totals"]
    subject = f"TopSignal Daily Summary | {event['date']} | {len(opened)} open"
    lines = [f"peteamdpc · {local(event['since'])} to {local(event['at'])} ET", "",
             "Still open" if opened else "No open issues to report."]
    for key in sorted(opened):
        lines.append(f"- {TITLES[key]}")
    if totals:
        lines += ["", counts(sum(v["alert"] for v in totals.values()),
                            sum(v["recovered"] for v in totals.values()))]
        for key, item in sorted(totals.items()):
            lines.append(f"- {TITLES[key]}\n  {counts(item['alert'], item['recovered'])}"
                         f" · Last change {local(item['at'])} ET")
    else:
        lines += ["", "No alerts or recoveries during this period."]
    if "exposure_resolved" in opened or "exposure_resolved" in totals:
        lines += ["", "Check positions, working orders and protection directly in ProjectX."]
    return subject, "\n".join(lines)


def message(event):
    if event["state"] == "summary":
        return summary_message(event)
    title = TITLES[event["incident"]]
    state = {"alert": "Alert", "recovered": "Recovered", "test": "Test"}[event["state"]]
    stamp = datetime.fromtimestamp(event["at"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = f"TopSignal {state} | {title}"
    body = f"{subject}\npeteamdpc · {stamp}"
    if event["state"] == "alert" and event["incident"] == "exposure_resolved":
        body += "\nCheck positions, working orders and protection in ProjectX before taking any action."
    elif event["state"] == "recovered":
        body += "\nThe monitored check passed again. Check broker state separately."
    return subject, body


def event_log(event):
    # Keep all event text out of the PowerShell command.
    kind = "Warning" if event["state"] == "alert" else "Information"
    event_id = 5101 if kind == "Warning" else 5102
    subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"),
                    "-NoProfile", "-NonInteractive", "-Command",
                    "$ErrorActionPreference='Stop'; Write-EventLog -LogName Application "
                    f"-Source 'TopSignal Recovery Watch' -EventId {event_id} -EntryType {kind} "
                    "-Message $env:TOPSIGNAL_WATCH_EVENT"],
                   env=dict(os.environ, TOPSIGNAL_WATCH_EVENT=message(event)[1]),
                   check=True, timeout=12, capture_output=True)


def send_email(address, password, event):
    if not re.fullmatch(r"[a-zA-Z0-9._+-]+@gmail\.com", address):
        raise ValueError("Expected one Gmail address")
    mail = EmailMessage()
    mail["From"] = mail["To"] = address
    mail["Subject"], body = message(event)
    # Retries can include more activity but still represent the same daily email.
    identity = (f"summary:{event['date']}".encode() if event["state"] == "summary"
                else json.dumps(event, sort_keys=True).encode())
    mail["Message-ID"] = f"<{sha256(identity).hexdigest()}@topsignal.local>"
    mail.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=10) as smtp:
        smtp.login(address, password)
        if smtp.send_message(mail):
            raise RuntimeError("Recipient refused")


def provision(root, password):
    # Only the interactive administrator can write here. Test before replacing
    # a working credential. The service can read the protected file.
    address = watch.read(root / "host.json")["email"]
    password = "".join(password.split())
    if not re.fullmatch("[a-zA-Z0-9]{16}", password):
        raise ValueError("Expected an app password")
    send_email(address, password, dict(incident="test", state="test", at=time.time()))
    encrypted = dpapi(password.encode("ascii"), machine=True)
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as output:
        output.write(encrypted)
        output.flush()
        os.fsync(output.fileno())
    os.replace(output.name, root / "gmail.dpapi")


def email_adapter(event):
    # Bound DNS, TLS and SMTP together. A failure leaves the transition queued.
    subprocess.run([sys.executable, "-I", "-B", __file__, "send"], check=True,
                   input=json.dumps(event).encode(), timeout=20, capture_output=True)


def email_preferences(root):
    try:
        config = watch.read(root / "host.json")
        if not isinstance(config, dict):
            raise ValueError("Invalid host configuration")
    except (OSError, ValueError):
        # A transient read failure must not reactivate individual or muted mail.
        try:
            previous = watch.read(root / "state/status.json")
            muted = BACKUP_INCIDENTS.intersection(previous["email_muted"])
            return muted, previous["daily_email_summary"] is True
        except (OSError, ValueError, TypeError, KeyError):
            return frozenset(), False
    muted = BACKUP_INCIDENTS if config.get("mute_backup_emails") is True else frozenset()
    return muted, config.get("daily_email_summary") is True


def reportable_events(state, events, now):
    # Only the email summary waits. Keep the raw open list intact so the next
    # probe can distinguish a continuing fault from a new one after recovery.
    waiting = state["recording_since"]
    for event in events:
        key = event["incident"]
        if key in RECORDING_INCIDENTS:
            if event["state"] == "alert":
                waiting[key] = event["at"]
                continue
            started = waiting.pop(key, None)
            if started is not None:
                # The first check at or past two minutes can be the recovery.
                if event["at"] - started < RECORDING_MIN_SECONDS:
                    continue
                yield dict(incident=key, state="alert", at=started)
        yield event

    # An unavailable probe cannot confirm a continuing recorder failure.
    if "host_heartbeat" not in state["open"]:
        for key, started in list(waiting.items()):
            if key not in state["open"]:
                # Individual email mode may have handled this recovery.
                del waiting[key]
            elif now - started >= RECORDING_MIN_SECONDS:
                del waiting[key]
                yield dict(incident=key, state="alert", at=started)


def daily_email(path, sample, now, *, muted, defer_new):
    state, events = watch.transitions(path, sample, now, muted=muted, defer_new=defer_new)
    # Fold undelivered individual emails into the report when changing modes.
    # Already counted urgent retries retain their original timestamp and ID.
    summary = state.setdefault("summary", dict(since=now, totals={}))
    if "recording_since" not in state:
        # Older totals have no durations for completed incidents. Only an
        # ongoing incident's last change identifies a usable start time.
        waiting = state["recording_since"] = {}
        previously_open = set(state["open"]) ^ {e["incident"] for e in events}
        for key in RECORDING_INCIDENTS:
            prior = summary["totals"].pop(key, None)
            if prior and key in previously_open:
                waiting[key] = prior["at"]
    pending = state["pending"]
    if pending:
        events = [e for e in pending if e != summary.get("urgent")] + events
        state["pending"] = [e for e in pending if e == summary.get("urgent")]
    totals = summary["totals"]
    for key in muted:
        totals.pop(key, None)
    for event in reportable_events(state, events, now):
        key = event["incident"]
        summary["since"] = min(summary["since"], event["at"])
        item = totals.setdefault(key, dict(alert=0, recovered=0))
        item[event["state"]] += 1
        item["at"] = event["at"]
        if key == "exposure_resolved" and event["state"] == "alert" and not state["pending"]:
            state["pending"].append(event)
            summary["urgent"] = event

    # Persist counts and open checks together before SMTP. A mail outage can
    # retain at most one urgent warning and one counter pair per check.
    watch.replace(path, state)
    if state["pending"]:
        email_adapter(state["pending"][0])
        state["pending"].clear()
        summary.pop("urgent", None)
        watch.replace(path, state)

    local = datetime.fromtimestamp(now, TRADING_TZ)
    day = local.date().isoformat()
    if local.weekday() < 5 and local.hour >= 17 and day > summary.get("last_sent", ""):
        holiday = futures_holiday_schedule(local.date(), symbol="MNQ")
        if not (holiday and holiday.full_close):
            opened = [key for key in state["open"] if key not in state["recording_since"]]
            email_adapter(dict(state="summary", date=day, at=now, since=summary["since"],
                               open=opened, totals=totals))
            state["summary"] = dict(since=now, last_sent=day, totals={})
            watch.replace(path, state)
    return state["open"], state["summary"].get("last_sent")


def release_notice(root):
    # Only the release administrator can write here, outside writable state/.
    try:
        notice = watch.read(root / "release-switch.json")
    except (OSError, ValueError):
        return None
    if (isinstance(notice, dict) and type(notice.get("started")) is int
            and isinstance(notice.get("commit"), str) and re.fullmatch("[0-9a-f]{40}", notice["commit"])):
        return notice
    return None


def cycle(root, sample, now, *, notice_at_start=None):
    state = root / "state"
    muted, daily = email_preferences(root)
    # A probe can straddle either edge of the switch. Never extend the deadline
    # on a monitor restart or depend on a crashed publisher to clear its notice.
    notice = release_notice(root) or notice_at_start
    switching = notice is not None and now - MAX_SWITCH_SECONDS < notice["started"] <= now
    status = dict(at=now, checks=sample.get("checks"), email_configured=(root / "gmail.dpapi").is_file(),
                  email_muted=sorted(muted), daily_email_summary=daily,
                  release_switch=notice["commit"] if switching else None)
    if daily:
        status["recording_min_seconds"] = RECORDING_MIN_SECONDS
    channels = [("windows", event_log, frozenset(), frozenset())]
    if status["email_configured"]:
        channels.append(("email", email_adapter, muted, RESTART_INCIDENTS if switching else frozenset()))
    for name, deliver, excluded, deferred in channels:
        try:
            path = state / (name + ".json")
            if name == "email" and daily:
                opened, status["last_summary"] = daily_email(path, sample, now,
                                                            muted=excluded, defer_new=deferred)
            else:
                opened = watch.observe(path, sample, now, deliver, muted=excluded, defer_new=deferred)
            status.setdefault("open", opened)  # Prefer the complete Windows incident list.
            status[name] = "ok"
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            status[name] = "retry"
    watch.replace(state / "status.json", status)


def run():
    while True:
        start = time.monotonic()
        notice = release_notice(ROOT)
        try:
            raw = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "backend/tools/recovery_watch.py"),
                                  "probe", str(ROOT / "host.json")],
                                 check=True, timeout=20, capture_output=True)
            sample = json.loads(raw.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            sample = {}
        cycle(ROOT, sample if isinstance(sample, dict) else {}, time.time(), notice_at_start=notice)
        time.sleep(max(1, 30 - (time.monotonic() - start)))


if __name__ == "__main__":
    if sys.argv[1:] == ["run"]:
        run()
    elif sys.argv[1:] == ["provision"]:
        try:
            provision(ROOT, sys.stdin.readline(64))
        except Exception:
            sys.exit("Email test or protected setup failed. Check the app password and host permissions.")
    elif sys.argv[1:] == ["send"]:
        address = watch.read(ROOT / "host.json")["email"]
        secret = dpapi((ROOT / "gmail.dpapi").read_bytes(), decrypt=True)
        send_email(address, secret.decode("ascii"), json.load(sys.stdin))
    else:
        sys.exit("Expected run, provision or send")
