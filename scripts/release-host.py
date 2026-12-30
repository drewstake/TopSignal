"""Host-side release preparation, integrity verification and read-only broker gates."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.request import Request, build_opener, ProxyHandler
from zoneinfo import ZoneInfo

from release_lib import companion_digest, extract_bundle, is_link, safe_name, sha256, verify_files, verify_bundle

urlopen = build_opener(ProxyHandler({})).open


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, default=str) + "\n", encoding="utf-8")


def retire_cloud_configuration(candidate: Path) -> None:
    """Explicit local-only candidate profile; preserve every other setting/value.

    This edits only a newly extracted candidate, before its integrity receipt.
    Existing releases and encrypted recovery configuration are never changed.
    """
    from dotenv import dotenv_values
    from dotenv.parser import parse_stream
    from sqlalchemy.engine import make_url
    values = dotenv_values(candidate / 'backend/.env', interpolate=False)
    url = make_url(values.get('DATABASE_URL', ''))
    if (url.host not in {'127.0.0.1','localhost','::1'} or url.get_backend_name() != 'postgresql'
            or values.get('TOPSIGNAL_EXECUTION_STORAGE') != 'local_postgres'
            or values.get('AUTH_REQUIRED') != 'true' or not values.get('TOPSIGNAL_LOCAL_AUTH_DB')
            or values.get('TOPSIGNAL_LOCAL_AUTH_MODE') != 'trusted_device'):
        raise ValueError('Cloud retirement requires the verified local authority and trusted-device profile')
    prefixes = ('SUPABASE_', 'VITE_SUPABASE_', 'JOURNAL_', 'GEMINI_')
    for folder in ('backend','frontend'):
        for path in (candidate/folder).glob('.env*'):
            if path.name == '.env.example' or not path.is_file():
                continue
            before = dotenv_values(path, interpolate=False)
            bindings = list(parse_stream(io.StringIO(path.read_text(encoding='utf-8-sig'))))
            if any(binding.error for binding in bindings):
                raise ValueError('Malformed private environment; refuse configuration transition')
            text = ''.join(binding.original.string for binding in bindings
                           if not binding.key or not binding.key.startswith(prefixes))
            after = dotenv_values(stream=io.StringIO(text), interpolate=False)
            if after != {key:value for key,value in before.items() if not key.startswith(prefixes)}:
                raise ValueError('Configuration transition changed an unrelated value')
            path.write_text(text, encoding='utf-8')


def _walk_failed(error):
    raise error


def inventory(root: Path, *, workers: int = 8) -> dict[str, str]:
    if not root.is_dir():
        raise ValueError(f"Release directory is missing: {root}")
    files_to_check = []
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=_walk_failed):
        # The dedicated prefix mirrors absolute paths, including nested .venv.
        # Every byte in it belongs to the release, never to a disposable cache.
        sealed = Path(directory).is_relative_to(root / "bc")
        if not sealed:
            dirs[:] = [d for d in dirs if d not in {".venv", "__pycache__"}]
        for name in dirs:
            path = Path(directory) / name
            if is_link(path):
                raise ValueError(f"Linked release content: {path}")
        for name in files:
            files_to_check.append((Path(directory) / name, sealed))

    def inspect(item):
        path, sealed = item
        if is_link(path):
            raise ValueError(f"Linked release content: {path}")
        if not sealed and path.suffix == ".pyc":
            return None
        return path.relative_to(root).as_posix(), sha256(path)

    # Every invocation still reads and hashes every file. Parallelize bounded
    # filesystem I/O, never reuse mtime/size or prior acceptance as a checksum.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(row for row in pool.map(inspect, files_to_check) if row is not None)


def copy_environment(source: Path, destination: Path) -> None:
    """Copy independent files concurrently; never share/link a running environment."""
    if not source.is_dir():
        raise ValueError("Previous Python environment is missing")
    directories, files = [], []
    for directory, dirs, names in os.walk(source, followlinks=False):
        # Inspect even ignored entries for nested reparse points, as before.
        for name in dirs + names:
            if is_link(Path(directory) / name):
                raise ValueError("Nested links in Python environment are not supported")
        relative = Path(directory).relative_to(source)
        if "__pycache__" in relative.parts:
            continue
        directories.append(relative)
        files.extend((Path(directory) / name, destination / relative / name)
                     for name in names if not name.endswith(".pyc"))
    destination.mkdir()
    for relative in directories:
        (destination / relative).mkdir(exist_ok=True)
    # Bounded I/O concurrency, no cached acceptance: prepare still checks every
    # copied file against a fresh source inventory before issuing its receipt.
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda pair: shutil.copy2(*pair), files))


def precompile_startup(candidate: Path, python: str, files: dict, dependencies: dict) -> dict:
    # Windows can supply 8.3 aliases in TEMP. Match the helper's canonical
    # source paths before CPython mirrors them below the private cache.
    candidate = candidate.resolve(strict=True)
    cache = candidate / "bc"
    cache.mkdir()  # Never merge a supplied or previous cache into the sealed tree.
    sources = {name.removeprefix("backend/"): digest for name, digest in files.items()
               if name.startswith("backend/") and name.endswith(".py")}
    sources.update({".venv/" + name: digest for name, digest in dependencies.items() if name.endswith(".py")})
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "COMSPEC", "PROGRAMFILES",
        "APPDATA", "LOCALAPPDATA", "USERPROFILE"}}
    env.update(DATABASE_URL="sqlite+pysqlite:///:memory:", PYTHON_DOTENV_DISABLED="1",
               TOPSIGNAL_ENV="test", OPENBLAS_NUM_THREADS="1")
    result = subprocess.run([python, "-I", "-B", "-X", f"pycache_prefix={cache}",
                             str(candidate / "scripts/precompile-release.py")], cwd=candidate,
                            input=json.dumps(sources), text=True, stdout=subprocess.PIPE,
                            env=env, timeout=120, check=True)
    generated = json.loads(result.stdout)
    if not generated or any(not path.startswith("bc/") or not path.endswith(".pyc") for path in generated):
        raise ValueError("Invalid startup bytecode inventory")
    return generated


def prepare(stage: Path, config: dict, candidate: Path, previous: Path) -> None:
    timings = {}
    started = time.monotonic()

    def mark(name):
        nonlocal started
        end = time.monotonic()
        timings[name] = round(end - started, 3)
        started = end

    manifest = verify_bundle(stage, config["manifest_sha256"])
    if manifest["git_commit"] != config["git_commit"]:
        raise ValueError("Unexpected commit in bundle")
    if candidate.exists():
        # Resuming only a completely prepared, identical candidate is allowed.
        verify(stage, candidate, previous)
        return
    baseline = inventory(previous)
    if shutil.disk_usage(candidate.parent).free < 2 * 1024**3:
        raise ValueError("Release staging requires at least 2 GiB free; no data is deleted")
    def protect_new_directory(path):
        # Before any private configuration is copied, keep the staging candidate
        # accessible only to SYSTEM and Administrators. Service RX is added later.
        subprocess.run(["icacls.exe", str(path), "/inheritance:r", "/grant:r",
                        "*S-1-5-18:(OI)(CI)(F)", "*S-1-5-32-544:(OI)(CI)(F)"], check=True)

    extract_bundle(stage, candidate, config["manifest_sha256"], initialize=protect_new_directory)
    check_companions(config, candidate)
    mark("verify_baseline_and_extract")
    environment = previous / "backend/.env"
    if not environment.is_file():
        raise ValueError("Previous private environment missing")
    for folder in ("backend", "frontend"):
        for private in (previous / folder).glob(".env*"):
            if private.name != ".env.example" and private.is_file():
                shutil.copyfile(private, candidate / folder / private.name)
    if config.get('retire_cloud_configuration') is True:
        retire_cloud_configuration(candidate)
    elif config.get('retire_cloud_configuration') not in (None, False):
        raise ValueError('Cloud retirement profile must be an explicit boolean')
    if (previous / "certs").exists():
        for name, checksum in inventory(previous / "certs").items():
            destination = candidate / "certs" / name
            if destination.exists():
                if sha256(destination) != checksum:
                    raise ValueError("Certificate drift requires a separate reviewed configuration change")
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(previous / "certs" / name, destination)
    # Reuse dependencies only when requirements match, allowing LF/CRLF conversion.
    # Copy into a release-owned directory: never harden through a shared junction.
    unchanged = ((previous / "backend/requirements.txt").read_bytes().replace(b"\r\n", b"\n")
                 == (candidate / "backend/requirements.txt").read_bytes().replace(b"\r\n", b"\n"))
    target_venv = candidate / "backend/.venv"
    mark("private_configuration")
    if unchanged:
        source_venv = (previous / "backend/.venv").resolve()
        copy_environment(source_venv, target_venv)
    else:
        subprocess.run([sys.executable, "-m", "venv", str(target_venv)], check=True)
        subprocess.run([str(target_venv / "Scripts/python.exe"), "-m", "pip", "install", "--disable-pip-version-check",
                        "-r", str(candidate / "backend/requirements.txt")], check=True)
    mark("copy_environment" if unchanged else "install_environment")
    python = str(target_venv / "Scripts/python.exe")
    subprocess.run([python, "-m", "pip", "check"], check=True)
    prefix = subprocess.check_output([python, "-c", "import sys; print(sys.prefix)"], text=True).strip()
    if Path(prefix).resolve() != target_venv.resolve():
        raise ValueError("Candidate Python resolves outside its own environment")
    mark("validate_environment")
    spec = importlib.util.spec_from_file_location("preserve_assets", candidate / "scripts/preserve-frontend-assets.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.preserve_assets(candidate / "frontend/dist", previous / "frontend/dist")
    mark("preserve_assets")
    verify_files(previous, baseline)
    # Compare the exact inventories being sealed. Each later verification
    # independently reopens both environments after ACL setup and at switch.
    dependencies = inventory(target_venv)
    previous_dependencies = inventory((previous / "backend/.venv").resolve())
    if unchanged and dependencies != previous_dependencies:
        raise ValueError("Copied Python environment differs from the immutable source")
    candidate_files = inventory(candidate)
    if any(candidate_files.get(name) != digest for group in ("source_sha256", "dist_sha256")
           for name, digest in manifest[group].items()):
        raise ValueError("Installed files differ from verified bundle")
    mark("compare_installed_files")
    generated = precompile_startup(candidate, python, candidate_files, dependencies)
    candidate_files.update(generated)
    if inventory(candidate) != candidate_files or inventory(target_venv) != dependencies:
        raise ValueError("Installed files changed during precompilation")
    mark("precompile_startup")
    write_json(stage / "preparation-seconds.json", timings)
    write_json(stage / "prepared.json", {"manifest_sha256": config["manifest_sha256"],
               "previous": str(previous), "candidate": str(candidate), "previous_files": baseline,
               "candidate_files": candidate_files, "dependencies_reused": unchanged,
               "config_sha256": sha256(stage / "host.json"),
               "dependency_files": dependencies, "previous_dependency_files": previous_dependencies})


def verify(stage: Path, candidate: Path, previous: Path) -> None:
    config = json.loads((stage / "host.json").read_text(encoding="utf-8"))
    receipt = json.loads((stage / "prepared.json").read_text(encoding="utf-8"))
    if (receipt["manifest_sha256"] != config["manifest_sha256"]
            or receipt["config_sha256"] != sha256(stage / "host.json")
            or Path(receipt["candidate"]).resolve() != candidate.resolve()
            or Path(receipt["previous"]).resolve() != previous.resolve()):
        raise ValueError("Prepared receipt belongs to another candidate")
    verify_bundle(stage, config["manifest_sha256"])
    check_companions(config, candidate)
    for root, key in ((previous, "previous_files"), (candidate, "candidate_files")):
        if inventory(root) != receipt[key]:
            raise ValueError(f"Release inventory changed: {root}")
    for root, key in (((previous / "backend/.venv").resolve(), "previous_dependency_files"),
                      (candidate / "backend/.venv", "dependency_files")):
        if inventory(root) != receipt[key]:
            raise ValueError("Installed dependency files changed")


def check_companions(config: dict, candidate: Path) -> None:
    # Independent scheduled helpers must match the reviewed candidate. Updating
    # a running recorder/backup tool is a separate lifecycle operation, never an
    # unannounced file overwrite during an application release.
    for source, target in config["companion_files"].items():
        safe_name(source)
        if companion_digest(source, (candidate / source).read_bytes()) != companion_digest(source, Path(target).read_bytes()):
            raise ValueError(f"Independent helper differs: {source}; complete its reviewed rollout before application activation")


def expected_restart_disarm(observed: dict, baseline: dict) -> bool:
    """Accept only the worker's documented fail-closed restart transition."""
    before = baseline.get("configs", {})
    after = observed.get("configs", {})
    if not before or set(before) != set(after) or set(baseline["runs"]) != set(observed["runs"]):
        return False
    for key, old in before.items():
        new = after[key]
        old_run, new_run = baseline["runs"].get(key), observed["runs"].get(key)
        if old == new and old_run == new_run:
            continue
        if not old_run or not new_run or not (
            old_run["id"] == new_run["id"] and old_run["status"] == "running"
            and old_run.get("dry_run") is False and new_run.get("dry_run") is False
            and new_run["status"] == "stopped"
            and new_run.get("stop_reason") == "worker_restart_requires_rearm"
            and old.get("enabled") == "True" and new.get("enabled") == "False"
        ):
            return False
        if {k: v for k, v in old.items() if k not in {"enabled", "updated_at"}} != {
            k: v for k, v in new.items() if k not in {"enabled", "updated_at"}
        }:
            return False
    return True


