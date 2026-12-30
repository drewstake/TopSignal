"""Run the real disarm, release claim, start and session binding with a fake broker."""
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

from test_practice_session import fixture, schedule, OWNER, ROW, END, NOW, request
from app import main, bot_worker
from app.models import BotConfig, BotRun, BotOrderAttempt, BotRuntimeLease
from app.services import bot_service, practice_session as session, practice_deployment as deploy
from app.services.trading_day import trading_day_key

NONCE = "d" * 32


def switch(s, monkeypatch, *, today=False, when=None, active=None):
    if active:
        run = active
        ends = session.status(s.db, s.config)["session_ends"]
    elif today:
        s.clock.now = NOW
        main.review_account_topbot(101, request(), s.db)
        run = s.start(schedule_version=None)
        ends = (END,)
    else:
        s.approve()
        run = s.start()
        ends = s.dates
    s.clock.now = when or s.clock.now
    c = s.config
    root = s.pin.parent
    receipt = dict(name=ROW["name"], run_id=run.id, account_id=101, config_id=c.id, release="ship-test",
                   scheduled=not today,
                   ends=[end.isoformat() for end in ends], captured=s.clock.now.isoformat(),
                   tick=s.clock.now.timestamp(), settings={i.name: str(getattr(c, i.name))
                   for i in BotConfig.__table__.columns if i.name not in {"enabled", "updated_at"}})
    # The new process has no review, even if the exact same run was scheduled.
    monkeypatch.setattr(session, "_review", None)
    monkeypatch.setattr(session, "_version", "b" * 32)
    s.clock.now += timedelta(seconds=30)
    stopped = bot_worker._disarm_recovered_live_runs(s.db, now=s.clock.now)
    s.db.commit()
    assert stopped and not c.enabled and run.stop_reason == "worker_restart_requires_rearm"
    s.clock.now += timedelta(seconds=55)
    runtime = Mock(deployment_stop=stopped, owner_id="new-worker")
    BotRuntimeLease.__table__.create(s.db.get_bind(), checkfirst=True)
    s.db.merge(BotRuntimeLease(lease_name=bot_worker._LEASE_NAME, owner_id=runtime.owner_id, acquired_at=stopped[2],
                               heartbeat_at=s.clock.now, expires_at=s.clock.now + timedelta(seconds=20)))
    s.db.commit()
    runtime._shutdown_requested.is_set.return_value = runtime._lease_lost.is_set.return_value = False
    runtime.snapshot.return_value.owns_lease = True
    monkeypatch.setattr(main, "_bot_worker_runtime", runtime)
    monkeypatch.setattr(main, "_validate_bot_start_admission", Mock())
    monkeypatch.setattr(deploy, "resolve_topbot_contract", Mock(return_value=c.contract_id))
    monkeypatch.setattr(bot_service, "_fetch_account_daily_pnl", Mock(return_value=(0, 0, None)))
    monkeypatch.setattr(bot_service, "evaluate_bot_config", lambda db, **kw: SimpleNamespace(run=kw["run"]))
    guard = dict(trigger=None, trading_day=trading_day_key(s.clock.now), error=None, has_open_position=False)
    monkeypatch.setattr(deploy.profit, "poll", Mock(return_value=guard))
    monkeypatch.setattr(deploy.profit, "read", Mock(return_value=guard))
    monkeypatch.setattr(deploy, "__file__", str(root / "releases/ship-test/backend/app/services/practice_deployment.py"))
    path = root / f"practice-deployment-{NONCE}.json"
    path.write_text(json.dumps(receipt))
    return SimpleNamespace(path=path, runtime=runtime, guard=guard, receipt=receipt,
                           resume=lambda: main.resume_practice_deployment({"nonce": NONCE}, s.db))


