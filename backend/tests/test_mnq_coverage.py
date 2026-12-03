from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import os
import sqlite3
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
from app import main
from app.services import mnq_coverage as coverage, mnq_coverage_report as reports, topbot_replay_index
from app.services.topbot_evidence import Capture
from tools.depth_recording import SegmentRecorder
from tools.depth_totals import TotalsRecorder

DAY = date(2026, 12, 3)
AT = datetime(2026, 12, 3, 15, tzinfo=timezone.utc)
OWNER = sha256(b"owner").hexdigest()
CONTRACT = "CON.F.US.MNQ.Z26"


def record_book(root, owner=OWNER, at=AT):
    recorder = TotalsRecorder(SegmentRecorder(root/"depth-recordings-v1", owner))
    for i in range(28):
        moment = (at+timedelta(milliseconds=i*250)).isoformat()
        typ = 2 if i % 2 == 0 else 1
        recorder.append(CONTRACT, "depth", dict(type=typ, volume=i+1, price=100 if typ == 2 else 100.25,
                        timestamp=moment), received_at=moment, monotonic_ns=i*250000000)
    recorder.close()


def test_verified_book_cache_revalidates_and_separates_owner(tmp_path):
    record_book(tmp_path)
    record_book(tmp_path, "b"*64)
    t = int(AT.timestamp())
    def get():
        return coverage.market_facts(tmp_path, OWNER, t, t+10)
    spans, errors, through = get()
    assert not errors and through == t+7
    assert [(a, b, reason) for a, b, _, reason in spans] == [(t, t+1, "reset"), (t+1, t+7, "usable")]
    assert get() == (spans, 0, through)
    assert coverage.market_facts(tmp_path, "c"*64, t, t+10) == ([], 0, None)
    import json
    marker = next(p for p in (tmp_path/"depth-recordings-v1/totals").rglob("*.segment.json")
                  if json.loads(p.read_bytes())["owner_hash"] == OWNER)
    recording = marker.parent / json.loads(marker.read_bytes())["file"]
    recording.write_bytes(b"x" * recording.stat().st_size)
    assert get() == ([[t, t+7, "", "unreadable"]], 1, None)


def test_worker_envelope_alone_never_qualifies_and_bad_anchor_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("TOPSIGNAL_TOPBOT_EVIDENCE_DIR", raising=False)
    monkeypatch.delenv("TOPSIGNAL_REPLAY_CHECKPOINT_DIR", raising=False)
    cap = Capture("owner", CONTRACT, root=tmp_path/"topbot-worker-evidence-v1", free_floor=0)
    with closing(cap):
        for i in range(42):
            now = AT + timedelta(milliseconds=i*250)
            cap.append(dict(event="snapshot", data=dict(contract_id=CONTRACT, sequence=i+1, timestamp=now.isoformat(),
                       bids=[dict(price=100, size=10)], asks=[dict(price=100.25, size=5)])), now, [])
    t = int(AT.timestamp())
    def get():
        spans, errors, _ = coverage.worker_facts(tmp_path, OWNER, t-3, t+15)
        return coverage.partition(spans, [[t-3, t+15]], "absent"), errors
    raw, errors = get()
    assert not errors and [r[3] for r in raw] == ["absent", "unchecked", "absent"]
    ix = tmp_path/topbot_replay_index.SCHEMA
    topbot_replay_index.advance(cap.path, "owner", CONTRACT, root=ix)
    spans, errors = get()
    assert not errors and [(s[0], s[1]) for s in spans if s[3] == "usable"] == [(t, t+10)]
    with closing(sqlite3.connect(ix / OWNER / cap.path.name)) as db, db:
        db.execute("UPDATE checkpoints SET batch_hash='wrong'")
    spans, errors = get()
    assert errors == 1 and all(s[3] != "usable" for s in spans)


def test_session_schedule_uses_exchange_hours_and_future_time_is_excluded(tmp_path):
    assert coverage.schedule(date(2026, 11, 28)) == []
    assert sum(b-a for a,b in coverage.schedule(date(2026, 11, 27))) == (19*60+15)*60
    assert coverage.schedule(date(2026, 11, 2))[0][0] == int(datetime(2026, 11, 1, 23, tzinfo=timezone.utc).timestamp())
    assert coverage.schedule(date(2026, 3, 9))[0][0] == int(datetime(2026, 3, 8, 22, tzinfo=timezone.utc).timestamp())
    report = coverage.build_day(tmp_path, OWNER, DAY.isoformat(), now=AT)
    assert report["scheduled"] == 23*3600 and report["elapsed"] == 16*3600
    assert not report["complete"]
    assert [s[3] for s in report["market"]["spans"]] == ["absent", "pending"]
    assert report["market"]["spans"][-1][:2] == [int(AT.timestamp())-90, int(AT.timestamp())]
    with pytest.raises(ValueError):
        coverage.build_day(tmp_path, "../escape", DAY.isoformat())