class WaitForSwitch(ValueError):
    """A live position or active research window can clear without a deployment."""


class WaitForResearch(WaitForSwitch):
    """Only this wait can be shortened by release-specific operator approval."""


def check_gate_snapshot(observed: dict, baseline: dict | None, require_flat: bool,
                        allow_restart_disarm: bool = False) -> None:
    if baseline and (observed["config_sha256"] != baseline["config_sha256"] or observed["runs"] != baseline["runs"]):
        if not allow_restart_disarm or not expected_restart_disarm(observed, baseline):
            raise ValueError("Trading configuration or runner identity/status changed")
    if observed["unresolved_attempts"]:
        raise ValueError("Pending/unknown order attempts block release")
    for account in observed["accounts"]:
        if account["simulated"] is not True or account["can_trade"] is not True:
            raise ValueError("Account eligibility is not verified")
        if require_flat and (account["positions"] or account["orders"]):
            raise WaitForSwitch("Broker exposure is active; wait without interrupting management")


def review_full_switch(observed, monitored, *, active_trading):
    """Planning only. This cannot approve a switch or replace any activation gate."""
    check_gate_snapshot(observed, None, require_flat=True)
    if not monitored or any(
        type(row.get(field)) is not int or row[field] != 0
        for row in monitored for field in ("positions", "orders")
    ):
        raise WaitForSwitch("Stage only. Monitored accounts have exposure or incomplete evidence")
    if active_trading is not False:
        raise WaitForSwitch("Stage only. Defer the full switch to a quiet window")


