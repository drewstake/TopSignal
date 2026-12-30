"""Offline checks for passive ETF checkpointing with independent SQLite readers."""
from contextlib import closing
import sqlite3

from app.services.collection_wal import CollectionCheckpoints, configure


def test_checkpoint_is_passive_and_never_produces_a_missing_archive(tmp_path):
    helper = CollectionCheckpoints(tmp_path, "a"*64)
    for name, path in helper.files.items():
        helper.check(name, path)
        assert not path.exists()
    path = helper.files["trades"]
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(path)) as reader:
        db.execute("PRAGMA journal_mode=WAL")
        configure(db)
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert db.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 4096
        db.execute("CREATE TABLE receipts(payload BLOB)")
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0
        with db:
            db.execute("INSERT INTO receipts VALUES(zeroblob(800000))")
        helper.check("trades", path)
        assert not helper.checked
        assert reader.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0
        reader.rollback()
        helper.check("trades", path)
        assert "trades" in helper.checked
        assert reader.execute("SELECT length(payload) FROM receipts").fetchone()[0] == 800000
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
    helper.start()
    helper.close()
    assert not helper.thread.is_alive()


def test_checkpoint_start_failure_does_not_abort_the_collector(monkeypatch, tmp_path):
    helper = CollectionCheckpoints(tmp_path, "b"*64)
    def unavailable():
        raise RuntimeError("synthetic resource pressure")
    monkeypatch.setattr(helper.thread, "start", unavailable)
    helper.start()
    helper.close()
    assert not helper.thread.is_alive()
