from datetime import timedelta
from types import SimpleNamespace
import json
from threading import Event

import pytest

from test_topbot_reclaim import NOW, PARAMS, tick, publish, fake_run, wall, USER_A, CONTRACT_ID, db_session
from app.models import BotOrderAttempt
from app.services import topbot_reclaim_log as log
from app.services.topbot_depth import WorkerDepthState, feed
from app.services.topbot_reclaim_review import route, sample
from app.services.topbot_reclaim_report import report

SCOPE = USER_A, 9001, 40


@pytest.fixture
def monitored(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(log.writer, "errors", {})
    monkeypatch.setattr(log.writer, "dropped", {})
    monkeypatch.setattr(log.writer, "saved", {})
    log.writer.start()
    try:
        run = fake_run()
        run.dry_run = False
        config = SimpleNamespace(id=40, contract_id=CONTRACT_ID, strategy_params=PARAMS.copy())
        stream = {"state": WorkerDepthState(CONTRACT_ID)}
        monkeypatch.setitem(feed.streams, (str(USER_A), CONTRACT_ID), stream)
        wakes = []
        wall.release(wall.checkpoint(run, config, lambda: wakes.append(True), NOW, {}))
        publish(monkeypatch)
        detector = stream["reclaims"][9001]
        def step(seconds, distance, **kwargs):
            now = NOW + timedelta(seconds=seconds)
            detector.touched = now.timestamp()
            tick(detector, stream["state"], now, distance, **kwargs)
        yield detector, step, wakes, run, config
    finally:
        assert log.writer.close()


def history(db, *scope, now=NOW+timedelta(minutes=5)):
    log.writer.queue.join()
    result = report(db, *(scope or SCOPE), now=now)
    json.dumps(result, allow_nan=False)
    return result["items"]


def test_reset_storm_records_one_outage_then_the_next_reclaim(db_session, monitored):
    detector, step, wakes, _, _ = monitored
    step(0, 7)
    book = WorkerDepthState(CONTRACT_ID)
    for i in range(1507):
        detector.observe(book, NOW+timedelta(milliseconds=i+1), discontinuity=True)
    for i, distance in enumerate([7, 0, 2]):
        step(2+i*.3, distance)
    row, = history(db_session)
    assert row["decision"]["reason"] == "confirmed" and wakes == [True]
    events = log.read(SCOPE, log.day_key(NOW.timestamp()))
    assert [d["reason"] for _, s, _, d in events if s == "coverage"] == ["Book reset", None]
    assert log.writer.status(SCOPE)["dropped"] == 0


def test_burst_drains_in_bounded_commits_and_reports_inflight_lag(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    clock = [10.]
    monkeypatch.setattr(log, "monotonic", lambda: clock[0])
    entered, resume = Event(), Event()
    opens, commits = [], []
    original = log._open

    def delayed_open(file):
        opens.append(file)
        entered.set()
        assert resume.wait(5)
        db = original(file)
        db.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
        return db

    monkeypatch.setattr(log, "_open", delayed_open)
    recorder = log.Writer()
    at = NOW.timestamp()
    day = log.day_key(at)
    for i in range(3014):
        recorder.submit(SCOPE, day, str(i), "coverage", at, {"reason": "Book reset"})
    recorder.start()
    try:
        assert entered.wait(5)
        clock[0] += 10
        recorder.submit(SCOPE, day, "signal", "approach", at+10, {"first": True})
        recorder.submit(SCOPE, day, "signal", "approach", at+10, {"first": False})
        health = recorder.status(SCOPE)
        assert health["pending_events"] == 3016 and health["oldest_pending_seconds"] == 10
        assert health["last_saved"] is None
        assert recorder.status((USER_A, 9002, 40))["pending_events"] == 0
    finally:
        resume.set()
        assert recorder.close()
    assert len(opens) == 1 and len(commits) == 12
    events = log.read(SCOPE, day)
    assert len(events) == 3015 and events[-1] == ("signal", "approach", at+10, {"first": True})
    assert [int(k) for k, s, _, _ in events if s == "coverage"] == list(range(3014))
    health = recorder.status(SCOPE)
    assert health["pending_events"] == health["oldest_pending_seconds"] == health["dropped"] == 0
    assert health["last_saved"] and recorder.queue.unfinished_tasks == 0


def test_setup_history_batch_isolates_bad_payload_and_owner_files(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    other = "other", SCOPE[1], SCOPE[2]
    at = NOW.timestamp()
    day = log.day_key(at)
    recorder = log.Writer()
    for scope, key, data in [(SCOPE, "a", 1), (other, "a", 2), (SCOPE, "bad", float("nan")), (SCOPE, "b", 3)]:
        recorder.submit(scope, day, key, "pulse", at, dict(value=data))
    recorder.start()
    assert recorder.close()
    assert [d["value"] for *_, d in log.read(SCOPE, day)] == [1, 3]
    assert [d["value"] for *_, d in log.read(other, day)] == [2]
    assert recorder.status(SCOPE)["dropped"] == 1 and recorder.status(other)["dropped"] == 0


def test_writer_recovers_a_busy_file_and_rechecks_capacity_on_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    original = log._open
    opened = []

    def busy_once(file):
        opened.append(file)
        if len(opened) == 1:
            raise log.sqlite3.OperationalError("busy")
        return original(file)

    monkeypatch.setattr(log, "_open", busy_once)
    recorder = log.Writer()
    at = NOW.timestamp()
    day = log.day_key(at)
    recorder.start()
    try:
        for key in ("first", "second"):
            recorder.submit(SCOPE, day, key, "pulse", at, {})
            recorder.queue.join()
        assert len(opened) == 2 and recorder.status(SCOPE)["error"] is None
        # Another reader sees both commits while the writer remains open.
        assert [row[0] for row in log.read(SCOPE, day)] == ["first", "second"]
        monkeypatch.setattr(log, "FLOOR", 10**30)
        for key in ("third", "fourth"):
            recorder.submit(SCOPE, day, key, "pulse", at, {})
    finally:
        assert recorder.close()
    assert recorder.status(SCOPE)["dropped"] == 2
    assert recorder.status(SCOPE)["pending_events"] == 0
    assert len(log.read(SCOPE, day)) == 2


def test_old_coverage_churn_is_counted_until_recovery(db_session, monitored):
    at = NOW.timestamp()
    for i, reason in enumerate(["Book reset", "MNQ depth unavailable", "Book reset", None, "Stream silent"]):
        log.writer.submit(SCOPE, log.day_key(at), str(i), "coverage", at+i, dict(reason=reason))
    log.writer.queue.join()
    result = report(db_session, *SCOPE, now=NOW+timedelta(minutes=1))
    assert result["interruptions"] == 2
    assert result["last_event_at"] == at+4 and result["latest_interruption"]["reason"] == "Stream silent"
    assert len(log.read(SCOPE, log.day_key(at))) == 6


@pytest.mark.parametrize("distances,reason", [
    ([6, 4, -6], "left_band"),
    ([6, 0, 3], "wide_spread"), ([6, 4, 1], "Book reset"),
    ([6, 4, 0], "QQQ walls unavailable"), ([6, 0, 2], "level_used"),
])
def test_persistent_skip_reasons_and_scope(db_session, monitored, monkeypatch, distances, reason):
    detector, step, wakes, run, config = monitored
    if reason == "level_used":
        step(0, 8)
        detector.used.add("C:500")
    for i, distance in enumerate(distances):
        if i == 2 and reason == "QQQ walls unavailable":
            from app.services.qqq_collector import collector
            monkeypatch.setattr(collector, "problem", "failed refresh")
        step(.3*(i+1), distance, gap=i == 2 and reason == "Book reset",
             spread=1.5 if reason == "wide_spread" else .5)
    assert detector.signal is None
    assert log.writer.close()
    row, = history(db_session)
    assert row["status"] == "skipped" and row["reason"] == reason
    assert row["approach"]["setup"]["touch"] is None
    assert row["approach"]["params"]["initial_stop_points"] == 24
    assert row["approach"]["contract"] == CONTRACT_ID
    assert not history(db_session, USER_A, 9001, 41)
    assert not history(db_session, USER_A, 9002, 40)
    assert not history(db_session, "00000000-0000-0000-0000-000000000099", 9001, 40)
    assert not history(db_session, now=NOW+timedelta(days=1))


def test_reservation_is_observation_only_and_tracks_executable_prices(db_session, monitored):
    detector, step, wakes, run, config = monitored
    for i, offset in enumerate([7, 0, 2, 2, 7, 0, 2, 2, 39, 38]):
        if i == 3:
            fill = NOW + timedelta(seconds=.8)
            assert wall.checkpoint(run, config, lambda: wakes.append(True), fill, {"C:500": fill.timestamp()}) is None
        step(i*.3, offset, weight=0 if i == 2 else 1)
    assert wakes == [True] and detector.used == {"C:500"} and not detector.signal
    assert detector.until == fill.timestamp()+126
    reserved, first = history(db_session)
    assert first["decision"]["reason"] == "confirmed" and reserved["reason"] == "reservation"
    assert first["decision"]["quote"]["imbalance"] == 0
    assert first["touch"]["setup"]["touch"] == NOW.timestamp()+.3
    for row in (first, reserved):
        sim = row["simulation"]
        assert sim["reason"] == "target" and sim["entry"] == 20002.5 and sim["exit"] == 20037.5
        assert sim["net"] == 68.78 and sim["mfe"] == 36.25
        assert "actual" not in row
    assert first["simulation"]["mae"] == -2.75
    assert reserved["simulation"]["mae"] == -.75


def test_wait_expiry_finishes_only_the_observed_approach(db_session, monitored):
    detector, step, wakes, _, _ = monitored
    detector.day = NOW.astimezone(wall.TRADING_TZ).date().isoformat()
    detector.until = NOW.timestamp()+.9
    for i, offset in enumerate([7, 4, 0, 1, 2, 2, 39, 39]):
        step(i*.3, offset)
    row, = history(db_session)
    assert row["approach"]["reserved"] and row["reason"] == "reservation"
    assert row["simulation"]["reason"] == "target"
    assert detector.review.previous is detector.review.setup is None
    assert not wakes and not detector.signal and not detector.used
    assert detector.until == NOW.timestamp()+.9
    # A distinct subsequent approach remains eligible for the first trade.
    step(2.4, 0)
    step(2.7, 2)
    assert wakes == [True] and detector.signal and not detector.used
    assert len(history(db_session)) == 2


def test_first_recheck_measured_separately_from_route_and_expiry(db_session, monitored):
    detector, step, _, run, config = monitored
    for i, distance in enumerate([7, 0, 2]):
        step(i*.3, distance)
    ticket = wall.checkpoint(run, config, lambda: None, NOW+timedelta(seconds=.65), {})
    wall.release(ticket)
    step(.9, 1)
    check = wall.snapshot(USER_A, 9001, CONTRACT_ID, now=NOW+timedelta(seconds=1))
    detector.review.recheck(ticket[1], check, {"checkpoint": 1., "reservation_commit": 1.11,
                                             "positions_before": 1.16})
    route(ticket, "expired_before_evaluation")
    row, = history(db_session)
    assert row["recheck"]["confirmation_ms"] == 400
    assert row["recheck"]["after_checkpoint_ms"] == {"reservation_commit": 110, "positions_before": 50}
    assert row["recheck"]["ready"] is False
    assert row["expiry"]["at"] < row["recheck"]["at"]
    assert row["routing"]["reason"] == "expired_before_evaluation"


@pytest.mark.parametrize("reason", ["expired_before_evaluation", "risk_blocked", "rejected"])
def test_unfilled_signal_cannot_repeat_or_reserve_the_next_setup(db_session, monitored, reason):
    detector, step, wakes, run, config = monitored
    for i, distance in enumerate([7, 0, 2]):
        step(i*.3, distance)
    def checkpoint(seconds):
        ticket = wall.checkpoint(run, config, lambda: wakes.append(True), NOW+timedelta(seconds=seconds), {})
        wall.release(ticket)
        return ticket
    first = checkpoint(.7)
    route(first, reason)
    assert checkpoint(.8) is None
    for i, distance in enumerate([1, 0, 2]):
        step(.9+i*.3, distance)
    assert not detector.signal and not detector.until and wakes == [True]
    for i, distance in enumerate([7, 0, 2]):
        step(1.8+i*.3, distance)
    second = checkpoint(2.5)
    assert first[1]["episode_at"] != second[1]["episode_at"]
    assert detector.released is second[1] and not detector.until
    assert wakes == [True, True]
    after, before = history(db_session)
    assert before["routing"]["reason"] == reason
    assert after["decision"]["reason"] == "confirmed" and not after["approach"]["reserved"]


def test_routing_reason_and_interrupted_outcome(db_session, monitored):
    _, step, _, run, config = monitored
    for i, offset in enumerate([7, 0, 2]):
        step(i*.3, offset)
    ticket = wall.checkpoint(run, config, lambda: None, NOW+timedelta(seconds=1), {})
    wall.release(ticket)
    route(ticket, "risk_blocked", codes=["proposed_stop_risk_exceeds_daily_loss_budget"], decision_id=81)
    route(ticket, "second_call")
    step(.9, 1)
    step(4, 40)
    row, = history(db_session)
    assert row["reason"] == "proposed_stop_risk_exceeds_daily_loss_budget"
    assert row["routing"]["decision_id"] == 81
    assert row["simulation"]["status"] == "book_gap" and "net" not in row["simulation"]


def test_verified_trade_supersedes_simulation_and_acceptance_is_not_a_fill(db_session, monitored):
    detector, step, _, run, config = monitored
    for i, offset in enumerate([7, 0, 2]):
        step(i*.3, offset)
    signal = detector.signal.copy()
    for i, offset in enumerate([2, -26, -27]):
        step(.9+i*.3, offset)
    request = {"entryEvidence": {"signal": signal}, "strategySnapshot": {"rules": {"entry": PARAMS}},
               "timeExit": {"runner": {}}}
    attempt = BotOrderAttempt(user_id=USER_A, account_id=9001, bot_config_id=40, bot_run_id=1,
        execution_mode="live", size=1, contract_id=CONTRACT_ID, status="submitted",
        created_at=NOW, raw_request=request, side="BUY")
    db_session.add(attempt)
    db_session.commit()
    row, = history(db_session)
    assert row["status"] == "unresolved" and row["actual"]["status"] == "submitted"
    assert not wall.filled_levels(db_session, run, NOW)
    assert row["simulation"]["net"] < 0 and "net_pnl_usd" not in row["actual"]
    filled = dict(stats_status="complete", entry_at=NOW.isoformat(), entry_price=20000., exit_price=20036.,
                  exit_reason="take_profit", net_pnl_usd=70.78, fees_usd=1.22)
    attempt.raw_request = {**request, "timeExit": {"runner": filled}}
    db_session.commit()
    row, = history(db_session)
    assert row["status"] == "closed" and row["reason"] == "take_profit"
    assert row["actual"]["net_pnl_usd"] == 70.78
    assert wall.filled_levels(db_session, run, NOW) == {"C:500": NOW.timestamp()}
    assert row["simulation"]["net"] < 0
    attempt.bot_run_id = 999
    db_session.commit()
    rows = history(db_session)
    assert any(r.get("missing_approach") and r.get("actual") for r in rows)


def test_filled_walls_are_scoped_to_bot_and_eastern_day_across_runs(db_session):
    run = fake_run()

    def order(strike, side="C", *, filled=True, revision=wall.REVISION, **changes):
        setup = dict(side=side, strike=strike)
        request = {"entryEvidence": {"signal": {"reclaim": setup}},
                   "strategySnapshot": {"rules": {"entry": {"revision": revision}}},
                   "timeExit": {"runner": {"entry_at": NOW.isoformat()} if filled else {}}}
        values = dict(user_id=USER_A, account_id=9001, bot_config_id=40, bot_run_id=99,
                      execution_mode="live", size=1, contract_id=CONTRACT_ID, status="submitted",
                      created_at=NOW, raw_request=request, side="BUY")
        db_session.add(BotOrderAttempt(**{**values, **changes}))

    order(500, contract_id="CON.F.US.MNQ.H27")
    order(500, "P", status="cancelled")
    order(501, created_at=NOW.replace(hour=4, minute=59))
    order(502, user_id="00000000-0000-0000-0000-000000000099")
    order(503, account_id=9002)
    order(504, bot_config_id=41)
    order(505, execution_mode="dry_run")
    order(506, revision="dom_contrarian_v1")
    for strike, status in enumerate(("submitted", "cancelled", "pending", "submission_unknown",
                                     "blocked", "rejected", "error"), 510):
        order(strike, status=status, filled=False)
    db_session.commit()
    assert wall.filled_levels(db_session, run, NOW) == {"C:500": NOW.timestamp(), "P:500": NOW.timestamp()}
    assert not wall.filled_levels(db_session, run, NOW+timedelta(days=1))
    order(520, side=None)
    db_session.commit()
    with pytest.raises(ValueError, match="Cannot identify"):
        wall.filled_levels(db_session, run, NOW)


def test_short_stop_and_session_cutoff_simulation():
    q = dict(bid=20000, ask=20000.5)
    path = dict(direction=-1, stop=24, target=36, start=0, session_cutoff=1800)
    assert sample(path, .2, q) is None and "entry" not in path
    assert sample(path, .25, q) is None and path["entry"] == 19999.75
    early = path.copy()
    assert sample(early, 1, dict(bid=20024, ask=20024.25)) is None
    assert sample(early, 1.25, dict(bid=20024, ask=20024.25)) == "complete"
    assert early["reason"] == "stop" and early["net"] == -50.72
    assert sample(path, 120, q) is None and "trigger" not in path
    assert sample(path, 120.25, q) is None and "trigger" not in path
    assert sample(path, 600, q) is None and "trigger" not in path
    assert sample(path, 1800, q) is None and path["reason"] == "session_cutoff"
    assert sample(path, 1800.25, q) == "complete" and path["net"] == -3.22


def test_recovery_can_reach_target_after_wait_expires(db_session, monitored, monkeypatch):
    _, step, _, _, _ = monitored
    for i, offset in enumerate([7, 0, 2, 2]):
        step(i*.3, offset, weight=0)
    for i in range(1, 151):
        if i % 10 == 0:
            publish(monkeypatch, NOW+timedelta(seconds=i))
        step(i+.25, 2)
    pending, = history(db_session)
    assert pending["simulation"]["status"] == "pending"
    assert pending["decision"]["session_cutoff"] == NOW.replace(hour=19, minute=30).timestamp()
    step(150.6, 39)
    step(150.9, 39)
    completed, = history(db_session)
    sim = completed["simulation"]
    assert sim["status"] == "complete" and sim["reason"] == "target"
    assert sim["exit_at"] - sim["entry_at"] > 126 and "hold_seconds" not in sim


def test_storage_failure_is_visible_and_does_not_change_signal(monitored, monkeypatch):
    detector, step, wakes, _, _ = monitored
    log.writer.queue.join()
    monkeypatch.setattr(log, "FLOOR", 10**30)
    for i, offset in enumerate([7, 0, 2]):
        step(i*.3, offset)
    assert detector.signal and wakes == [True]
    assert log.writer.close()
    status = log.writer.status(SCOPE)
    assert status["dropped"] >= 1 and status["error"] == "OSError"


def test_worker_records_pre_evaluation_block_without_an_order(db_session, monitored, monkeypatch):
    from sqlalchemy.orm import sessionmaker
    from test_bot_worker import _runtime
    from test_topbot_dom import _arm_dom
    armed, client, _, _ = _arm_dom(db_session, monkeypatch)
    armed.config.strategy_params = PARAMS.copy()
    db_session.commit()
    stream = feed.streams[str(USER_A), CONTRACT_ID]
    stream["reclaims"].clear()
    runtime = _runtime(sessionmaker(bind=db_session.get_bind()), owner=client)
    def cycle(at):
        return runtime._process_run(run_id=armed.run.id, now=at, startup_recovery=False,
            blocked_accounts={(str(USER_A), 9001)}, probe_provider=False, probed_users=set())
    cycle(NOW)
    detector = stream["reclaims"][9001]
    for i, price in enumerate([7, 0, 2]):
        tick(detector, stream["state"], NOW+timedelta(seconds=.3*i), price)
    assert detector.signal
    assert not cycle(NOW+timedelta(seconds=1))["evaluated"]
    wall.finish_reviews()
    item, = history(db_session, USER_A, 9001, armed.config.id)
    assert item["status"] == "skipped" and item["reason"] == "position_or_reconciliation_pending"
    assert item["simulation"]["status"] == "worker_shutdown"
    assert not client.place_order_calls


def test_timeout_and_partial_approach_survive_a_worker_shutdown(db_session, monitored, monkeypatch):
    detector, step, _, _, _ = monitored
    step(0, 7)
    step(.5, 3)
    for i in range(1, 32):
        if i % 10 == 0:
            publish(monkeypatch, NOW+timedelta(seconds=i))
        step(i, 0)
    step(31.5, -7)
    step(32, -4)
    wall.finish_reviews()
    assert detector.review is None
    stopped, timed = history(db_session)
    assert timed["reason"] == "timeout" and stopped["reason"] == "worker_shutdown"
    assert "simulation" not in timed and "simulation" not in stopped


def test_idle_statistics_keep_real_worker_capture_and_drops_visible(db_session, monitored, monkeypatch):
    from app.services import topbot, topbot_runner
    detector, step, _, _, config = monitored
    monkeypatch.setattr(topbot, "monitored_topbot", lambda *a, **k: config)
    book = feed.streams[str(USER_A), CONTRACT_ID]["state"]
    status = dict(state="recording", durable_events=20, dropped_events=0)
    book.capture = SimpleNamespace(status=lambda: status.copy())
    book.evidence = dict(capture_id="a"*32, event_index=20)
    step(0, 8)
    for durable, dropped in [(20, 0), (45, 0), (60, 1)]:
        status.update(durable_events=durable, dropped_events=dropped)
        depth = topbot_runner.statistics(db_session, user_id=USER_A, account_id=9001)["depth"]
        assert not depth["ready"] and not detector.signal
        assert depth["evidence"]["capture_id"] == "a"*32
        assert depth["evidence"]["recording"] == status
    book.capture = None
    assert wall.snapshot(USER_A, 9001, CONTRACT_ID)["evidence"]["recording"]["state"] == "unavailable"
    assert "evidence" not in wall.snapshot(USER_A, 9002, CONTRACT_ID)