def check_research_windows(observed: dict, config: dict, approved_commit: str | None = None) -> None:
    """A restart ends every open post-exit observation window early.

    The missing interval is never reconstructed, so those entries are excluded
    from the exit study. Activation waits for the windows to close unless the
    private host configuration explicitly accepts the loss.
    """
    windows = observed.get("open_research_windows") or []
    if approved_commit is not None:
        if not re.fullmatch(r"[0-9a-f]{40}", approved_commit) or approved_commit != config["git_commit"]:
            raise ValueError("Research approval belongs to a different release")
        observed["research_gap_approved_for"] = approved_commit
    if windows and approved_commit is None and config.get("accept_research_window_gaps") is not True:
        latest = max(w["cutoff"] for w in windows)
        raise WaitForResearch(f"{len(windows)} post-exit research windows are open until {latest}. "
                              "Restarting now would cut them short.")


def open_research_windows(db, BotOrderAttempt, now: datetime) -> list[dict]:
    rows = db.query(BotOrderAttempt.id, BotOrderAttempt.account_id, BotOrderAttempt.raw_request).filter(
        BotOrderAttempt.raw_request["strategySnapshot"]["research_cutoff"].as_string() > now.isoformat()).limit(1000).all()
    windows = []
    for entry_id, account_id, request in rows:
        runner = ((request or {}).get("timeExit") or {}).get("runner") or {}
        cutoff = (request or {}).get("strategySnapshot", {}).get("research_cutoff")
        if runner.get("entry_at") and cutoff:
            windows.append({"entry_id": int(entry_id), "account_id": int(account_id), "cutoff": cutoff})
    return windows


def load_release_environment(root: Path) -> None:
    sys.path.insert(0, str(root / "backend"))
    from dotenv import load_dotenv
    load_dotenv(root / "backend/.env", override=True)
    os.environ["TOPSIGNAL_DB_SCHEMA_INIT"] = "skip"
    os.environ["TOPSIGNAL_ENV"] = "production"