@pytest.mark.parametrize("today,used", [(True, 0), (False, 0), (False, 1), (False, 4)])
def test_transfer_only_unexpired_dates_and_require_fresh_open(schedule, monkeypatch, today, used):
    s = schedule
    when = NOW if today else s.dates[used] - timedelta(hours=3)
    handoff = switch(s, monkeypatch, today=today, when=when)
    assert handoff.resume() == {"previous_id": 1, "run_id": 2, "status": "running"}
    new = s.db.get(BotRun, 2)
    assert new.raw_state["deployment_from_run"] == 1 and new.raw_state["practice_schedule"]
    assert s.db.get(BotRun, 1).status == "stopped"
    dates = (END,) if today else s.dates[used:]
    assert session.status(s.db, s.config)["session_ends"] == dates
    assert session.schedule_state(new, s.config) == "verify"
    assert not session.active_name(OWNER, 101, 11)
    session.verify_open(s.db, new, s.config, [ROW], s.clock.now.timestamp())
    assert session.reviewed_until(s.config) == dates[0]
    s.clock.now = dates[-1]
    assert session.schedule_state(new, s.config) == "expired"
    assert not session.active_name(OWNER, 101, 11)
    with pytest.raises(HTTPException):
        handoff.resume()
    assert s.db.query(BotRun).count() == 2 and not s.db.query(BotOrderAttempt).count()


def test_weekend_preserves_only_original_next_sessions(schedule, monkeypatch):
    s = schedule
    handoff = switch(s, monkeypatch, when=NOW.replace(year=2027, month=1, day=2))
    handoff.resume()
    assert session.schedule_state(s.db.get(BotRun, 2), s.config) == "waiting"
    assert session.status(s.db, s.config)["session_ends"] == s.dates[3:]
    assert not session.active_name(OWNER, 101, 11)


def test_repeated_switch_at_cutoff_keeps_only_the_original_remainder(schedule, monkeypatch):
    s = schedule
    switch(s, monkeypatch, when=s.dates[1] - timedelta(hours=1)).resume()
    run = s.db.get(BotRun, 2)
    assert session.status(s.db, s.config)["session_ends"] == s.dates[1:]
    session.verify_open(s.db, run, s.config, [ROW], s.clock.now.timestamp())
    handoff = switch(s, monkeypatch, active=run, when=s.dates[1] - timedelta(seconds=150))
    assert handoff.resume() == {"previous_id": 2, "run_id": 3, "status": "running"}
    assert session.status(s.db, s.config)["session_ends"] == s.dates[2:]
    assert session.schedule_state(s.db.get(BotRun, 3), s.config) == "waiting"
    assert not session.active_name(OWNER, 101, 11)


def test_today_only_cannot_become_a_multi_day_approval(schedule, monkeypatch):
    handoff = switch(schedule, monkeypatch, today=True)
    handoff.receipt["ends"].append(schedule.dates[0].isoformat())
    handoff.path.write_text(json.dumps(handoff.receipt))
    with pytest.raises(HTTPException):
        handoff.resume()
    assert not schedule.config.enabled and session._review is None


def test_early_close_and_buffer_never_extend_dates(schedule):
    short = END.replace(day=24, hour=18, minute=0)
    assert deploy.remaining(schedule.config, (short, END), short - timedelta(seconds=126)) == (short, END)
    assert deploy.remaining(schedule.config, (short, END), short - timedelta(seconds=125)) == (END,)
    with pytest.raises(ValueError):
        deploy.remaining(schedule.config, (short,), short - timedelta(seconds=125))


