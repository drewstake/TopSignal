from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import time

import numpy as np
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")
from app import main
from app.services import mnq_coverage as coverage, mnq_coverage_report as report
from app.services import mnq_research_dataset as data, mnq_research_experiment as experiment
from app.services.mnq_research_store import directory, frozen_model, selected_dataset, session_manifest
from tools.depth_recording import SegmentRecorder

OWNER = sha256(b"owner").hexdigest()
FIRST = date(2024, 1, 8)
CONTRACT = "CON.F.US.MNQ.H24"


def recording(root, day, *, boundaries=False):
    start = datetime.combine(day, datetime.min.time(), timezone.utc).replace(hour=15)
    writer = SegmentRecorder(root / "depth-recordings-v1" / "totals", OWNER)
    for s in range(401):
        if boundaries and s == 132:
            continue
        level = 100 + (s % 83) * .25
        at = start + timedelta(seconds=s, milliseconds=100)
        p = dict(schema="mnq-book-totals-v2", source_capture_id="a" * 32, generation=1, best_bid=level,
                 best_ask=level + .25, quality_flags=[], side_age_ms=dict(bid=4, ask=6),
                 provider_age_ms=dict(bid=10, ask=15), bid_contracts=999, ask_contracts=800)
        if s != 65:
            p["nearest"] = {"1": dict(bid_levels=1, ask_levels=1, bid_contracts=2+s%5, ask_contracts=3)}
        if boundaries and s >= 260:
            contract = "CON.F.US.MNQ.M24"
        else:
            contract = CONTRACT
        writer.append(contract, "book_totals", p, received_at=at.isoformat())
    writer.close()
    return int(start.timestamp())


def test_export_reconciles_with_coverage_across_gap_and_roll(tmp_path):
    start = recording(tmp_path, FIRST, boundaries=True)
    session = data.build_session(tmp_path, OWNER, FIRST)
    source = coverage.build_day(tmp_path, OWNER, FIRST.isoformat())
    windows = report.detail(source, "market", 60, 60, "windows", 0)
    assert windows["eligible"] == session["eligible"] == 12 + 7 + 21
    assert session["reasons"] == {"missing_lookback_quote": 3, "missing_best_level_sizes": 1}
    assert session["rows"] + session["excluded"] == session["eligible"]
    scope = directory(tmp_path, OWNER)
    manifest = session_manifest(scope, session["version"])
    assert len(manifest["sources"]) == 1 and manifest["owner_hash"] == OWNER
    folder = scope / "sessions" / session["version"]
    rows = pq.read_table(folder / "rows.parquet").to_pylist()
    skipped = pq.read_table(folder / "exclusions.parquet").to_pylist()
    eligible = {s for w in windows["rows"] for s in range(w["start"], w["end"])}
    assert sorted(r["decision_s"] for r in rows + skipped) == sorted(eligible)
    assert [r["decision_s"] - start for r in skipped] == [60, 66, 193, 320]
    for row in rows:
        s = row["decision_s"]
        assert (s-60)*data.US >= row["lookback_quote_us"] >= (s-61)*data.US
        assert row["decision_quote_us"] <= s*data.US < row["entry_quote_us"]
        assert row["outcome_quote_us"] <= (s+60)*data.US < row["exit_quote_us"]
        assert row["imbalance"] == (row["bid_size"]-row["ask_size"])/(row["bid_size"]+row["ask_size"])
    assert data.build_session(tmp_path, OWNER, FIRST) == session
    assert data.build_session(tmp_path, "b" * 64, FIRST)["rows"] == 0
    path = folder / "rows.parquet"
    path.write_bytes(path.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="content check"):
        data.build_session(tmp_path, OWNER, FIRST)


def test_receipt_cutoff_label_ties_and_paper_arrivals():
    def q(s, bid, bid_size=7):
        return data.Quote(round(s * data.US), 1, bid, bid+.25, bid_size, 3)
    earlier = [q(0, 99), q(59.9, 110), q(60, 100)]
    def row(later):
        [(result, rejection)] = data.examples({"book": [*earlier, *later]}, [[60, 61, "book", "usable"]])
        assert rejection is None
        return result
    tied = row([q(60.001, 111, 900), q(120, 100), q(120.2, 95)])
    higher = row([q(60.001, 210, 1), q(120, 101), q(120.2, 115)])
    features = ["bid", "ask", "spread_ticks", "mid_change_ticks", "imbalance", "eastern_seconds", "decision_quote_us"]
    assert [tied[k] for k in features] == [higher[k] for k in features]
    assert tied["mid_change_ticks"] == 4 and tied["imbalance"] == .4
    assert tied["higher"] == 0 and higher["higher"] == 1
    assert tied["entry_ask"] == 111.25 and tied["exit_bid"] == 95