def check_application(root: Path) -> None:
    # Import every candidate route before STOP. Importing does not run the ASGI
    # lifespan, take the worker lease or bind a socket.
    load_release_environment(root)
    from app.main import _validate_runtime_security_configuration
    _validate_runtime_security_configuration()


def gate_client_factory(root: Path, previous: Path):
    # A pre-upgrade serving release still owns its own preflight and rollback.
    # Never fall back on a missing candidate module or a failed validation.
    if root == previous and not (root / "backend/app/runtime_security.py").is_file():
        from app.main import _projectx_client_for_user, _validate_runtime_security_configuration
        _validate_runtime_security_configuration()
        return _projectx_client_for_user
    from app.runtime_security import validate_runtime_security_configuration
    from app.projectx_access import projectx_client_for_user
    validate_runtime_security_configuration()
    return projectx_client_for_user


def practice_candidate(db, configs):
    """Single opted-in interactive runner only. Never infer consent from a config."""
    from app.models import Account, BotRun, BotRuntimeLease
    from app.bot_worker import _run_disarm_reason
    from app.services import practice_accounts
    from app.services.topbot_time_exit import pending_exits
    runs = db.query(BotRun).filter_by(status="running", dry_run=False).all()
    if len(runs) != 1:
        return None
    run, = runs
    cfg = next((c for c in configs if c.id == run.bot_config_id), None)
    if (not cfg or not practice_accounts.review_config(cfg) or cfg.strategy_params.get("practice_auto_resume") is not True
            or cfg.user_id != run.user_id or cfg.account_id != run.account_id or _run_disarm_reason(run, cfg)
            or run.last_error or run.raw_state.get("instrument_pause") or run.raw_state.get("practice_auto_resume_pending")
            or pending_exits(db).filter_by(account_id=cfg.account_id).first()):
        return None
    account = db.query(Account).filter_by(user_id=cfg.user_id, provider="projectx", external_id=str(cfg.account_id),
                                          provider_simulated=True, account_state="ACTIVE", is_visible=True,
                                          can_trade=True, archived_at=None, trade_data_source="projectx").one_or_none()
    now = datetime.now(timezone.utc)
    lease = db.get(BotRuntimeLease, "recurring-bot-evaluator-v1")
    if (not account or not re.fullmatch(r"PRAC-V2-[0-9]+-[0-9]+", account.name or "")
            or not lease or not lease.acquired_at <= run.started_at <= now < lease.expires_at
            or not run.last_heartbeat_at or not 0 <= (now - run.last_heartbeat_at).total_seconds() <= 45
            or lease.details.get("state") != "running" or lease.details.get("provider_status") != "ok"
            or lease.details.get("retrying_runs") != 0 or lease.details.get("unresolved_live_submissions") != 0):
        return None
    return dict(config_id=cfg.id, run_id=run.id, account_id=cfg.account_id, name=account.name,
                scheduled=run.raw_state.get("practice_schedule") is True)


def practice_read(path, headers):
    with urlopen(Request("http://127.0.0.1:8000/api/" + path, headers=headers), timeout=10) as response:
        return json.load(response)


def capture_practice(candidate, observed, release):
    """Read the serving process's actual review. Do not use audit history or offered dates."""
    if not candidate:
        return None
    key = str(candidate["config_id"])
    row = observed["configs"][key]
    broker = next(a for a in observed["accounts"] if a["account_id"] == candidate["account_id"])
    if broker["positions"] or broker["orders"] or observed["runs"][key]["id"] != candidate["run_id"]:
        return None
    headers = local_headers()
    activity = practice_read(f"bots/{key}/activity?limit=1", headers)
    guard, review = activity["profit_guard"], activity.get("practice_review")
    run = activity["runs"][0]
    if (not activity["config"]["enabled"] or run["id"] != candidate["run_id"] or run["status"] != "running"
            or run["dry_run"] is not False or run.get("last_error") or activity.get("submission_warning")
            or not guard["available"] or guard["error"] or guard["trigger"] or guard.get("has_open_position")):
        return None
    if candidate["scheduled"]:
        if (not review or review["approved"] is not True or review["provider_name"] != candidate["name"]
                or not review["session_ends"] or review["session_ends"][-1] != review["expires_at"]):
            return None
        ends = review["session_ends"]
    else:
        # The current-day review has no schedule. Only this live, scope-checked
        # field exposes its actual expiration while the single-day bot is on.
        stats = practice_read(f"accounts/{candidate['account_id']}/topbot/statistics", headers)
        future = stats["exit_settings"]["future_entries"]
        if (stats["account_id"] != candidate["account_id"] or not future["bot_enabled"]
                or stats["exit_settings"]["open_trades"] or not future["reviewed_entry_cutoff"]):
            return None
        ends = [future["reviewed_entry_cutoff"]]
    return dict(candidate, ends=ends, release=release, captured=datetime.now(timezone.utc).isoformat(),
                tick=time.monotonic(), settings={k: v for k, v in row.items() if k not in {"enabled", "updated_at"}})


