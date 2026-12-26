"""Shared startup checks. Never import the web application or start a worker here."""
from __future__ import annotations

import os

from cryptography.fernet import Fernet
from sqlalchemy.engine import make_url

from .auth import _read_bool_env, auth_required
from .bot_worker_settings import BotWorkerSettings
from .database_security import validate_production_database_configuration
from .db import engine, resolve_database_host_mode
from . import local_auth_store


def runtime_is_local_only() -> bool:
    _, database_mode = resolve_database_host_mode()
    return database_mode == "local"


def validate_runtime_security_configuration() -> None:
    from .research_storage import validate_configuration
    validate_configuration()
    from .execution_storage import validate_authority
    validate_authority(engine)
    local_auth_store.validate_configuration()
    from .services.probabilistic_observation import enabled as observation_enabled, stop_policy
    observation_enabled()  # Fail startup on incompatible observation/live settings.
    stop_policy()  # An observation-only risk policy must never activate in another mode.
    local_only = runtime_is_local_only()
    runtime_environment = str(os.getenv("TOPSIGNAL_ENV") or "").strip().lower()
    if runtime_environment == "production" and not auth_required():
        raise RuntimeError(
            "AUTH_REQUIRED=true is required when TOPSIGNAL_ENV=production."
        )
    if runtime_environment == "production":
        for name in (
            "ALLOW_LEGACY_PROJECTX_ENV_CREDENTIALS",
            "ALLOW_INSECURE_LOCAL_CREDENTIALS_KEY",
            "ALLOW_QUERY_BEARER_TOKENS",
        ):
            if os.getenv(name, "false").strip().lower() not in {"false", "0", "no", "off"}:
                raise RuntimeError(f"{name} must be explicitly disabled in production")
        try:
            database_url = make_url(os.environ.get("DATABASE_URL", ""))
            if database_url.drivername != "postgresql+psycopg":
                raise ValueError("unsupported database")
        except Exception:
            raise RuntimeError("Production requires a valid postgresql+psycopg DATABASE_URL") from None
        validate_production_database_configuration()
        try:
            Fernet(os.environ.get("CREDENTIALS_ENCRYPTION_KEY", "").encode("ascii"))
        except (ValueError, TypeError, UnicodeError):
            raise RuntimeError("Production requires a valid CREDENTIALS_ENCRYPTION_KEY") from None
        if not local_auth_store.enabled():
            raise RuntimeError("Production requires TOPSIGNAL_LOCAL_AUTH_DB")
        if os.getenv("TOPSIGNAL_DB_SCHEMA_INIT", "skip").strip().lower() != "skip":
            raise RuntimeError("Production requires TOPSIGNAL_DB_SCHEMA_INIT=skip; use the migration runner")
        # Strictly validate worker timing and gate syntax before any startup
        # database work, even when the operator has not enabled the worker.
        BotWorkerSettings.from_env()
    if not auth_required() and not local_only:
        raise RuntimeError(
            "AUTH_REQUIRED=false is allowed only with a local database."
        )
    if _read_bool_env("ALLOW_LEGACY_PROJECTX_ENV_CREDENTIALS", False) and not local_only:
        raise RuntimeError(
            "ALLOW_LEGACY_PROJECTX_ENV_CREDENTIALS=true is allowed only in a fully local runtime."
        )
