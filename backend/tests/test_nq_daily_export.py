from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import zlib

import pytest

from app.services import nasdaq_gex_daily as supervisor, nasdaq_gex_store as store
from app.services.nasdaq_gex_import import parse_chain, timestamp
from tools import nq_daily_export as export

NOW = timestamp("2026-12-23T15:00:00Z")
OWNER = "f" * 64
CONTRACT = "CON.F.US.MNQ.H27"
DAY = "2026-12-22"


def csv(day=DAY, delivery="NQH27"):
    header = "Date,Symbol,Expiry,Strike,Type,Last,IV,OI,Spot_Price\n"
    return (header + "".join(f"{day},{delivery},2026-12-23,27000,{side},2,.21,4,27005\n"
                             for side in "CP")).encode()


def counts(path):
    with closing(store.reader(path)) as db:
        return db.execute("SELECT count(*) FROM snapshots").fetchone()[0]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "FREE_FLOOR", 0)
    monkeypatch.setattr(export, "time", lambda: NOW)
    path = store.store_path(OWNER, tmp_path)
    old = csv("2026-12-08")
    store.save(path, parse_chain(old, now=NOW), old, clock=lambda: NOW - 14 * 86400)
    monkeypatch.setattr(export, "binding", lambda *_: (path, "NQH27"))
    item = dict(date=DAY, bytes=len(csv()), rows=2, expiries=1, contracts=1)
    monkeypatch.setattr(export, "catalog", lambda: item)
    monkeypatch.setattr(export, "download", lambda day: csv())
    return path, item


def test_update_once_replay_and_persistent_cooldown(tmp_path, setup, monkeypatch):
    path, _ = setup
    assert export.main(tmp_path, None) == 0
    assert counts(path) == 2
    with closing(store.reader(path)) as db:
        row = db.execute("SELECT * FROM snapshots WHERE trade_date=?", (DAY,)).fetchone()
        assert row["stage"] == "unclassified" and row["kind"] == "daily" and row["published"] is None
        assert zlib.decompress(row["original"]) == csv()
        assert db.execute("SELECT state FROM daily_refresh").fetchone()[0] == "imported"
    before = store.snapshot(path, CONTRACT, row["received"] - .01, terminal=True)
    assert before["trade_date"] == "2026-12-08" and not before["series"]
    assert row["received"] == NOW
    current = store.snapshot(path, CONTRACT, NOW, terminal=True)
    assert current["raw_sha256"] == sha256(csv()).hexdigest() and len(current["series"]) == 2
    assert not export.claim(path, NOW + 3599)
    monkeypatch.setattr(export, "time", lambda: NOW + 3600)
    monkeypatch.setattr(export, "download", lambda *_: pytest.fail("re-downloaded same session"))
    assert export.main(tmp_path, None) == 0 and counts(path) == 2


@pytest.mark.parametrize("field", ["bytes", "rows", "contracts", "expiries"])
def test_catalog_mismatch_preserves_old_revision(setup, field):
    path, item = setup
    item[field] += 1
    assert export.main(None, None) == 1 and counts(path) == 1


@pytest.mark.parametrize("day", ["2026-12-07", "2026-12-08", "2026-12-11", "2026-12-20",
                                  "2026-12-23", "2026-12-24", "2026-12-29"])
def test_no_export_for_old_weekend_or_unsettled_session(setup, day, monkeypatch):
    path, item = setup
    item["date"] = day
    monkeypatch.setattr(export, "download", lambda *_: pytest.fail("ineligible date"))
    assert export.main(None, None) == 0 and counts(path) == 1


def test_special_close_cannot_use_date_only_file(setup, monkeypatch):
    path, item = setup
    item["date"] = "2026-12-24"
    monkeypatch.setattr(export, "time", lambda: timestamp("2026-12-25T03:00:00Z"))
    monkeypatch.setattr(export, "download", lambda *_: pytest.fail("ambiguous holiday"))
    assert export.main(None, None) == 0 and counts(path) == 1


def test_preview_id_remains_mandatory(setup, monkeypatch):
    path, _ = setup
    original = store.preview
    monkeypatch.setattr(store, "preview", lambda *args: dict(original(*args), id="wrong"))
    assert export.main(None, None) == 1 and counts(path) == 1


@pytest.mark.parametrize("bad", [csv("2026-12-21"), csv(delivery="NQM27"), csv().replace(b",P,", b",C,"),
                                 csv().replace(b",4,", b",0,"), b"<html>Unavailable</html>",
                                 csv().replace(b"2026-12-23", b"2026-12-22")])
def test_ineligible_revision_keeps_previous(setup, monkeypatch, bad):
    path, item = setup
    item["bytes"] = len(bad)
    monkeypatch.setattr(export, "download", lambda *_: bad)
    assert export.main(None, None) == 1 and counts(path) == 1


