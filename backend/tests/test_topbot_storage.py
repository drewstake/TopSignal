from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from app.services import topbot_audit as audit, topbot_profit_guard as guard, topbot_storage as storage
from tools import topbot_audit_backup as backup


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "RESERVE", 0)
    audit.record("owner", 1, "entry_fill_verified", operation="first")
    guard.observe("owner", 1, -501)
    return audit.location("owner").parents[1], tmp_path / "ssd", tmp_path / "backups"


def install(paths):
    directory, destination, output = paths
    before = backup.snapshot(directory, output, before=True)
    audit.record("owner", 1, "after_preflight")
    backup.migrate(directory, destination, before)
    storage._route.cache_clear()  # The worker restarts after the offline migration.
    return audit.location("owner")


def test_cutover_and_live_wal_snapshot(paths):
    directory, destination, output = paths
    path = install(paths)
    assert path.parents[1] == destination
    assert guard.read("owner", 1)["trigger"] == "daily_loss_limit_reached"
    assert audit.page("owner", 1)["items"][0]["kind"] == "after_preflight"
    assert audit.record("owner", 1, "entry_fill_verified", operation="first") == 1
    with audit.connection("owner") as writer:
        assert writer.execute("PRAGMA synchronous").fetchone() == (2,)
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        with pytest.raises(sqlite3.IntegrityError, match="append_only"):
            writer.execute("DELETE FROM events")
        writer.rollback()
        seq = audit.record("owner", 1, "in_wal")
        assert Path(str(path) + "-wal").stat().st_size > 0
        writer.execute("INSERT INTO events(account,at,kind,payload) VALUES(1,'','in_progress','{}')")
        done = backup.snapshot(directory, output)
    copy = done / path.relative_to(destination)
    receipt = json.loads((done / "verified.json").read_bytes())["files"][path.parent.name]
    assert receipt["sha256"] == sha256(copy.read_bytes()).hexdigest()
    with closing(sqlite3.connect(copy.as_uri() + "?immutable=1", uri=True)) as db:
        assert db.execute("SELECT max(seq) FROM events").fetchone() == (seq,)
        assert backup.facts(db)["guards"] == 1
    assert backup.snapshot(directory, output) != done
    assert copy.exists()


def test_missing_or_wrong_ssd_blocks_orders_and_backup(paths):
    directory, _, output = paths
    path = install(paths)
    path.rename(path.with_suffix(".saved"))
    calls = []
    client = audit.AuditedClient(SimpleNamespace(place_order=lambda **kw: calls.append(kw)),
                                 dict(owner="owner", account_id=1))
    with pytest.raises(sqlite3.Error):
        client.place_order(account_id=1)
    assert not calls and not path.exists()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE audit_storage(token)")
    with pytest.raises(sqlite3.DatabaseError, match="Wrong"):
        guard.read("owner", 1)
    with pytest.raises(sqlite3.DatabaseError):
        backup.snapshot(directory, output)
    assert not list(output.glob("2*/verified.json"))
    with pytest.raises(ValueError):
        audit.location("new owner")
    (directory / storage.ROUTE).unlink()
    storage._route.cache_clear()
    with pytest.raises(ValueError, match="Missing"):
        guard.read("owner", 1)


def test_failed_preflight_cannot_publish(paths, monkeypatch):
    directory, destination, output = paths
    before = backup.snapshot(directory, output, before=True)
    next(before.glob("*/actions.sqlite3")).write_bytes(b"bad")
    with pytest.raises(ValueError, match="changed"):
        backup.migrate(directory, destination, before)
    assert not destination.exists() and not (directory / storage.ROUTE).exists()
    monkeypatch.setattr(backup, "RESERVE", 10**20)
    with pytest.raises(OSError, match="capacity"):
        backup.snapshot(directory, output, before=True)
    assert list(output.glob("*/verified.json")) == [before / "verified.json"]
    assert guard.read("owner", 1)["trigger"] == "daily_loss_limit_reached"