def test_frozen_models_share_population_and_score_later_days_without_refit(tmp_path, monkeypatch):
    dates = [(FIRST + timedelta(days=i)).isoformat() for i in range(4)]
    for d in dates[:3]:
        recording(tmp_path, date.fromisoformat(d))
    def build():
        return data.build_dataset(tmp_path, OWNER, dates[0], dates[2], lambda _: None)
    dataset_id = build()
    assert build() == dataset_id
    scope = directory(tmp_path, OWNER)
    sessions = selected_dataset(scope, dataset_id)["sessions"]
    seen, original_fit, original_read = [], experiment.fit, experiment.read_population
    def fit(x, y, cols):
        seen.append((x.copy(), y.copy()))
        return original_fit(x, y, cols)
    reads = []
    def read(scope, session, *, paper=False):
        reads.append(session["day"])
        if paper:
            assert (next((scope / "experiments").glob("*/frozen.json")).parent / "registration.json").is_file()
        return original_read(scope, session, paper=paper)
    monkeypatch.setattr(experiment, "fit", fit)
    monkeypatch.setattr(experiment, "read_population", read)
    version = experiment.fit_and_score(tmp_path, OWNER, dataset_id, dates[0], lambda _: None)
    assert reads == dates[:3]
    frozen = frozen_model(scope, version)
    np.testing.assert_array_equal(seen[0][1], seen[1][1])
    np.testing.assert_array_equal(seen[0][0], seen[1][0][:, :-1])
    rows = original_read(scope, sessions[0])
    assert frozen["training_population_sha256"] == sha256(experiment.population_bytes(rows)).hexdigest()
    np.testing.assert_array_equal(frozen["models"]["imbalance"]["mean"], experiment.design(rows).mean(axis=0))
    folder = scope / "experiments" / version
    old = (folder / "frozen.json").read_bytes()
    card = json.loads((folder / "scorecard.json").read_bytes())
    assert card["evaluated_days"] == 2 and card["rows"] == sum(s["rows"] for s in sessions[1:])
    for s in sessions[1:]:
        scored = json.loads((folder / "scores" / (s["day"] + ".json")).read_bytes())
        rows = original_read(scope, s)
        assert scored["population_sha256"] == sha256(experiment.population_bytes(rows)).hexdigest()
        for name in experiment.MODELS:
            p = experiment.predict(experiment.design(rows), frozen["models"][name])
            assert scored[name]["brier"] == pytest.approx(np.mean((p - rows["higher"]) ** 2))
            assert sum(b["n"] for b in scored[name]["calibration"]) == s["rows"]
    assert card["ci95"] == pytest.approx([card["difference"], card["difference"]])
    recording(tmp_path, date.fromisoformat(dates[3]))
    monkeypatch.setattr(experiment, "fit", lambda *a: pytest.fail("Scoring refit the model"))
    monkeypatch.setitem(experiment.PROTOCOL, "paper", {**experiment.PROTOCOL["paper"], "fee_usd_per_side": 99})
    experiment.score_completed(tmp_path, OWNER, version, dates[3], lambda _: None)
    updated = json.loads((folder / "scorecard.json").read_bytes())
    assert updated["evaluated_days"] == 3 and updated["daily"][:2] == card["daily"]
    assert updated["settings"]["fee_usd_per_side"] == card["settings"]["fee_usd_per_side"] == .61
    assert (folder / "frozen.json").read_bytes() == old
    experiment.score_completed(tmp_path, OWNER, version, dates[3], lambda _: None)
    assert json.loads((folder / "scorecard.json").read_bytes()) == updated
    with pytest.raises(ValueError, match="after the frozen cutoff"):
        experiment.score_completed(tmp_path, OWNER, version, dates[0], lambda _: None)


def test_paper_threshold_fees_and_one_open_position():
    rows = dict(decision_s=np.array([0, 1, 60, 61, 122]), entry_ask=np.array([101, 50, 25, 103, 95]),
                exit_bid=np.array([102, 100, 100, 105, 110]))
    got = experiment.paper_result(rows, np.array([.55, .99, .99, .6, .5499]), experiment.PROTOCOL["paper"])
    assert got["trades"] == 2
    assert got["net_ticks"] == pytest.approx(12 - 2*(2 + 1.22/.5))
    assert got["ticks_per_trade"] == pytest.approx(got["net_ticks"] / 2)


def test_research_api_build_survives_polling_and_is_owner_scoped(tmp_path, monkeypatch):
    recording(tmp_path, FIRST)
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: "owner")
    monkeypatch.setattr(main, "get_projectx_account_row", lambda db, id, user_id: object() if id == 7 else None)
    class Session:
        def rollback(self):
            pass
    route = "/api/accounts/{account_id}/mnq-research"
    app = FastAPI()
    app.add_api_route(route, main.get_mnq_research)
    app.add_api_route(route, main.run_mnq_research, methods=["POST"], status_code=202)
    app.dependency_overrides[main.get_db] = Session
    with TestClient(app) as api:
        url = route.format(account_id=7)
        request = dict(action="build", first=FIRST.isoformat(), last=FIRST.isoformat())
        assert api.post(route.format(account_id=9), json=request).status_code == 404
        assert api.post(url, json={**request, "first": "2023-01-01"}).status_code == 422
        assert api.get(url, params={"dataset": "../escape"}).status_code == 422
        job = api.post(url, json=request)
        assert job.status_code == 202 and job.json()["state"] == "running"
        end = time.monotonic() + 40
        while time.monotonic() < end:
            response = api.get(url)
            assert response.status_code == 200
            result = response.json()
            if result["job"]["state"] != "running":
                break
            time.sleep(.1)
        assert result["job"]["state"] == "ready", result["job"]
        assert result["dataset"]["eligible"] == 281 and result["dataset"]["rows"] == 279
        monkeypatch.setattr(main, "get_authenticated_user_id", lambda: "another-owner")
        assert api.get(url).json()["datasets"] == []
        assert api.get(url, params={"dataset": result["dataset"]["version"]}).status_code == 404


def test_open_session_cannot_be_exported():
    with pytest.raises(ValueError, match="completed"):
        data.completed_periods(FIRST, datetime(2024, 1, 8, 16, tzinfo=timezone.utc))