def gate(stage: Path, config: dict, root: Path, record: bool, require_flat: bool,
         allow_restart_disarm: bool = False, preview: bool = False, approved_commit: str | None = None,
         recover_market_session: bool = False) -> dict:
    load_release_environment(root)
    from sqlalchemy import text
    from app.db import SessionLocal
    from app.models import BotConfig, BotRun, BotOrderAttempt, BotRuntimeLease
    client_for_user = gate_client_factory(root, Path(config["previous_release"]).resolve())
    ids = {int(n) for n in config["bot_config_ids"]}
    if not ids:
        raise ValueError("Explicit bot_config_ids are required")
    clients = {}
    with SessionLocal() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        active = {r.id for r in db.query(BotConfig).filter(BotConfig.enabled.is_(True))}
        active |= {r.bot_config_id for r in db.query(BotRun).filter(BotRun.status == "running")}
        if not active.issubset(ids):
            raise ValueError("Configured release scope omits enabled/running bots")
        configs = db.query(BotConfig).filter(BotConfig.id.in_(ids)).order_by(BotConfig.id).all()
        if {r.id for r in configs} != ids or any(r.provider != "projectx" for r in configs):
            raise ValueError("Unknown bot or unsupported provider in release scope")
        rows = [{column.name: str(getattr(row, column.name)) for column in BotConfig.__table__.columns} for row in configs]
        runs = {}
        for row in configs:
            run = db.query(BotRun).filter(BotRun.bot_config_id == row.id).order_by(BotRun.id.desc()).first()
            runs[str(row.id)] = {"id": run.id, "status": run.status, "dry_run": run.dry_run,
                                 "stop_reason": run.stop_reason} if run else None
            key = (str(row.user_id), int(row.account_id))
            if key not in clients:
                clients[key] = client_for_user(db, user_id=str(row.user_id))
        unresolved = db.query(BotOrderAttempt).filter(BotOrderAttempt.bot_config_id.in_(ids),
                           BotOrderAttempt.status.in_(["pending", "submission_unknown"])).count()
        database_bytes = db.execute(text("select pg_database_size(current_database())")).scalar()
        research_windows = open_research_windows(db, BotOrderAttempt, datetime.now(timezone.utc)) if record else []
        candidate = None
        if record and not preview:
            try:
                candidate = practice_candidate(db, configs)
            except Exception as exc:
                print(f"Practice continuation unavailable ({type(exc).__name__})")
        released = not record and db.get(BotRuntimeLease, "recurring-bot-evaluator-v1") is None
        db.rollback()
    if preview:
        check_research_windows({"open_research_windows": research_windows}, config, approved_commit)
    observed = {"config_sha256": hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(),
                "configs": {row["id"]: row for row in rows},
                "runs": runs, "unresolved_attempts": unresolved, "database_bytes": database_bytes, "accounts": []}
    allowed = {"Auth/loginKey", "Account/search", "Position/searchOpen", "Order/searchOpen"}
    for (_, account_id), client in clients.items():
        original = client._request_once

        def readonly(method, path, _original=original, **kwargs):
            route = path.lstrip("/").removeprefix("api/")
            if route not in allowed:
                raise ValueError("Release gate denied a broker mutation")
            return _original(method, path, **kwargs)

        client._request_once = readonly
        accounts = client.list_accounts(only_active_accounts=False)
        account = next((a for a in accounts if int(a.get("id", a.get("account_id", 0))) == account_id), None)
        if not account:
            raise ValueError("Broker account missing")
        observed["accounts"].append({"account_id": account_id, "simulated": account.get("simulated"),
                    "can_trade": account.get("can_trade"),
                    "positions": len(client.search_open_positions(account_id=account_id)),
                    "orders": len(client.search_open_orders(account_id=account_id))})
    baseline_path = stage / "broker-before.json"
    baseline = None if record else json.loads(baseline_path.read_text(encoding="utf-8"))
    check_gate_snapshot(observed, baseline, require_flat, allow_restart_disarm)
    if preview:
        return observed
    if record:
        # Only before stopping: after the switch the reader re-establishes retention itself.
        observed["open_research_windows"] = research_windows
        check_research_windows(observed, config, approved_commit)
    observed["restart_disarmed"] = bool(baseline and observed["runs"] != baseline["runs"])
    if record:
        if baseline_path.exists():
            raise ValueError("Broker baseline already exists; cannot overwrite activation evidence")
        if recover_market_session:
            if "backend/app/services/projectx_market_session.py" not in config["companion_files"]:
                raise ValueError("Verified shared-session recorder companion required")
            write_json(stage / "recorder-session-interrupted.json", interrupted_market_session(config))
        else:
            write_json(stage / "recorder-before.json", independent_recording(config))
        try:
            observed["practice"] = capture_practice(candidate, observed, config["release_id"])
        except Exception as exc:
            print(f"Practice review unavailable ({type(exc).__name__}); leaving stopped")
            observed["practice"] = None
        write_json(baseline_path, observed)
    elif not allow_restart_disarm and require_flat and baseline.get("practice"):
        # Only after graceful STOP, unchanged runner/settings and a second
        # flat broker check. A killed worker leaves its lease behind.
        write_json(stage / "practice-stopped.json", baseline["practice"] if released else None)
    write_json(stage / "broker-latest.json", observed)
    return observed


def health(config: dict, root: Path) -> dict:
    result = {}
    for path in ("http://127.0.0.1:4173/", "http://127.0.0.1:8000/health", "http://127.0.0.1:8000/ready",
                 "http://127.0.0.1:8000/health/worker?require_enabled=true"):
        with urlopen(path, timeout=5) as response:
            body = response.read()
            if response.status != 200:
                raise ValueError("Release health probe failed")
            index = root / "frontend/dist/index.html"
            pointer = root / "frontend/dashboard.json"
            if pointer.exists():
                active = json.loads(pointer.read_bytes())["active"]
                if active:
                    index = index.parent / "dashboard-builds" / safe_name(active) / "index.html"
            if path.endswith(":4173/") and body != index.read_bytes():
                raise ValueError("Served frontend does not match candidate")
            result[path] = response.status
    return result


def local_headers() -> dict:
    origin = "http://127.0.0.1:4173"
    base = "http://127.0.0.1:8000"
    headers = {"Origin": origin, "X-TopSignal-Local-Access": "device", "Content-Type": "application/json"}
    with urlopen(Request(base + "/auth/local/device", data=b"{}", headers=headers), timeout=15) as response:
        headers["Authorization"] = "Bearer " + json.load(response)["access_token"]
    return headers