@pytest.mark.parametrize("fault", [
    "manual_stop", "changed_version", "operator_stop", "worker_restart", "lease", "expired",
    "pin", "stale", "position", "order", "copier", "funded", "daily_loss", "daily_profit",
    "trade_cap", "unavailable", "delivery", "size", "bracket", "opt_out", "wrong_account",
    "wrong_release", "different_run", "extra_date", "changed_cutoff", "missing_file", "stop_during_read",
    "latch", "pending_exit", "clock", "failed_admission", "other_worker", "lease_expired",
])
def test_deployment_mismatch_leaves_stopped(schedule, monkeypatch, fault):
    s = schedule
    handoff = switch(s, monkeypatch)
    if fault == "manual_stop":
        bot_service.stop_latest_bot_run(s.db, user_id=OWNER, bot_config_id=11)
    if fault == "changed_version":
        monkeypatch.setattr(session, "_version", "c" * 32)
    if fault == "operator_stop":
        (s.pin.parent / "runtime").mkdir(exist_ok=True)
        (s.pin.parent / "runtime/STOP").touch()
    if fault == "worker_restart":
        handoff.runtime.deployment_stop = bot_worker._disarm_recovered_live_runs(s.db, now=s.clock.now)
    if fault == "lease":
        handoff.runtime.snapshot.return_value.owns_lease = False
    if fault == "other_worker":
        handoff.runtime.owner_id = "changed"
    if fault == "lease_expired":
        s.clock.now += timedelta(seconds=21)
    if fault == "expired":
        handoff.receipt["ends"] = [END.isoformat()]
    if fault == "pin":
        s.pin.unlink()
    if fault == "stale":
        s.clock.now += timedelta(minutes=5)
    if fault == "clock":
        handoff.receipt["tick"] += 30
    if fault == "position":
        s.client.search_open_positions.return_value = [{"size": 1}]
    if fault == "order":
        s.client.search_open_orders.return_value = [{"id": 1}]
    if fault in ("copier", "funded"):
        s.client.list_accounts.return_value = [dict(ROW, **({"copyRole": "leader"} if fault == "copier"
                                                             else {"simulated": False}))]
    if fault in ("daily_loss", "daily_profit"):
        handoff.guard["trigger"] = fault
    if fault == "trade_cap":
        bot_service._fetch_account_daily_pnl.return_value = (0, 99, None)
    if fault == "unavailable":
        deploy.profit.poll.side_effect = TimeoutError
    if fault == "delivery":
        deploy.resolve_topbot_contract.return_value = "CON.F.US.MNQ.M27"
    if fault == "size":
        s.config.order_size = 2
    if fault == "bracket":
        s.config.strategy_params = dict(s.config.strategy_params, initial_stop_points=99)
    if fault == "opt_out":
        s.config.strategy_params = dict(s.config.strategy_params, practice_auto_resume=False)
    if fault == "wrong_account":
        handoff.receipt["account_id"] = 102
    if fault == "wrong_release":
        handoff.receipt["release"] = "ship-wrong"
    if fault == "different_run":
        handoff.receipt["run_id"] += 1
    if fault == "extra_date":
        handoff.receipt["ends"].append((s.dates[-1] + timedelta(days=1)).isoformat())
    if fault == "changed_cutoff":
        handoff.receipt["ends"][0] = (s.dates[0] + timedelta(minutes=1)).isoformat()
    if fault == "stop_during_read":
        def stop(**kwargs):
            bot_service.stop_latest_bot_run(s.db, user_id=OWNER, bot_config_id=11)
            s.db.commit()
            return []
        s.client.search_open_orders.side_effect = stop
    if fault == "latch":
        monkeypatch.setattr(bot_service, "_require_account_emergency_latch_clear",
                            Mock(side_effect=bot_service.AccountEmergencyLatchActiveError(action_id=9, status="pending")))
    if fault == "pending_exit":
        monkeypatch.setattr(deploy, "pending_exits", Mock())
    if fault == "failed_admission":
        main._validate_bot_start_admission.side_effect = HTTPException(503)
    handoff.path.write_text(json.dumps(handoff.receipt))
    if fault == "missing_file":
        handoff.path.unlink()
    s.db.commit()
    with pytest.raises(HTTPException):
        handoff.resume()
    assert not s.config.enabled and session._review is None
    assert s.db.query(BotRun).count() == 1 and not s.db.query(BotOrderAttempt).count()
