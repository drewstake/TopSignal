import sys
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.services.imbalance_study import Observations, open_store

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import track_imbalances
from imbalance_report import session_interval, trading_day, execution_rows, observed, reconcile, version_label
from imbalance_study import EpisodeMatches


def test_study_follows_wall_scope_without_instant_imbalance_episodes(monkeypatch):
    client = Mock()
    monkeypatch.setattr(track_imbalances, "pg", lambda _: nullcontext(client))
    params = dict(revision="qqq_wall_reclaim_v2", imbalance_threshold=0.1, persistence_seconds=0)
    client.execute.return_value.fetchone.return_value = (12, "MNQ", params)
    cfg = dict(config=40, account=29)
    assert track_imbalances.scope(None, cfg) == ("12", "MNQ", 0.1, 30)
    assert client.execute.call_args.args[1] == (40, 29)
    params.update(revision="dom_contrarian_v1", persistence_seconds=45)
    assert track_imbalances.scope(None, cfg)[-1] == 45
    params.update(revision="unknown")
    with pytest.raises(ValueError, match="unavailable"):
        track_imbalances.scope(None, cfg)
    client.execute.return_value.fetchone.return_value = None
    with pytest.raises(ValueError, match="unavailable"):
        track_imbalances.scope(None, cfg)


def test_wall_recovery_does_not_annotate_nearby_imbalance_episodes():
    client = Mock()
    now = datetime.now(UTC)
    rules = {"entry": {"revision": "qqq_wall_reclaim_v2"}}
    client.execute.return_value.fetchall.return_value = [
        (1, "BUY", "blocked", "MNQ", 1, None, "wall-version", None, "recovery",
         "capture", rules, {}, 1, None, now, "blocked"),
    ]
    _, _, _, matches = execution_rows(client, "owner", 29, 40)
    result = matches.lookup("MNQ", "capture", "recovery", now.timestamp(), 1)
    assert result["version"] is None and result["disposition"] == "Unknown"
    assert not matches.timeline


def test_version_labels_use_saved_rules_and_limits():
    trade = {"mode": "fixed", "contract": "CON.F.US.MNQ.Z26"}
    entry = {"revision": "dom_contrarian_v1", "imbalance_direction": "following"}
    plan = {"initial_stop_points": 25, "take_profit_points": 25}
    limits = {"daily_profit_target": 800, "max_daily_loss": "800.000000"}
    assert version_label(trade, entry, plan, limits, 2) == "Follow imbalance · 2 MNQ · 25-pt fixed bracket · ±$800/day"
    assert version_label(trade, {"revision": "dom_contrarian_v1"}, plan, {}, 1).startswith("Contrarian · 1 MNQ")
    assert version_label(trade, {"revision": "qqq_wall_reclaim_v2"}, plan, {}, 1).startswith("QQQ wall reclaim v2 · 1 MNQ")
    assert version_label(trade, {}, {}, {}, None) == "Fixed bracket"


def event(at):
    return {"kind": "episode_qualified", "direction": -1, "episode_at": str(at - 30)}


def previous_rules(db, cap, at):
    attempt = dict(id=1, user_id="o", account_id=2, bot_config_id=3, provider_order_id=None,
                   runner={}, capture=cap, episode="prior", at=at, version="v1", direction="contrarian",
                   contract_id="MNQ", status="blocked")
    reconcile(db, EpisodeMatches([attempt], [], "o", 2, 3), [])


def test_pairs_are_prior_same_hour_nonoverlapping_and_side_correct(tmp_path):
    db = open_store(tmp_path / "study.sqlite3")
    start = datetime(2026, 11, 17, 15, tzinfo=UTC).timestamp()
    obs = Observations(db, "Worker", "cap", "MNQ", start)
    for n in range(1100):
        is_signal = n in (600, 601)
        price = 101 if 630 <= n < 700 else 100
        events = [event(start + 600)] if is_signal else []
        obs.observe(
            start + n,
            {"ready": True, "bid": price, "ask": price + 0.25, "imbalance": 0.18 if is_signal else 0},
            events,
            0.1,
            30,
        )
    row = db.execute("SELECT * FROM anchors WHERE side=1").fetchone()
    other = db.execute("SELECT * FROM anchors WHERE id=?", (row["control"],)).fetchone()
    assert row["at"] - other["at"] >= 300
    previous_rules(db, "cap", start)
    report = observed(db, "Worker", "MNQ", start, start + 1100)
    assert report["total"] == 1
    assert report["horizons"][0]["pairs"] == 1
    assert report["horizons"][0]["signal"] == 0.75
    assert report["horizons"][0]["baseline"] == -0.25
    point = report["horizons"][0]
    assert point["signal"] - point["baseline"] == 1
    assert point["difference"] is point["interval"] is None
    assert point["sessions"] == point["effective_sessions"] == 1
    assert report["horizons"][2]["signal"] == -0.25


