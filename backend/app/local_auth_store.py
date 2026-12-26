"""Local owner store access and validation without HTTP route registration."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
from uuid import UUID


def enabled() -> bool:
    return bool(os.getenv("TOPSIGNAL_LOCAL_AUTH_DB", "").strip())


def mode() -> str:
    value = os.getenv("TOPSIGNAL_LOCAL_AUTH_MODE", "password").strip()
    if value not in {"password", "trusted_device"}:
        raise RuntimeError("Invalid TOPSIGNAL_LOCAL_AUTH_MODE")
    return value


@contextmanager
def connect():
    path = Path(os.environ.get("TOPSIGNAL_LOCAL_AUTH_DB", ""))
    if not enabled() or not path.is_absolute() or not path.is_file():
        raise RuntimeError("Local authentication store unavailable")
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def validate_configuration() -> None:
    if mode() == "trusted_device":
        from .auth import auth_required
        if not enabled() or not auth_required():
            raise RuntimeError("Trusted-device access requires an owner store and AUTH_REQUIRED=true")
    if not enabled():
        return
    with connect() as db:
        owner = db.execute("SELECT * FROM owner WHERE id=1").fetchone()
        if (owner is None or UUID(owner["user_id"]).int == 0
                or len(owner["signing_key"]) < 32):
            raise RuntimeError("Invalid local authentication owner")
