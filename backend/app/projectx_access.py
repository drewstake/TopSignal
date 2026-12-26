"""Resolve user-scoped broker access identically in the API and release checks."""
from __future__ import annotations

import logging
import os

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from .auth import _read_bool_env, auth_required
from .runtime_security import runtime_is_local_only
from .services.projectx_client import ProjectXClient
from .services.projectx_credentials import (
    get_projectx_credentials,
    ProjectXCredentialsEncryptionKeyMissing,
    ProjectXCredentialsUnavailable,
)

logger = logging.getLogger(__name__)


def _access_error(status_code: int, detail: str):
    # Keep the API's exact error type without loading FastAPI on healthy gates.
    from fastapi import HTTPException
    return HTTPException(status_code=status_code, detail=detail)


def _first_nonempty_env(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value and value.strip():
            return value.strip()
    return None


def _allow_legacy_projectx_env_credentials() -> bool:
    # Shared provider credentials are a single-user development escape hatch,
    # never an authenticated/cloud fallback. CORS is not a trust boundary and
    # must not decide whether one user's brokerage credentials serve another.
    return (_read_bool_env("ALLOW_LEGACY_PROJECTX_ENV_CREDENTIALS", False)
            and not auth_required() and runtime_is_local_only())


def projectx_client_for_user(db: Session, *, user_id: str) -> ProjectXClient:
    allow_legacy_env = _allow_legacy_projectx_env_credentials()
    try:
        credentials = get_projectx_credentials(db, user_id=user_id)
    except OperationalError:
        db.rollback()
        if allow_legacy_env:
            logger.warning(
                "projectx_provider_credentials_table_missing_using_legacy_env",
                extra={"reason_code": "provider_credentials_table_missing"},
            )
            return ProjectXClient.from_env()
        raise _access_error(status_code=500, detail="provider_credentials_table_missing")
    except ProjectXCredentialsUnavailable as exc:
        db.rollback()
        # A row exists for this user, so an env fallback would hide a changed or
        # missing encryption key and test a different credential than the app owns.
        logger.warning(
            "projectx_credentials_unavailable",
            extra={
                "reason_code": "projectx_credentials_unavailable",
                "encryption_key_missing": isinstance(
                    exc,
                    ProjectXCredentialsEncryptionKeyMissing,
                ),
            },
        )
        raise _access_error(status_code=500, detail="projectx_credentials_unavailable") from exc

    if credentials is None:
        if allow_legacy_env:
            logger.info(
                "projectx_legacy_env_credentials_used",
                extra={"reason_code": "projectx_credentials_not_configured"},
            )
            return ProjectXClient.from_env()
        raise _access_error(status_code=400, detail="projectx_credentials_not_configured")

    base_url = _first_nonempty_env(
        "PROJECTX_API_BASE_URL",
        "PROJECTX_BASE_URL",
        "PROJECTX_GATEWAY_URL",
        "TOPSTEP_API_BASE_URL",
        "TOPSTEPX_API_BASE_URL",
    )
    if not base_url:
        raise _access_error(status_code=500, detail="projectx_api_base_url_not_configured")

    return ProjectXClient(
        base_url=base_url,
        username=credentials.username,
        api_key=credentials.api_key,
    )