def test_window_edges_session_parts_and_colliding_captures():
    start = int(AT.timestamp())
    periods = [[start, start+30]]
    facts = dict(day=DAY.isoformat(), elapsed=30, scheduled=30, periods=periods, complete=True, as_of=AT.isoformat())
    signal = CONTRACT + "/a"
    spans = coverage.partition([[start, start+10, signal, "usable"], [start+9, start+17, CONTRACT+"/b", "usable"],
                                [start+20, start+30, signal, "usable"]], periods, "absent")
    assert [s[3] for s in spans] == ["usable", "overlap", "usable", "absent", "usable"]
    facts["market"] = dict(spans=spans, errors=0, through=start+30)
    page = reports.detail(facts, "market", 2, 3, "windows", 0)
    assert [(x["start"]-start, x["end"]-start) for x in page["rows"]] == [(2,6), (12,14), (22,27)]
    assert page["eligible"] == 11 and sum(p["eligible"] for p in page["parts"]) == 11
    assert page["status"] == "Selected windows" and page["longest"] == 10
    assert reports.detail(facts, "market", 2, 3, "gaps", 0)["rows"][0]["reason"] == "No saved observations"
    assert reports.decision_windows([[0, 120, signal, "usable"]], 60, 60) == []
    assert reports.decision_windows([[0, 121, signal, "usable"]], 60, 60) == [[60, 61, signal, "usable"]]


@pytest.mark.parametrize("updates,reason", [
    (dict(best_ask=100), "crossed"), (dict(best_bid=None), "missing_side"),
    (dict(side_age_ms=dict(bid=2, ask=2001)), "stale"),
    (dict(provider_age_ms=dict(bid=-1, ask=10)), "clock"), (dict(quality_flags=["roll"]), "reset"),
])
def test_sample_quality(updates, reason):
    fresh = dict(bid=10, ask=10)
    p = dict(quality_flags=[], best_bid=100, best_ask=100.25, side_age_ms=fresh, provider_age_ms=fresh)
    assert coverage.quality(p) == "usable"
    assert coverage.quality({**p, **updates}) == reason


def test_authenticated_route_rejects_foreign_accounts_and_invalid_controls(monkeypatch):
    app = FastAPI()
    app.add_api_route("/api/accounts/{account_id}/mnq-coverage", main.get_mnq_coverage)
    calls = []
    class Session:
        def rollback(self):
            pass
    app.dependency_overrides[main.get_db] = Session
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: "owner")
    monkeypatch.setattr(main, "get_projectx_account_row", lambda db, id, user_id: object() if id == 7 and user_id == "owner" else None)
    monkeypatch.setattr(reports, "report", lambda *args: calls.append(args) or {"day": "2026-12-03"})
    with TestClient(app) as api:
        route = "/api/accounts/7/mnq-coverage"
        assert api.get(route.replace("/7/", "/8/")).status_code == 404
        for q in ({"day":"oops"}, {"profile":"NQ"}, {"lookback":-1}, {"horizon":14401}, {"offset":-1}):
            assert api.get(route, params=q).status_code == 422
        reply = api.get(route, params={"day": "2026-12-03", "profile": "worker", "section":"windows"})
        assert reply.json() == {"account_id":7,"day":"2026-12-03"} and reply.headers["Cache-Control"] == "no-store"
    assert len(calls) == 1 and calls[0][1:4] == ("owner", DAY, "worker")


def test_daily_worker_via_normal_report_entry_point(tmp_path, monkeypatch):
    monkeypatch.setattr(reports, "recent_sessions", lambda day, count=5: [day])
    record_book(tmp_path, at=AT.replace(year=2019))
    prior = date(2019, 12, 3)
    def get():
        return reports.report(tmp_path, "owner", prior, "market", 1, 1, "windows", 0)
    first = get()
    assert first["state"] == "preparing"
    deadline = time.monotonic()+35
    answer = first
    while answer["state"] == "preparing" and time.monotonic() < deadline:
        time.sleep(.1)
        answer = get()
    assert answer["state"] == "ready"
    assert answer["detail"]["eligible"] == answer["recent"][0]["eligible"] == 4
    assert answer["detail"]["rows"][0]["contract"] == CONTRACT
    # An API restart can serve the completed day without launching another source scan.
    reports._days.clear()
    monkeypatch.setattr(reports, "_start", lambda key: pytest.fail("fresh saved report was rebuilt"))
    assert get()["detail"] == answer["detail"]