def resume_practice(stage, config, nonce):
    """One authenticated delivery, even if the reply is lost. Never replay a start."""
    before = json.loads((stage / "broker-before.json").read_bytes())
    latest = json.loads((stage / "broker-latest.json").read_bytes())
    transfer = json.loads((stage / "practice-stopped.json").read_bytes())
    if (not transfer or transfer != before["practice"] or transfer["release"] != config["release_id"]
            or not re.fullmatch("[a-f0-9]{32}", nonce)
            or not latest["restart_disarmed"] or not expected_restart_disarm(latest, before)
            or latest["runs"][str(transfer["config_id"])]["stop_reason"] != "worker_restart_requires_rearm"
            or not (stage / "task-after.xml").is_file()
            or json.loads((stage / "recording-verification.json").read_bytes())["verified"] is not True):
        raise ValueError("No matching verified Practice switch")
    check_gate_snapshot(latest, before, require_flat=True, allow_restart_disarm=True)
    headers = local_headers()
    with (stage / "practice-attempt.json").open("x", encoding="utf-8") as attempt:
        json.dump({"at": time.time(), "previous_id": transfer["run_id"]}, attempt)
    request = Request("http://127.0.0.1:8000/api/bots/resume-practice-deployment",
                      data=json.dumps({"nonce": nonce}).encode(), headers=headers)
    with urlopen(request, timeout=60) as response:
        reply = json.load(response)
    if reply["previous_id"] != transfer["run_id"] or reply["status"] != "running":
        raise ValueError("Practice continuation not confirmed")
    # Require a worker heartbeat after Start and a fresh verified opening if
    # already inside an entry window. Between dates the worker remains waiting.
    acknowledged = datetime.now(timezone.utc)
    end = time.monotonic() + 35
    while time.monotonic() < end:
        activity = practice_read(f"bots/{transfer['config_id']}/activity?limit=1", headers)
        run, review = activity["runs"][0], activity["practice_review"]
        if (run["id"] != reply["run_id"] or run["status"] != "running" or run["dry_run"] is not False
                or run["account_id"] != transfer["account_id"] or not activity["config"]["enabled"]
                or run.get("last_error") or activity.get("submission_warning")
                or not review or not review["approved"] or not review["session_ends"]):
            raise ValueError("Practice run or approved dates changed")
        dates = [datetime.fromisoformat(d) for d in review["session_ends"]]
        if dates != [datetime.fromisoformat(d) for d in transfer["ends"][-len(dates):]]:
            raise ValueError("Practice session cutoffs changed")
        local = datetime.now(ZoneInfo("America/New_York"))
        first = dates[0].astimezone(local.tzinfo)
        opening = first.replace(hour=9, minute=30) <= local and (first - local).total_seconds() >= 126
        if (run["last_heartbeat_at"] and datetime.fromisoformat(run["last_heartbeat_at"]) > acknowledged
                and (not opening or review["session_verified"])):
            result = dict(reply, ends=review["session_ends"], session_verified=review["session_verified"])
            write_json(stage / "practice-resumed.json", result)
            return result
        time.sleep(1)
    raise ValueError("Practice worker progress was not confirmed")


class StudyStarting(ValueError):
    """A scoped study with raw data still needs a fresh processing heartbeat."""


def study_freshness(configs, *, processed_after=None):
    url = "http://127.0.0.1:8000/api/recording/health"
    with urlopen(Request(url, headers=local_headers()), timeout=15) as response:
        studies = json.load(response).get("independent_studies", [])
    if not studies or any(str(s.get("account")) != configs.get(str(s.get("config")), {}).get("account_id")
                          or not s.get("contract_id") or not s.get("last_raw_at")
                          or s.get("state") not in {"processing", "scheduled_closure", "waiting_for_progress"}
                          for s in studies):
        raise ValueError("Independent study freshness unavailable or stalled")
    if any(not s.get("helper_fresh") or s["state"] == "waiting_for_progress" for s in studies):
        raise StudyStarting("Independent study has not published fresh progress")
    if processed_after is not None:
        for study in studies:
            if study["state"] == "scheduled_closure":
                continue
            processed = datetime.fromisoformat(study.get("last_processed_at") or "")
            if processed.utcoffset() is None or processed > datetime.now(timezone.utc):
                raise ValueError("Invalid independent study progress timestamp")
            if processed <= processed_after:
                raise StudyStarting("Waiting for newly processed study data after startup")
    return studies


def recording(account_ids: list[int]) -> dict:
    base = "http://127.0.0.1:8000"
    headers = local_headers()
    readings = {}
    for account in account_ids:
        with urlopen(Request(base + f"/api/accounts/{int(account)}/topbot/statistics", headers=headers), timeout=15) as response:
            data = json.load(response)
        evidence = (data.get("depth") or {}).get("evidence") or {}
        status = evidence.get("recording") or {}
        readings[str(account)] = {"capture_id": evidence.get("capture_id"),
                                 **{n: status.get(n) for n in ("state", "durable_events", "dropped_events")}}
    return readings


def check_recording(before: dict, after: dict) -> None:
    if not before or set(before) != set(after):
        raise ValueError("Recording coverage changed or is unavailable")
    for account, first in before.items():
        last = after[account]
        if first["state"] != "recording" or last["state"] != "recording":
            raise ValueError("Recording has not recovered")
        if not first["capture_id"] or first["capture_id"] != last["capture_id"]:
            raise ValueError("Recording restarted during verification")
        if not isinstance(first["dropped_events"], int) or first["dropped_events"] != 0 or last["dropped_events"] != 0:
            raise ValueError("Recording reports dropped events")
        if not isinstance(first["durable_events"], int) or not isinstance(last["durable_events"], int) or last["durable_events"] < first["durable_events"]:
            raise ValueError("Recording durability regressed")


