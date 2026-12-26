"""Cold release checks must use the same code as the running application."""
import os
from pathlib import Path
import subprocess
import sys


def test_deployment_checks_do_not_load_the_server_or_worker(tmp_path):
    # A fresh interpreter catches accidental transitive imports even when other
    # tests have already loaded the application. No production configuration.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME", "LOCALAPPDATA",
    }}
    env.update(DATABASE_URL="sqlite+pysqlite:///:memory:", PYTHON_DOTENV_DISABLED="1")
    subprocess.run([sys.executable, "-I", "-B", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
from app.runtime_security import validate_runtime_security_configuration
validate_runtime_security_configuration()
from app.db import SessionLocal
from app.models import BotConfig, BotRun, BotOrderAttempt
from app.projectx_access import projectx_client_for_user
validate_runtime_security_configuration()
heavy = {'app.main', 'fastapi', 'app.bot_worker', 'app.services.bot_service'}
assert not heavy.intersection(sys.modules), heavy.intersection(sys.modules)
""", str(Path(__file__).resolve().parents[1])], env=env, cwd=tmp_path, check=True, timeout=60)


def test_runtime_and_release_share_validators_and_broker_identity(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite+pysqlite:///:memory:")
    from app import bot_worker, bot_worker_settings, local_auth, local_auth_store, main
    from app.projectx_access import projectx_client_for_user
    from app.runtime_security import validate_runtime_security_configuration

    assert main._validate_runtime_security_configuration is validate_runtime_security_configuration
    assert main._projectx_client_for_user is projectx_client_for_user
    assert bot_worker.BotWorkerSettings is bot_worker_settings.BotWorkerSettings
    assert local_auth.validate_configuration is local_auth_store.validate_configuration