def test_disconnect_retries_after_cooldown(setup, monkeypatch):
    path, _ = setup
    with monkeypatch.context() as patch:
        def offline(*_):
            raise TimeoutError("untrusted provider text")
        patch.setattr(export, "download", offline)
        assert export.main(None, None) == 1 and counts(path) == 1
    with closing(store.reader(path)) as db:
        assert db.execute("SELECT state FROM daily_refresh").fetchone()[0] == "failed_TimeoutError"
    assert export.main(None, None) == 0 and counts(path) == 1
    monkeypatch.setattr(export, "time", lambda: NOW + 3600)
    assert export.main(None, None) == 0 and counts(path) == 2


def test_interrupted_worker_cannot_overlap_and_resumes_after_delay(setup, monkeypatch):
    path, _ = setup
    assert export.claim(path, NOW)
    monkeypatch.setattr(export, "time", lambda: NOW + 299)
    assert export.main(None, None) == 2 and counts(path) == 1
    monkeypatch.setattr(export, "time", lambda: NOW + 300)
    assert export.main(None, None) == 0 and counts(path) == 2
    assert not export.claim(path, NOW + 601)


def test_operator_import_wins_during_fetch(setup, monkeypatch):
    path, _ = setup
    manual = csv().replace(b",4,", b",7,")
    def race(day):
        store.save(path, parse_chain(manual, now=NOW), manual)
        return csv()
    monkeypatch.setattr(export, "download", race)
    assert export.main(None, None) == 1 and counts(path) == 2
    with closing(store.reader(path)) as db:
        assert zlib.decompress(db.execute("SELECT original FROM snapshots WHERE trade_date=?", (DAY,)).fetchone()[0]) == manual


def test_owner_change_or_lost_recorder_does_not_commit(setup, monkeypatch):
    path, _ = setup
    pairs = iter([(path, "NQH27"), (path, "NQM27")])
    monkeypatch.setattr(export, "binding", lambda *_: next(pairs))
    assert export.main(None, None) == 1 and counts(path) == 1


def test_only_existing_vendor_eligible_and_capacity_still_enforced(tmp_path, setup, monkeypatch):
    path, _ = setup
    other = store.store_path("b"*64, tmp_path)
    assert not export.claim(other, NOW) and not other.exists()
    with store.writer(other) as db:
        db.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                   ("manual", DAY, "other", "final", "daily", None, NOW, "model", b"", b""))
    assert not export.claim(other, NOW)
    monkeypatch.setattr(store, "FREE_FLOOR", 2**62)
    with pytest.raises(ValueError, match="storage paused"):
        export.claim(path, NOW)


def test_actual_recorder_binding_is_strict(tmp_path, monkeypatch):
    def stamp(t):
        return datetime.fromtimestamp(t, timezone.utc).isoformat()
    status = tmp_path / "status.json"
    health = tmp_path / "depth-recordings-v1/recording-health.json"
    health.parent.mkdir()
    common = dict(at=stamp(NOW-1), connection_started_at=stamp(NOW-90), started_at=stamp(NOW-100),
                  pid=123, state="recording")
    sample = dict(received_at=stamp(NOW-2), quality_flags=[], source_capture_id="run", best_bid=27000,
                  best_ask=27000.25, provider_age_ms=dict(bid=14, ask=5))
    data = dict(common, storage={}, contract_id=CONTRACT, data_live=False,
                recording=dict(run_id="run", contract_totals=dict(latest=sample)))
    status.write_text(json.dumps(data))
    health.write_text(json.dumps(dict(common, owner_hash=OWNER)))
    original = export.recorder
    monkeypatch.setattr(export, "recorder", lambda *args: original(*args, at=NOW))
    assert export.binding(tmp_path, status) == (store.store_path(OWNER, tmp_path), "NQH27")
    for changes in (dict(data_live=True), dict(pid=999), dict(at=stamp(NOW-20)), dict(storage={"scan_stalled": True})):
        status.write_text(json.dumps(dict(data, **changes)))
        assert export.main(tmp_path, status) == 2


def test_isolated_exporter(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "private")
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", "private")
    assert "private" not in supervisor._environment().values()
    assert export.permitted(export.SITE + export.PAGE)
    for url in ("http://trading-commodity.com/download/nq/", export.SITE + ".example/download/nq/",
                export.SITE + "/other", "http://127.0.0.1:8000/download/nq/", "file:///tmp/foo"):
        assert not export.permitted(url)


def test_recorder_pressure_prevents_child_start(tmp_path, monkeypatch):
    from threading import Event
    from app.services import topbot_study_worker

    monkeypatch.setattr(topbot_study_worker, "recording_pressure", lambda: {"reason": "backlog"})
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *_: pytest.fail("started under pressure"))
    assert supervisor._worker(tmp_path / "status.json", Event()) == "deferred"
