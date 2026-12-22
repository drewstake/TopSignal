"""Resolve the action log for both the trading worker and offline readers."""
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3


ROUTE = "active-ssd-v1.json"
DATABASE = "actions.sqlite3"


def valid_owner(value):
    return re.fullmatch("[0-9a-f]{64}", value)


def read_route(directory):
    data = json.loads((directory / ROUTE).read_bytes())
    root = Path(data["root"])
    owners = data["owners"]
    if (not root.is_absolute() or root == directory or not owners
            or not all(valid_owner(k) and re.fullmatch("[0-9a-f]{32}", v) for k, v in owners.items())):
        raise ValueError("Invalid TopBot action storage configuration")
    return root, owners


@lru_cache(maxsize=8)
def _route(directory):
    # Installed only while the worker is stopped. Keep HDD reads off the order path.
    try:
        return read_route(directory)
    except FileNotFoundError:
        if (directory / "retired-v1").exists():
            raise ValueError("Missing TopBot SSD storage configuration")
        return directory, None


def journal(cache, owner_hash):
    if not valid_owner(owner_hash):
        raise ValueError("Invalid action log owner")
    directory = Path(os.getenv("TOPSIGNAL_TOPBOT_AUDIT_DIR") or cache / "topbot-audit")
    root, owners = _route(directory)
    if owners is not None and owner_hash not in owners:
        raise ValueError("TopBot action log was not provisioned for this owner")
    return root / owner_hash / DATABASE, owners and owners[owner_hash]


def check_identity(db, token):
    if db.execute("SELECT token FROM audit_storage").fetchall() != [(token,)]:
        raise sqlite3.DatabaseError("Wrong TopBot action log")
    # Never recreate missing protection tables on a migrated store.
    db.execute("SELECT seq FROM events LIMIT 0")
    db.execute("SELECT event_seq FROM fill_identity LIMIT 0")
    db.execute("SELECT state FROM daily_profit_guard LIMIT 0")
