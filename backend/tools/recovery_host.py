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
from tools import recovery_watch as watch
from tools.storage_backup_crypto import dpapi

ROOT = Path(__file__).resolve().parents[2]
BACKUP_INCIDENTS = frozenset({"execution_backup", "off_device_backup"})
RESTART_INCIDENTS = frozenset({"worker", "trade_progress"})
MAX_SWITCH_SECONDS = 300
TITLES = {
    "host_heartbeat": "Monitor cannot verify host health",
    "recorder": "Depth recorder heartbeat",
    "transport": "Market connection activity",
    "depth_data": "Usable depth updates",
    "durable_write": "Durable recorder writes",
    "capacity": "Recording storage reserve",
    "trade_progress": "Trade progress recording",
    "worker": "Worker lease and heartbeat",
    "exposure_resolved": "Order or exit reconciliation",
    "execution_backup": "Local execution backup",
    "off_device_backup": "Off-device backup freshness",
    "test": "Email delivery test",
}


def message(event):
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
    identity = json.dumps(event, sort_keys=True).encode()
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


def muted_emails(root):
    try:
        config = watch.read(root / "host.json")
    except (OSError, ValueError):
        return frozenset()
    if isinstance(config, dict) and config.get("mute_backup_emails") is True:
        return BACKUP_INCIDENTS
    return frozenset()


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
    muted = muted_emails(root)
    # A probe can straddle either edge of the switch. Never extend the deadline
    # on a monitor restart or depend on a crashed publisher to clear its notice.
    notice = release_notice(root) or notice_at_start
    switching = notice is not None and now - MAX_SWITCH_SECONDS < notice["started"] <= now
    status = dict(at=now, checks=sample.get("checks"), email_configured=(root / "gmail.dpapi").is_file(),
                  email_muted=sorted(muted), release_switch=notice["commit"] if switching else None)
    channels = [("windows", event_log, frozenset(), frozenset())]
    if status["email_configured"]:
        channels.append(("email", email_adapter, muted, RESTART_INCIDENTS if switching else frozenset()))
    for name, deliver, excluded, deferred in channels:
        try:
            opened = watch.observe(state / (name + ".json"), sample, now, deliver,
                                   muted=excluded, defer_new=deferred)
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