def recorder_status(config: dict) -> dict:
    path = Path(config["runtime_root"]) / "depth-recorder/status.json"
    return json.loads(path.read_bytes())


def recorder_sample(status: dict, states: set[str]) -> dict:
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(status["at"])).total_seconds()
    detail = status.get("recording") or {}
    sample = {"state": status.get("state"), "pid": status.get("pid"),
              "capture_id": detail.get("run_id"), "durable_events": detail.get("durable_event_index"),
              "rejected_events": (detail.get("counts") or {}).get("gap", 0),
              "errors": status.get("errors"), "at": status["at"]}
    if (not -30 <= age <= 60 or sample["state"] not in states or not sample["pid"]
            or not sample["capture_id"] or (status.get("storage") or {}).get("blocked_reason")
            or not isinstance(sample["durable_events"], int)
            or not isinstance(sample["errors"], int)):
        raise ValueError("Independent recording is stale, blocked or unavailable")
    return sample


def independent_recording(config: dict) -> dict:
    return recorder_sample(recorder_status(config), {"recording"})


def market_recovery_reading(config: dict) -> dict:
    status = recorder_status(config)
    sample = recorder_sample(status, {"reconnecting", "subscribing", "recording"})
    detail = status["recording"]
    error = status.get("last_error") or {}
    targets = {"SubscribeContractQuotes", "SubscribeContractTrades", "SubscribeContractMarketDepth"}
    if (status.get("schema") != "mnq-depth-recorder-status-v1" or status.get("broker_mutation_calls") != 0
            or not str(status.get("contract_id")).startswith("CON.F.US.MNQ.") or status.get("paper_only") is not True
            or (Path(config["runtime_root"]) / "depth-recorder/STOP").exists()):
        raise ValueError("Unexpected MNQ recorder or active recorder STOP")

    def age(stamp):
        return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds() if stamp else float("inf")

    acknowledgements = status.get("subscription_acknowledgements") or {}
    return {**sample, "contract": status["contract_id"], "last_error": error,
            "capacity_rejection": (error.get("status_code") == 429 and -5 <= age(error.get("at")) <= 90),
            "fresh_depth": -5 <= age(detail.get("last_depth_at")) <= 15,
            "subscribed": all(acknowledgements.get(t) == "accepted" for t in targets),
            "counts": {k: detail["counts"].get(k, 0) for k in ("depth", "trade", "quote")}}


def interrupted_market_session(config: dict) -> dict:
    reading = market_recovery_reading(config)
    if reading["state"] != "reconnecting" or not reading["capacity_rejection"]:
        raise ValueError("ProjectX is not currently rejecting the recorder with HTTP 429")
    return reading


def market_advanced(first: dict, last: dict) -> bool:
    return (last["state"] == "recording" and last["subscribed"] and last["fresh_depth"]
            and last["durable_events"] > first["durable_events"]
            and all(last["counts"][k] > n for k, n in first["counts"].items()))


def restore_market_session(stage: Path, config: dict) -> None:
    interrupted = json.loads((stage / "recorder-session-interrupted.json").read_bytes())
    stop = Path(config["runtime_root"]) / "STOP"
    marker = (stage / "owned-stop.txt").read_text(encoding="utf-8")
    deadline = time.monotonic() + 95
    first = None
    while time.monotonic() < deadline:
        if not marker or stop.read_text(encoding="utf-8") != marker:
            raise ValueError("Release does not own the API shutdown")
        reading = market_recovery_reading(config)
        if (any(interrupted[k] != reading[k] for k in ("pid", "capture_id", "contract", "rejected_events"))
                or reading["durable_events"] < interrupted["durable_events"] or reading["errors"] < interrupted["errors"]
                or reading["errors"] > interrupted["errors"] and not reading["capacity_rejection"]):
            raise ValueError("Recorder changed or reported another failure during Market Hub recovery")
        if first is not None:
            check_independent_recording(first, reading)
            if market_advanced(first, reading):
                write_json(stage / "recorder-session-restored.json", {"first": first, "last": reading})
                write_json(stage / "recorder-before.json", reading)
                return
        elif market_advanced(interrupted, reading):
            first = reading
        time.sleep(1)
    raise ValueError("Same recorder did not resume durable MNQ quotes, trades and depth")


def check_independent_recording(before: dict, after: dict) -> None:
    if any(before[k] != after[k] for k in ("pid", "capture_id", "rejected_events", "errors")):
        raise ValueError("Independent recorder restarted or reported new errors/loss")
    if after["durable_events"] < before["durable_events"]:
        raise ValueError("Independent recording durability regressed")


def recording_startup(config, configs, accounts, baseline):
    """Require active captures and a fresh study before starting the two timed intervals."""
    started = time.monotonic()
    # Reconnection can publish a listening heartbeat with the last pre-stop
    # observation. Require committed market progress during this startup.
    processed_after = datetime.now(timezone.utc)
    prior = baseline
    seen = {}
    history = []
    while True:
        independent = independent_recording(config)
        check_independent_recording(baseline, independent)
        check_independent_recording(prior, independent)
        prior = independent
        # A stopped bot has no application capture. Its study still reconnects
        # to the new API and publishes committed progress every 30 seconds.
        application = recording(accounts) if accounts else {}
        if set(application) != set(map(str, accounts)):
            raise ValueError("Recording coverage changed during startup")
        for key, row in application.items():
            # A worker that has not yet registered its capture returns no
            # recording fields. Never discard a partial or failed observation.
            if key not in seen and all(value is None for value in row.values()):
                continue
            check_recording({key: seen.get(key, row)}, {key: row})
            seen[key] = row
        try:
            study_freshness(configs, processed_after=processed_after)
            fresh = True
        except StudyStarting:
            fresh = False
        elapsed = time.monotonic() - started
        if elapsed >= 90:
            raise ValueError("Recording startup timed out before verification")
        if fresh and len(seen) == len(accounts):
            return independent, application, history, round(elapsed, 3)
        history.append(dict(independent=independent, application=application, study_ready=fresh))
        print(f"Waiting for recording startup ({len(seen)}/{len(accounts)} captures, study ready={fresh})", flush=True)
        time.sleep(min(5, 90-elapsed))


