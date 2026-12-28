"""Read-only host probe and independent, one-shot incident receiver.

Run 'probe' on the recording host. The host receiver covers local failures.
Run 'watch' on a separate machine for whole-host loss.
The receiver invokes a pinned SSH command and a private notification adapter.
Only incident names and transition times reach the adapter.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

GIB = 1024**3
BACKUP_AGE = 36 * 3600


def read(path):
    with Path(path).open("rb") as stream:
        return json.loads(stream.read(65537))


def recent(value, now, seconds):
    try:
        stamp = datetime.fromisoformat(value).timestamp() if isinstance(value, str) else float(value)
        return 0 <= now - stamp <= seconds
    except (TypeError, ValueError, OverflowError):
        return False


def recorder(status, now, session):
    storage = status.get("storage") or {}
    raw = status.get("recording") or {}
    totals = raw.get("contract_totals") or {}
    latest = totals.get("latest") or {}
    free = storage.get("free_bytes", 0) - storage.get("reserve_bytes", 0)
    left = storage.get("budget_bytes", 0) - storage.get("bytes", 0)
    return {
        "recorder": status.get("state") == "recording" and recent(status.get("at"), now, 30),
        "transport": recent(status.get("last_frame_at"), now, 45),
        "depth_data": not session or recent(raw.get("last_depth_at"), now, 120),
        "durable_write": not session or recent(raw.get("last_durable_at"), now, 180),
        "book_totals": not totals.get("error") and (not session or (
            totals.get("enabled") is True and not totals.get("recovering")
            and bool(raw.get("run_id")) and latest.get("source_capture_id") == raw["run_id"]
            and recent(latest.get("received_at"), now, 30)
            and recent(totals.get("last_durable_at"), now, 30))),
        "capacity": min(free, left) > GIB and not storage.get("blocked_reason")
                    and storage.get("scan_stalled") is False and not storage.get("scan_error"),
    }


def progress(path, now):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("""SELECT heartbeat,error,value FROM trade_progress_scopes
            LEFT JOIN trade_progress_meta ON key='diagnostics:'||json_array(owner,account)
            WHERE enabled=1""").fetchall()
    for at, error, raw in rows:
        data = json.loads(raw or "{}")
        if (error or not recent(at, now, 15) or data.get("coverage_ready") is not True
                or not recent(data.get("last_successful_write"), now, 30)
                or not recent(data.get("last_snapshot_success"), now, 60)
                or data.get("positions_without_fresh_mark") != 0):
            return False
    return bool(rows)


def execution(env):
    import psycopg
    from dotenv import dotenv_values
    from tools.backup_execution_database import connection_parameters
    params = connection_parameters(dotenv_values(env, interpolate=False)["DATABASE_URL"])
    if params["host"] not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Local PostgreSQL only")
    with psycopg.connect(**params, options="-c default_transaction_read_only=on -c statement_timeout=2000") as db:
        return db.execute("""
            SELECT EXISTS (SELECT 1 FROM bot_runtime_leases
                WHERE lease_name='recurring-bot-evaluator-v1' AND expires_at > now()
                AND heartbeat_at BETWEEN now()-interval '45 seconds' AND now()),
              NOT EXISTS (
                  SELECT 1 FROM bot_order_attempts
                  WHERE status IN ('pending','submission_unknown')
                     OR (execution_mode='live' AND (
                         raw_request #>> '{timeExit,status}' = 'review'
                         OR (raw_request #>> '{timeExit,status}' = 'pending' AND (
                             raw_request #>> '{timeExit,last_error}' IS NOT NULL
                             OR raw_request #>> '{timeExit,reconciliation_error}' IS NOT NULL
                             OR raw_request #>> '{timeExit,retry_at}' IS NOT NULL
                         ))
                     ))
              )
              AND NOT EXISTS (SELECT 1 FROM account_emergency_actions a
                  WHERE NOT a.confirmed_flat AND NOT EXISTS (
                      SELECT 1 FROM account_emergency_actions b WHERE b.user_id=a.user_id
                      AND b.provider=a.provider AND b.account_id=a.account_id AND b.id>a.id
                      AND b.confirmed_flat))
        """).fetchone()


CHECKS = {"recorder", "transport", "depth_data", "durable_write", "book_totals", "capacity",
          "trade_progress", "worker", "exposure_resolved", "execution_backup", "off_device_backup"}


def probe(config):
    from app.services.trading_day import futures_session_is_open
    now = time.time()
    root = Path(config["cache"])
    checks = dict.fromkeys(CHECKS, False)
    # Each dependency fails independently. Never send exception strings, URLs
    # or identifiers to the receiver.
    try:
        session = futures_session_is_open(datetime.fromtimestamp(now, timezone.utc), symbol="MNQ")
        checks.update(recorder(read(config["recorder_status"]), now, session))
    except Exception:
        pass
    try:
        checks["trade_progress"] = progress(root / "trade-progress-v1/progress.sqlite3", now)
    except Exception:
        pass
    try:
        checks["worker"], checks["exposure_resolved"] = execution(config["database_env_file"])
    except Exception:
        pass
    for key, path, field, expected, stamp in (
        ("execution_backup", config["execution_status"], "state", "verified_and_published", "observed_at"),
        ("off_device_backup", root / "market-archive/backup-status.json", "status", "verified", "last_verified_at"),
    ):
        try:
            data = read(path)
            checks[key] = data.get(field) == expected and recent(data.get(stamp), now, BACKUP_AGE)
        except Exception:
            pass
    return {"at": now, "checks": checks}


def replace(path, state):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(state, sort_keys=True).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def transitions(path, sample, now, *, muted=frozenset(), defer_new=frozenset()):
    """Apply one probe. The caller persists open checks and its delivery queue together."""
    state = json.loads(path.read_bytes()) if path.exists() else {"open": [], "pending": []}
    previous = set(state["open"])
    checks = sample.get("checks")
    if (not recent(sample.get("at"), now, 60) or not isinstance(checks, dict)
            or set(checks) != CHECKS or any(type(v) is not bool for v in checks.values())):
        # No evidence of recovery for other incidents during an outage.
        current = previous | {"host_heartbeat"}
    else:
        current = {key for key, healthy in checks.items() if not healthy}
        # A planned interruption never opens an incident on this channel.
        # Preserve existing incidents, real recoveries and queued deliveries.
        current.difference_update(defer_new - previous)
    if muted:
        # Apply the channel preference after validating the complete probe.
        # Forget both sides so muting an open incident cannot send a recovery.
        previous.difference_update(muted)
        current.difference_update(muted)
        state["pending"] = [e for e in state["pending"] if e["incident"] not in muted]
    state["open"] = sorted(current)
    events = [{"incident": key, "at": now, "state": "alert" if key in current else "recovered"}
              for key in sorted(previous ^ current)]
    return state, events


def observe(path, sample, now, deliver, *, muted=frozenset(), defer_new=frozenset()):
    state, events = transitions(path, sample, now, muted=muted, defer_new=defer_new)
    for event in events:
        key = event["incident"]
        # During adapter downtime keep the first alert and latest transition
        # per incident. A flapping feed must not fill the receiver disk.
        state["pending"] = [item for item in state["pending"]
                            if item["incident"] != key or item["state"] == "alert"]
        if not any(item["incident"] == key and item["state"] == event["state"] for item in state["pending"]):
            state["pending"].append(event)
    replace(path, state)
    while state["pending"]:
        deliver(state["pending"][0])
        state["pending"].pop(0)
        replace(path, state)
    return state["open"]


def watch(config):
    def run(command, payload=None):
        if not isinstance(command, list) or not command:
            raise ValueError("Expected an argument vector")
        return subprocess.run(command, input=payload or b"", capture_output=True,
                              check=True, timeout=20).stdout

    try:
        sample = json.loads(run(config["probe"]))
        if not isinstance(sample, dict):
            sample = {}
    except (ValueError, OSError, subprocess.SubprocessError):
        sample = {}
    return observe(Path(config["state"]), sample, time.time(),
                   lambda event: run(config["notify"], json.dumps(event).encode()))


def inventory(archive):
    """Read only a pinned restore receipt and its manifest, never walk the cache."""
    pointer = read(archive / "latest-verified.json")
    identity = pointer["identity"]
    if len(identity) != 32 or not all(c in "0123456789abcdef" for c in identity):
        raise ValueError("Invalid generation")
    receipt = read(archive / "backup-receipts" / (identity + ".json"))
    restore = receipt["restore"]
    root = Path(restore["restored_to"]).resolve()
    if (root.parent != (archive / "restore-checks").resolve() or not root.name.startswith(identity + "-")
            or receipt["status"] != "verified" or restore["verified"] is not True):
        raise ValueError("No verified isolated restore")
    raw = (root / "backup-manifest.json").read_bytes()
    if not (hashlib.sha256(raw).hexdigest() == pointer["sha256"] == receipt["manifest_sha256"]):
        raise ValueError("Manifest pin mismatch")
    manifest = json.loads(raw)
    files = manifest["files"]
    if len(files) != receipt["verified_files"] or sum(v["bytes"] for v in files.values()) != receipt["verified_bytes"]:
        raise ValueError("Receipt scope mismatch")
    result = {}
    for scope, prefixes in {
        "postgres": ("execution-backups-v1",), "credentials": ("execution-backups-v1",),
        "authentication": ("execution-backups-v1",), "runtime": ("execution-backups-v1",),
        "configuration": ("configuration-recovery-v1",), "journal": ("retired-journal-v1",),
        "depth": ("depth-recordings-v1",), "progress": ("trade-progress-v1",),
        "options": ("qqq-chain-v1", "webull-qqq-tape-v1", "webull-qqq-options-v1", "qqq-levels-v1"),
        "worker": ("topbot-worker-evidence-v1",), "sources": ("sources",),
    }.items():
        member = {"postgres": "execution.dump.fernet", "credentials": "credential-key.fernet",
                  "authentication": "local-auth.sqlite3.fernet", "runtime": "runtime-env.fernet"}.get(scope)
        roots = tuple(p + "/" for p in prefixes)
        selected = [k for k in files if k.startswith(roots)
                    and (not member or k.endswith("/" + member))]
        missing = [p for p in prefixes if not any(k.startswith(p + "/") for k in selected)]
        generation = max((k.split("/")[1] for k in selected), default=None) if (
            member or scope in {"configuration", "journal"}) else manifest["created_at"]
        result[scope] = dict(files=len(selected), bytes=sum(files[k]["bytes"] for k in selected), missing=missing,
                             generation=generation if selected else None,
                             verified=receipt["last_verified_at"] if selected else None,
                             isolated_file_restore=receipt["last_restore_at"] if selected else None)
    return result


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("probe", "watch", "inventory"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    if args.mode == "inventory":
        print(json.dumps(inventory(args.path), indent=2))
    elif args.mode == "probe":
        print(json.dumps(probe(read(args.path))))
    else:
        print(json.dumps(watch(read(args.path))))