def test_gap_keeps_episode_blocks_horizons_and_short_pays_spread(tmp_path):
    db = open_store(tmp_path / "study.sqlite3")
    book = {"ready": True, "bid": 100, "ask": 100.25, "imbalance": 0.2}
    obs = Observations(db, "Worker", "first", "MNQ", 1000)
    obs.observe(
        1000, book, [{"kind": "episode_qualified", "direction": 1, "episode_at": "episode"}], 0.1, 30
    )
    for n in range(1, 32):
        obs.observe(1000 + n, book, [], 0.1, 30)
    next_obs = Observations(db, "Worker", "first", "MNQ", 1000, obs.checkpoint())
    next_obs.observe(1140, book, [], 0.1, 30)
    previous_rules(db, "first", 1000)
    report = observed(db, "Worker", "MNQ", 1000, 1140)
    assert report["matched"] == 0 and report["total"] == 1
    assert report["recent"][0]["moves"]["30"]["points"] == -0.25
    assert report["recent"][0]["moves"]["120"]["reason"] == "quote gap"
    assert report["horizons"][2]["valid"] == 0
    assert observed(db, "Independent", "MNQ", 1000, 1140)["total"] == 0


def test_qualification_without_executable_quote_is_counted(tmp_path):
    db = open_store(tmp_path / "study.sqlite3")
    obs = Observations(db, "Worker", "scope", "MNQ", 0)
    obs.observe(100, None, [event(100)], 0.1, 30)
    assert db.execute("SELECT count(*) FROM anchors WHERE side!=0").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM marks WHERE bid IS NULL").fetchone()[0] == 3


def test_worker_tail_resumes_idempotently_and_censors_closed_capture(tmp_path):
    from datetime import timedelta

    from app.services.topbot_depth import DepthState
    from app.services.topbot_evidence import Capture

    contract = "CON.F.US.MNQ.Z26"
    original = Capture("owner", contract, root=tmp_path / "input", free_floor=0)
    live = DepthState(contract)
    start = datetime.now(UTC)
    try:
        for n in range(40):
            now = start + timedelta(seconds=n)
            evt = {
                "event": "snapshot",
                "data": {
                    "contract_id": contract,
                    "timestamp": now.isoformat(),
                    "sequence": n + 1,
                    "bids": [{"price": 100, "size": 9 if n < 35 else 5}],
                    "asks": [{"price": 100.25, "size": 5}],
                },
            }
            live.apply(evt, now)
            original.append(evt, now, live.transitions)
    finally:
        original.close()
    db = open_store(tmp_path / "study.sqlite3")
    args = (original.path, db, "owner", contract, 0.1, 30, start.timestamp())
    for _ in range(4):
        with db:
            track_imbalances.worker_chunk(*args)
    assert db.execute("SELECT count(*) FROM anchors WHERE side=-1").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM episode_ends").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM marks WHERE reason='worker capture ended'").fetchone()[0] == 3


def test_interval_resamples_whole_weighted_sessions_and_requires_twenty():
    from datetime import datetime

    stamp = datetime.fromisoformat("2026-12-22T18:00:00-05:00").timestamp()
    assert trading_day(stamp-1) != trading_day(stamp) == trading_day(stamp+7*3600)
    blocks = ((1, 1.0),)*19
    assert session_interval(blocks)["interval"] is None
    assert session_interval(blocks+((1, 1.0),))["interval"] == (1.0, 1.0)
    uneven = blocks+((10, -10.0),)
    result = session_interval(uneven)
    assert result["sessions"] == 20
    assert result["effective_sessions"] == 29**2/119
    assert result["interval"][0] < 0 < result["interval"][1] == 1
    session_interval.cache_clear()
    assert session_interval(uneven) == result