def monitor_recording(stage: Path, integrity_check=None) -> None:
    config = json.loads((stage / "host.json").read_text(encoding="utf-8"))
    latest = json.loads((stage / "broker-latest.json").read_text(encoding="utf-8"))
    # A deliberately disarmed bot has no application capture. The independent
    # recorder remains mandatory even when every trading run is stopped.
    accounts = sorted({int(row["account_id"]) for key, row in latest["configs"].items()
                       if row["enabled"] == "True" and (latest["runs"].get(key) or {}).get("status") == "running"})
    baseline = json.loads((stage / "recorder-before.json").read_text(encoding="utf-8"))
    initial, first, startup, startup_seconds = recording_startup(config, latest["configs"], accounts, baseline)
    independent, samples = [initial], [first] if accounts else []
    integrity_seconds = None
    for index in range(2):
        if index == 0 and integrity_check is not None:
            # Fill only the idle portion of the first observation interval.
            # Never shorten either interval or issue a receipt after drift.
            start = time.monotonic()
            integrity_check()
            integrity_seconds = time.monotonic() - start
            print(f"Post-start integrity verified in {integrity_seconds:.3f}s", flush=True)
            time.sleep(max(0, 10 - integrity_seconds))
        else:
            time.sleep(10)
        independent.append(independent_recording(config))
        check_independent_recording(baseline, independent[-1])
        check_independent_recording(independent[-2], independent[-1])
        if accounts:
            samples.append(recording(accounts))
            check_recording(samples[0], samples[-1])
            check_recording(samples[-2], samples[-1])
    studies = study_freshness(latest["configs"])
    if (stage / "recorder-session-restored.json").exists():
        settled = market_recovery_reading(config)
        check_independent_recording(baseline, settled)
        if settled["contract"] != baseline["contract"] or not market_advanced(baseline, settled):
            raise ValueError("Recovered MNQ recording stopped advancing after the switch")
        independent.append(settled)
    write_json(stage / "recording-verification.json", {"study_freshness": studies, "samples": samples, "active_accounts": accounts,
               "startup_samples": startup, "startup_seconds": startup_seconds,
               "independent_samples": independent, "integrity_seconds": integrity_seconds, "verified": True})


def migration_check(root: Path) -> None:
    from dotenv import load_dotenv
    load_dotenv(root / "backend/.env", override=True)
    os.environ["TOPSIGNAL_ENV"] = "production"
    os.environ["TOPSIGNAL_DB_SCHEMA_INIT"] = "skip"
    subprocess.run([sys.executable, "-B", str(root / "backend/tools/migrate_db.py"), "--check"],
                   cwd=root, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "verify", "check-app", "gate", "window", "health", "recording",
                                           "verify-recording", "recover-market", "migration-check", "resume-practice"])
    parser.add_argument("--nonce")
    parser.add_argument("--stage", required=True, type=Path)
    parser.add_argument("--previous", action="store_true")
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--allow-exposure", action="store_true")
    parser.add_argument("--allow-restart-disarm", action="store_true")
    parser.add_argument("--research-gap-commit")
    parser.add_argument("--recover-market-session", action="store_true")
    args = parser.parse_args()
    stage = args.stage.resolve()
    config = json.loads((stage / "host.json").read_text(encoding="utf-8"))
    releases = Path(config["releases_root"]).resolve()
    previous = Path(config["previous_release"]).resolve()
    candidate = releases / config["release_id"]
    if (candidate.parent != releases or not previous.is_relative_to(releases) or candidate == previous
            or candidate.exists() and candidate.resolve() != candidate):
        raise ValueError("Release paths must be distinct and inside releases_root")
    root = previous if args.previous else candidate
    # Only the candidate app checks following full verification use its cache.
    # Keep the verifier, early window checks and previous release independent.
    if args.command in {"check-app", "gate"} and not args.previous:
        sys.pycache_prefix = str(candidate / "bc")
    if args.command == "prepare":
        prepare(stage, config, candidate, previous)
    elif args.command == "verify":
        verify(stage, candidate, previous)
    elif args.command == "check-app":
        check_application(candidate)
    elif args.command == "window":
        if (stage / "broker-before.json").exists():
            raise ValueError("Prior switch crossed preflight; inspect activation.log before recovery")
        try:
            gate(stage, config, previous, True, True, preview=True, approved_commit=args.research_gap_commit)
            print(json.dumps({"ready": True}))
        except WaitForSwitch as error:
            print(json.dumps({"ready": False, "research": isinstance(error, WaitForResearch), "reason": str(error)}))
    elif args.command == "gate":
        gate(stage, config, root, args.record, not args.allow_exposure, args.allow_restart_disarm,
             approved_commit=args.research_gap_commit, recover_market_session=args.recover_market_session)
    elif args.command == "recover-market":
        restore_market_session(stage, config)
    elif args.command == "health":
        print(json.dumps(health(config, root)))
    elif args.command == "migration-check":
        migration_check(root)
    elif args.command == "resume-practice":
        print(json.dumps(resume_practice(stage, config, args.nonce)))
    elif args.command == "verify-recording":
        monitor_recording(stage, lambda: verify(stage, candidate, previous))
    else:
        monitor_recording(stage)


if __name__ == "__main__":
    main()
