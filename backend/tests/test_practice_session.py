"""Offline host, fake ProjectX account search and an in-memory execution database."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app import auth, bot_worker, main
from app.bot_schemas import PracticeReviewIn
from app.db import Base
from app.models import Account, AccountEmergencyAction, BotConfig, BotDecision, BotOrderAttempt, BotRun
from app.services import bot_service, practice_accounts as practice, practice_session as session

OWNER = "00000000-0000-0000-0000-000000000001"
NAME = "PRAC-V2-123-456"
NOW = datetime(2026, 12, 28, 15, tzinfo=timezone.utc)
END = NOW.replace(hour=19, minute=30)
CLOSE = NOW.replace(hour=21, minute=7)
ROW = dict(id=101, name=NAME, simulated=True, is_visible=True, can_trade=True, status="ACTIVE")


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    token = auth.bind_authenticated_user(auth.AuthenticatedUser(OWNER, None, {"amr": ["trusted_device"]}))
    monkeypatch.setattr(session, "_review", None)
    monkeypatch.setattr(session, "_version", "a" * 32)
    monkeypatch.setattr(session, "_now", lambda: NOW)
    monkeypatch.setattr(session.socket, "gethostname", lambda: "Example")
    monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", str(tmp_path / "runtime/depth-recorder/status.json"))
    monkeypatch.setenv("TOPSIGNAL_EXECUTION_STORAGE", "local_postgres")
    monkeypatch.setenv("TOPSIGNAL_LOCAL_AUTH_MODE", "trusted_device")
    monkeypatch.delenv(practice.SETTING, raising=False)
    pin = tmp_path / "practice-scope.sha256"
    pin.write_bytes(sha256(json.dumps([OWNER, 101, NAME, "example", 11], separators=(",", ":")).encode()).hexdigest().encode())
    audit = Mock()
    monkeypatch.setattr(session.topbot_audit, "record", audit)
    client = Mock(spec=["list_accounts", "search_open_orders", "search_open_positions"])
    client.list_accounts.return_value = [ROW]
    client.search_open_orders.return_value = []
    client.search_open_positions.return_value = []

    def client_factory(db, *, user_id):
        assert user_id == OWNER
        db.rollback()
        return client

    monkeypatch.setattr(main, "_projectx_client_for_user_without_open_transaction", client_factory)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in (
        Account, AccountEmergencyAction, BotRun, BotConfig, BotOrderAttempt, BotDecision)])
    try:
        with Session(engine) as db:
            db.add(Account(user_id=OWNER, provider="projectx", external_id="101", provider_simulated=True,
                           name=NAME, can_trade=True, is_visible=True))
            db.add(BotConfig(id=11, user_id=OWNER, account_id=101, name="Example", execution_mode="live",
                             strategy_type="topbot_adaptive", strategy_params={"revision": "qqq_wall_reclaim_v2"},
                             contract_id="CON.F.US.MNQ.H27", symbol="MNQ", trading_end_time="14:30"))
            db.commit()
            yield db, client, pin, audit
    finally:
        auth.reset_authenticated_user(token)
        engine.dispose()


def request(**changes):
    fields = dict(config_id=11, version=session._version, action="approve", expires_at=END,
                  confirmed_practice_owner=True, confirmed_direct_device=True, confirmed_no_copier=True)
    return PracticeReviewIn(**{**fields, **changes})


def test_schedule_offers_only_remaining_exchange_sessions(fixture):
    db, client, _, _ = fixture
    config = db.get(BotConfig, 11)
    assert session._sessions(config, END - timedelta(seconds=126))[0] == END
    assert session._sessions(config, END - timedelta(seconds=125)) == (
        END.replace(day=29), END.replace(day=30), END.replace(day=31),
        END.replace(year=2027, month=1, day=4), END.replace(year=2027, month=1, day=5))
    assert session._sessions(config, NOW.replace(day=24))[:2] == (END.replace(day=24, hour=18, minute=0), END)
    assert session._sessions(config, NOW.replace(day=25))[0] == END
    assert session._sessions(config, NOW.replace(month=3, day=6))[:2] == (
        END.replace(month=3, day=6), END.replace(month=3, day=9, hour=18))
    config.trading_end_time = "13:15"
    assert session._sessions(config, NOW)[0] == END.replace(hour=18, minute=15)
    config.trading_start_time = "00:00"
    assert not session._sessions(config, NOW)
    client.list_accounts.assert_not_called()


def test_only_the_current_pinned_wall_review_can_save_a_later_position_cutoff(fixture, monkeypatch):
    from app.services.topbot_runner import runner_plan
    db, _, _, _ = fixture
    config = db.get(BotConfig, 11)

    def plan(at=NOW):
        return runner_plan(at, exit_mode="fixed", params=config.strategy_params, config=config)

    assert "session_cutoff" not in plan()
    main.review_account_topbot(101, request(), db)
    approved = plan()
    assert approved["runner"]["cutoff_policy"] == "protected_1607_et"
    assert datetime.fromisoformat(approved["deadline"]) == END
    assert datetime.fromisoformat(approved["session_cutoff"]) == CLOSE
    assert "session_cutoff" not in plan(END - timedelta(seconds=125))
    assert "session_cutoff" not in runner_plan(NOW, exit_mode="fixed", params=config.strategy_params)
    config.account_id = 102
    assert "session_cutoff" not in plan()
    config.account_id = 101
    monkeypatch.setattr(session, "_now", lambda: END)
    assert "session_cutoff" not in plan()
    assert not session.active_name(OWNER, 101, 11)


def test_practice_review_cannot_use_the_protected_position_deadline_for_entries(fixture, monkeypatch):
    from app.services.topbot_runner import runner_plan
    from app.services.topbot_study_report import exit_settings
    db, client, _, _ = fixture
    config = db.get(BotConfig, 11)
    config.strategy_params = {**config.strategy_params, "exit_mode": "fixed"}
    db.commit()
    now = END - timedelta(minutes=5)
    monkeypatch.setattr(session, "_now", lambda: now)
    status = session.status(db, config)
    assert status["expires_at"] == END and not status["approved"] and "extended_expires_at" not in status
    for invalid in (CLOSE, END + timedelta(seconds=1), CLOSE.replace(minute=0), CLOSE - timedelta(minutes=1)):
        with pytest.raises(HTTPException):
            main.review_account_topbot(101, request(expires_at=invalid), db)
    client.list_accounts.assert_not_called()
    main.review_account_topbot(101, request(), db)
    assert session.reviewed_until(config) == END and not config.enabled
    assert config.trading_end_time == "14:30"
    order = runner_plan(now, exit_mode="fixed", params=config.strategy_params, config=config)
    assert order["deadline"] == order["reviewed_entry_cutoff"] == END.isoformat()
    assert order["session_cutoff"] == CLOSE.isoformat()
    settings = exit_settings(db, OWNER, 101, [], now=now)["future_entries"]
    assert settings["trading_end_time"] == "14:30"
    assert settings["reviewed_entry_cutoff"] == END.isoformat()
    assert settings["protected_position_cutoff"] == CLOSE.isoformat()
    monkeypatch.setattr(session, "_now", lambda: END)
    assert not session.reviewed_until(config)
    assert session.status(db, config)["expires_at"] is None


@pytest.mark.parametrize("at", [END - timedelta(seconds=125), END, END + timedelta(minutes=30)])
def test_late_review_fails_before_provider_read_even_with_later_config(fixture, monkeypatch, at):
    db, client, _, _ = fixture
    config = db.get(BotConfig, 11)
    config.trading_end_time = "16:00"
    db.commit()
    monkeypatch.setattr(session, "_now", lambda: at)
    assert session.status(db, config)["expires_at"] is None
    for expiry in (END, CLOSE):
        with pytest.raises(HTTPException):
            main.review_account_topbot(101, request(expires_at=expiry), db)
    client.list_accounts.assert_not_called()
    assert session._review is None


def test_review_cannot_cross_last_entry_during_provider_read(fixture, monkeypatch):
    db, client, _, _ = fixture
    monkeypatch.setattr(session, "_now", lambda: END - timedelta(seconds=127))

    def delayed(**kwargs):
        monkeypatch.setattr(session, "_now", lambda: END - timedelta(seconds=125))
        return [ROW]

    client.list_accounts.side_effect = delayed
    with pytest.raises(HTTPException):
        main.review_account_topbot(101, request(), db)
    assert session._review is None and client.list_accounts.call_count == 1


def test_approval_requires_separate_start_and_never_grants_manual_or_restart_access(fixture):
    db, client, pin, audit = fixture
    config = db.get(BotConfig, 11)
    assert session.status(db, config) == dict(approved=False, expires_at=END,
                                             provider_name=NAME, version="a"*32,
                                             session_ends=session._sessions(config, NOW), session_verified=False)
    assert not practice.reviewed_name(OWNER, 101, config_id=11)
    client.list_accounts.assert_not_called()
    payload = request()
    assert main.review_account_topbot(101, payload, db)["approved"]
    assert not config.enabled and not db.query(BotRun).count() and not db.query(BotOrderAttempt).count()
    assert audit.call_args.args[2] == "practice_review_confirmed"
    client.list_accounts.assert_called_once_with(only_active_accounts=False)
    assert session.status(db, config)["approved"]
    for owner, account, bot in [(OWNER, 101, None), (OWNER, 101, 12), ("other", 101, 11), (OWNER, 102, 11)]:
        with pytest.raises(ValueError, match="Practice entry blocked"):
            practice.probe(client, owner, account, config_id=bot)
    client.list_accounts.assert_called_once()
    proof = practice.probe(client, OWNER, 101, config_id=11)
    assert proof.current(OWNER, 101)
    with pytest.raises(ValueError):
        practice.verify(OWNER, 101, [dict(ROW, is_visible=None)], practice.monotonic(), config_id=11)
    with pytest.raises(ValueError):
        practice.verify(OWNER, 101, [ROW], practice.monotonic() - 11, config_id=11)
    with pytest.raises(HTTPException):
        main.review_account_topbot(101, payload, db)
    revoke = PracticeReviewIn(action="revoke", config_id=11, version=session._version)
    assert not main.review_account_topbot(101, revoke, db)["approved"]
    assert not proof.current(OWNER, 101)
    with pytest.raises(HTTPException):
        main.review_account_topbot(101, payload, db)
    assert client.list_accounts.call_count == 2
    assert audit.call_args.args[2] == "practice_review_revoked"


def test_interactive_review_reaches_start_and_refreshes_provider(fixture, monkeypatch):
    db, client, pin, audit = fixture
    from app.services import topbot_mathematical
    monkeypatch.setattr(topbot_mathematical, "require_live_worker", lambda: None)
    monkeypatch.setattr(bot_service, "effective_dry_run", lambda **kw: False)
    monkeypatch.setattr(bot_service, "evaluate_bot_config", lambda db, **kw: kw["run"])

    def start():
        return bot_service.start_bot_run(db, user_id=OWNER, bot_config_id=11, client=client, dry_run=False,
                                         continuous=True, confirm_live_order_routing=True)
    with pytest.raises(ValueError, match="Practice entry blocked"):
        start()
    main.review_account_topbot(101, request(), db)
    client.list_accounts.return_value = [dict(ROW, isCopyFollower=True)]
    with pytest.raises(ValueError, match="Practice entry blocked"):
        start()
    client.list_accounts.return_value = [ROW]
    assert start().status == "running"
    assert client.list_accounts.call_count == 3
    assert session.status(db, db.get(BotConfig, 11)) is None
    with pytest.raises(HTTPException):
        main.review_account_topbot(101, request(), db)


@pytest.mark.parametrize("extra", [
    {"confirmed_practice_owner": False}, {"confirmed_direct_device": 1}, {"confirmed_no_copier": False},
    {"owner": OWNER}, {"host": "example"}, {"expires_at": NOW.replace(tzinfo=None)}, {"config_id": True},
])
def test_strict_confirmation(extra):
    with pytest.raises(ValidationError):
        request(**extra)


@pytest.mark.parametrize("accounts", [
    [], [ROW, ROW], [dict(ROW, simulated=False)], [dict(ROW, name="XFA")], [dict(ROW, accountClass="Express")],
    [dict(ROW, is_visible=None)], [dict(ROW, status="INACTIVE")], [dict(ROW, isCopyLeader=True)],
    [dict(ROW, can_trade=False)], [dict(ROW, automation_restricted=True)], [dict(ROW, id=102)],
])
def test_provider_veto(fixture, accounts):
    db, client, pin, audit = fixture
    client.list_accounts.return_value = accounts
    with pytest.raises(HTTPException) as error:
        main.review_account_topbot(101, request(), db)
    assert error.value.status_code == 409
    assert session._review is None
    audit.assert_not_called()


@pytest.mark.parametrize("reason", ["account", "config", "host", "pin", "auth", "owner", "environment", "disabled",
                                   "other_strategy", "enabled", "expired", "later", "holiday", "early", "earlier_limit"])
def test_wrong_scope_or_cutoff_never_calls_projectx(fixture, monkeypatch, reason):
    db, client, pin, audit = fixture
    config = db.get(BotConfig, 11)
    if reason == "pin":
        pin.write_bytes(b"0"*64)
    if reason == "host":
        monkeypatch.setattr(session.socket, "gethostname", lambda: "second")
    if reason == "auth":
        monkeypatch.setitem(auth.get_authenticated_user().claims, "amr", ["password"])
    if reason == "owner":
        config.user_id = "00000000-0000-0000-0000-000000000002"
    if reason == "environment":
        monkeypatch.setenv(practice.SETTING, "[{}]")
    if reason == "disabled":
        monkeypatch.setenv("TOPSIGNAL_EXECUTION_STORAGE", "application")
    if reason == "other_strategy":
        config.strategy_params = {}
    if reason == "enabled":
        config.enabled = True
    if reason == "expired":
        monkeypatch.setattr(session, "_now", lambda: END)
    if reason == "early":
        monkeypatch.setattr(session, "_now", lambda: NOW.replace(day=24))
        assert session.status(db, config)["expires_at"] == NOW.replace(day=24, hour=18)
    if reason == "holiday":
        monkeypatch.setattr(session, "_now", lambda: NOW.replace(day=25))
        assert session.status(db, config)["expires_at"] is None
    if reason == "earlier_limit":
        config.trading_end_time = "13:15"
        assert session.status(db, config)["expires_at"] == END.replace(hour=18, minute=15)
    db.commit()
    with pytest.raises(HTTPException):
        main.review_account_topbot(102 if reason == "account" else 101,
            request(config_id=12 if reason == "config" else 11,
                    expires_at=END+timedelta(days=1) if reason == "later" else END), db)
    client.list_accounts.assert_not_called()
    audit.assert_not_called()


@pytest.mark.parametrize("reason", ["restarted", "expired", "clock_back", "unpin", "env", "deadline"])
def test_entry_rechecks_approval(fixture, monkeypatch, reason):
    db, client, pin, audit = fixture
    main.review_account_topbot(101, request(), db)
    approval = practice.probe(client, OWNER, 101, config_id=11)
    if reason == "restarted":
        monkeypatch.setattr(session, "_review", None)
    if reason == "expired":
        monkeypatch.setattr(session, "_now", lambda: END)
    if reason == "clock_back":
        monkeypatch.setattr(session, "_now", lambda: NOW-timedelta(seconds=1))
    if reason == "deadline":
        monkeypatch.setattr(session, "monotonic", lambda: session._review.deadline)
    if reason == "unpin":
        pin.unlink()
    if reason == "env":
        monkeypatch.setenv(practice.SETTING, "broken")
    assert not approval.current(OWNER, 101)
    assert session.reviewed_until(db.get(BotConfig, 11)) is None


def test_change_during_provider_read_and_failed_audit_deny_review(fixture):
    db, client, pin, audit = fixture

    def race(**kwargs):
        assert not db.in_transaction()
        db.get(BotConfig, 11).enabled = True
        db.commit()
        return [ROW]

    client.list_accounts.side_effect = race
    with pytest.raises(HTTPException):
        main.review_account_topbot(101, request(), db)
    assert session._review is None
    db.get(BotConfig, 11).enabled = False
    db.commit()
    client.list_accounts.side_effect = None
    audit.side_effect = OSError("audit unavailable")
    with pytest.raises(OSError):
        main.review_account_topbot(101, request(), db)
    assert session._review is None


@pytest.fixture
def schedule(fixture, monkeypatch):
    from test_bot_worker import _runtime
    from app.services import topbot_mathematical, topbot_profit_guard, topbot_depth, topbot_reclaim
    db, client, pin, audit = fixture
    clock = SimpleNamespace(now=END + timedelta(hours=3))
    monkeypatch.setattr(session, "_now", lambda: clock.now)
    for module in (session, practice, bot_worker):
        monkeypatch.setattr(module, "monotonic", lambda: clock.now.timestamp())
    monkeypatch.setattr(topbot_mathematical, "require_live_worker", lambda: None)
    monkeypatch.setattr(bot_service, "effective_dry_run", lambda **kw: False)
    monkeypatch.setattr(bot_service, "evaluate_bot_config", lambda db, **kw: kw["run"])
    monkeypatch.setattr(bot_worker, "_background_live_execution_enabled", lambda: True)
    monkeypatch.setattr(bot_worker, "_evaluation_is_due", lambda *a, **kw: True)
    monkeypatch.setattr(topbot_depth.feed, "ensure", Mock())
    monkeypatch.setattr(topbot_reclaim, "snapshot", lambda *a, **kw: {"ready": False})
    monkeypatch.setattr(topbot_profit_guard, "poll", Mock(return_value={"trigger": None}))
    evaluate = Mock(side_effect=lambda db, **kw: SimpleNamespace(run=kw["run"], risk_events=[], status="held"))
    monkeypatch.setattr(bot_worker, "evaluate_bot_config", evaluate)
    from app.services import forward_results, market_archive
    monkeypatch.setattr(market_archive, "prepare_decision", lambda *a: None)
    monkeypatch.setattr(forward_results, "prepare_committed_record", lambda *a: None)
    runtime = _runtime(sessionmaker(bind=db.get_bind()), owner=client)
    monkeypatch.setattr(runtime, "_client_for_user", lambda owner: client)
    config = db.get(BotConfig, 11)
    config.strategy_params = {**config.strategy_params, "practice_auto_resume": True}
    db.commit()
    dates = session.status(db, config)["session_ends"]

    def approve(ends=dates):
        return main.review_account_topbot(101, request(
            session_ends=ends, confirmed_automatic_entries=True, expires_at=ends[-1]), db)

    def start(**kw):
        return bot_service.start_bot_run(db, user_id=OWNER, bot_config_id=11, client=client, dry_run=False,
            continuous=True, confirm_live_order_routing=True, **{"schedule_version": session._version, **kw})

    def cycle(at, *, probe=False, blocked=False):
        clock.now = at
        db.rollback()
        try:
            return runtime._process_run(run_id=1, now=at, startup_recovery=False, probe_provider=probe,
                blocked_accounts={(OWNER, 101)} if blocked else set(), probed_users=set())
        finally:
            db.expire_all()

    return SimpleNamespace(db=db, client=client, config=config, audit=audit, clock=clock, dates=dates,
                           approve=approve, start=start, cycle=cycle, evaluate=evaluate, pin=pin)


def test_explicit_start_then_verify_each_open_and_stop_at_final_cutoff(schedule):
    from app.services.topbot_runner import runner_plan
    s = schedule
    assert s.dates[0] == END + timedelta(days=1)
    assert s.approve(s.dates[:2])["approved"]
    assert not s.config.enabled and not s.db.query(BotRun).count()
    assert not session.active_name(OWNER, 101, 11)
    assert s.start().status == "running"
    assert not session.reviewed_until(s.config)
    assert s.client.list_accounts.call_count == 2
    for end in s.dates[:2]:
        opens = end - timedelta(hours=5)
        assert not s.cycle(opens - timedelta(seconds=1))["evaluated"]
        assert not session.active_name(OWNER, 101, 11)
        assert not s.cycle(opens)["evaluated"]
        assert session.reviewed_until(s.config) == end
        assert session.permits_run(11, 1) and not session.permits_run(11, 2) and not session.permits_run(11, None)
        assert session.status(s.db, s.config)["session_verified"]
        assert not practice.reviewed_name(OWNER, 101)
        assert s.cycle(opens + timedelta(seconds=1))["evaluated"]
        plan = runner_plan(opens, exit_mode="fixed", params=s.config.strategy_params, config=s.config)
        assert datetime.fromisoformat(plan["deadline"]) == end
        assert datetime.fromisoformat(plan["session_cutoff"]) == end.replace(hour=21, minute=7)
        proof = practice.verify(OWNER, 101, [ROW], practice.monotonic(), config_id=11)
        assert proof.current(OWNER, 101)
        assert not s.cycle(end - timedelta(seconds=125))["evaluated"]
        assert not session.reviewed_until(s.config) and not proof.current(OWNER, 101)
        assert not s.cycle(end, blocked=True)["evaluated"]
        assert s.config.enabled is (end == s.dates[0])
    assert s.client.search_open_positions.call_count == s.client.search_open_orders.call_count == 3
    assert s.evaluate.call_count == 2 and s.db.query(BotRun).count() == 1
    assert s.db.get(BotRun, 1).stop_reason == "practice_schedule_expired"
    assert not s.db.query(BotOrderAttempt).count() and session._review is None


def test_no_schedule_by_default_or_implicit_extension(schedule):
    s = schedule
    assert session.status(s.db, s.config)["expires_at"] is None
    with pytest.raises(ValidationError):
        request(session_ends=s.dates, expires_at=s.dates[-1])
    with pytest.raises(ValidationError):
        request(confirmed_automatic_entries=True, session_ends=(*s.dates, s.dates[-1]), expires_at=s.dates[-1])
    for wrong in ((END,), s.dates[1:], (s.dates[0], s.dates[0]), (s.dates[0] + timedelta(seconds=1),),
                  (s.dates[0].replace(hour=21, minute=7),)):
        with pytest.raises(HTTPException):
            s.approve(wrong)
    s.client.list_accounts.assert_not_called()
    stale = session._version
    s.approve()
    for changes in (dict(schedule_version=stale), dict(schedule_version=None)):
        with pytest.raises(ValueError):
            s.start(**changes)
        s.db.rollback()
    assert not s.config.enabled and not s.db.query(BotRun).count()
    assert s.client.list_accounts.call_count == 1
    main.review_account_topbot(101, PracticeReviewIn(config_id=11, action="revoke", version=session._version), s.db)
    assert session._review is None


@pytest.mark.parametrize("fault", ["copy", "funded", "orders", "position", "pin", "settings", "restart",
                                   "manual_stop", "disabled", "latch", "blocked", "expired", "clock"])
def test_scheduled_morning_fails_closed(schedule, monkeypatch, fault):
    s = schedule
    s.approve()
    run = s.start()
    now = s.dates[0] - timedelta(hours=5)
    if fault == "copy":
        s.client.list_accounts.return_value = [dict(ROW, isCopyLeader=True)]
    if fault == "funded":
        s.client.list_accounts.return_value = [dict(ROW, simulated=False)]
    if fault == "orders":
        s.client.search_open_orders.return_value = [{"id": 1}]
    if fault == "position":
        s.client.search_open_positions.return_value = [{"signed_size": 1}]
    if fault == "pin":
        s.pin.unlink()
    if fault == "settings":
        s.config.order_size = 2
    if fault == "restart":
        bot_worker._disarm_recovered_live_runs(s.db, now=now)
    if fault == "manual_stop":
        bot_service.stop_latest_bot_run(s.db, user_id=OWNER, bot_config_id=11)
    if fault == "disabled":
        monkeypatch.setattr(bot_worker, "_background_live_execution_enabled", lambda: False)
    if fault == "latch":
        monkeypatch.setattr(bot_service, "_require_account_emergency_latch_clear",
                            Mock(side_effect=bot_service.AccountEmergencyLatchActiveError(action_id=9, status="pending")))
    if fault == "blocked":
        bot_worker.transition_bot_run(run, "blocked", reason="risk_gate_blocked_order")
        s.config.enabled = False
    if fault == "expired":
        now = s.dates[-1]
    if fault == "clock":
        monkeypatch.setattr(session, "monotonic", lambda: now.timestamp() - 60)
    s.db.commit()
    with pytest.raises(ValueError) if fault in ("orders", "position", "copy", "funded") else nullcontext():
        assert not s.cycle(now)["evaluated"]
    assert not s.config.enabled and run.status in ("blocked", "stopped")
    assert session._review is None
    assert not s.cycle(now + timedelta(days=1))["evaluated"]
    assert s.db.query(BotRun).count() == 1 and not s.db.query(BotOrderAttempt).count()
    s.evaluate.assert_not_called()


def test_schedule_survives_normal_topbot_preset_and_versioned_start_route(schedule, monkeypatch):
    from app.bot_schemas import TopBotStartIn
    from app.services.topbot import prepare_topbot
    s = schedule
    s.config.strategy_params = {**s.config.strategy_params, "initial_stop_points": 50,
                                "take_profit_points": 70, "auto_roll_mnq": True,
                                "daily_loss_limit": 500, "daily_entry_limit_enabled": False}
    s.db.commit()
    contract = s.config.contract_id
    prepare_topbot(s.db, user_id=OWNER, account_id=101, dry_run=False, contract_id=contract)
    s.db.commit()
    before = session._settings(s.config)
    s.approve()
    admission = Mock()
    monkeypatch.setattr(main, "_validate_bot_start_admission", admission)
    monkeypatch.setattr(main, "_projectx_client_for_user", lambda *args, **kw: s.client)
    monkeypatch.setattr(main, "resolve_topbot_contract", lambda client: contract)
    monkeypatch.setattr(main, "serialize_evaluation", lambda run: run)
    body = TopBotStartIn(dry_run=False, confirm_live_order_routing=True, schedule_version=session._version)
    run = main.start_account_topbot(101, body, db=s.db)
    assert run.status == "running" and run.raw_state["practice_schedule"]
    assert session._settings(s.config) == before
    assert s.config.order_size == 1 and s.config.strategy_params["initial_stop_points"] == 50
    assert s.config.strategy_params["take_profit_points"] == 70
    assert admission.call_count == 2 and not session.reviewed_until(s.config)
    with pytest.raises(HTTPException):
        main.start_account_topbot(101, body, db=s.db)
    assert s.db.query(BotRun).count() == 1


def test_waiting_weekend_and_holiday_cannot_trade_or_open_a_detector(schedule, monkeypatch):
    from app.services import topbot_depth, topbot_reclaim
    s = schedule
    monkeypatch.setattr(topbot_reclaim, "checkpoint", Mock(return_value=None))
    s.approve()
    s.start()
    for day in (1, 2, 3):
        at = NOW.replace(year=2027, month=1, day=day)
        assert not s.cycle(at, probe=True)["evaluated"]
        assert not session.reviewed_until(s.config) and not session.active_name(OWNER, 101, 11)
    assert topbot_depth.feed.ensure.call_count == 3
    topbot_reclaim.checkpoint.assert_not_called()
    assert not s.cycle(at + timedelta(days=1))["evaluated"]
    assert session.reviewed_until(s.config) == s.dates[3]
    s.evaluate.assert_not_called()


def test_stop_during_morning_broker_read_wins(schedule):
    s = schedule
    s.approve()
    s.start()

    def stop(**kw):
        bot_service.stop_latest_bot_run(s.db, user_id=OWNER, bot_config_id=11)
        s.db.commit()
        return []
    s.client.search_open_positions.side_effect = stop
    assert not s.cycle(s.dates[0] - timedelta(hours=5))["evaluated"]
    assert s.db.get(BotRun, 1).stop_reason == "manual_stop"
    assert not s.config.enabled and session._review is None
    s.evaluate.assert_not_called()


def test_after_a_daily_stop_later_dates_require_new_owner_review(schedule, monkeypatch):
    from app.services import topbot_profit_guard
    s = schedule
    s.approve()
    s.start()
    at = s.dates[0] - timedelta(hours=5)
    assert not s.cycle(at)["evaluated"]
    monkeypatch.setattr(topbot_profit_guard, "poll", lambda *args, **kw: {"trigger": "daily_loss_limit"})
    assert not s.cycle(at + timedelta(seconds=1))["evaluated"]
    assert not s.config.enabled and session._review is None
    assert not s.cycle(at + timedelta(days=1))["evaluated"]
    s.evaluate.assert_not_called()


def test_unstarted_schedule_expires_at_first_last_entry(schedule):
    s = schedule
    s.approve()
    s.clock.now = s.dates[0] - timedelta(seconds=125)
    assert not session.status(s.db, s.config)["approved"]
    with pytest.raises(ValueError):
        s.start()
    assert not s.config.enabled and s.client.list_accounts.call_count == 1


def test_unsafe_start_consumes_review_and_requires_new_confirmation(schedule):
    s = schedule
    s.approve()
    s.client.search_open_positions.return_value = [{"signed_size": 1}]
    with pytest.raises(ValueError):
        s.start()
    assert not session.status(s.db, s.config)["approved"]
    s.client.search_open_positions.return_value = []
    with pytest.raises(ValueError):
        s.start()
    assert not s.config.enabled and not s.db.query(BotRun).count()


def test_unresolved_open_disarms_and_does_not_retry_later(schedule):
    s = schedule
    s.approve()
    s.start()
    at = s.dates[0] - timedelta(hours=5)
    assert not s.cycle(at, blocked=True)["evaluated"]
    assert not s.config.enabled and session._review is None
    assert not s.cycle(at + timedelta(minutes=1))["evaluated"]
    s.evaluate.assert_not_called()


def test_scheduled_entry_verifies_real_run_identity_and_settings_again_at_dispatch(schedule):
    s = schedule
    s.approve()
    run = s.start()
    at = s.dates[0] - timedelta(hours=5)
    s.cycle(at)
    assert session.settings_match(s.config)
    authority = practice.verify(OWNER, 101, [ROW], practice.monotonic(), config_id=11)
    assert authority.current(OWNER, 101)
    other = SimpleNamespace(user_id=OWNER, account_id=101, bot_config_id=11, bot_run_id=run.id + 1,
                            raw_request={"accountId": 101})
    with pytest.raises(bot_service._ProviderMutationBlocked):
        bot_service._submit_order_attempt(client=s.client, order_attempt=other, approval=authority)
    s.config.max_daily_loss = 2000
    assert not session.settings_match(s.config)
    s.db.commit()
    assert not s.cycle(at + timedelta(seconds=1))["evaluated"]
    assert not authority.current(OWNER, 101)
    s.evaluate.assert_not_called()


def test_early_close_schedule_rechecks_approval_across_holiday(schedule):
    s = schedule
    s.clock.now = END.replace(day=23, hour=22)
    short = END.replace(day=24, hour=18, minute=0)
    s.approve((short, END))
    s.start()
    s.cycle(NOW.replace(day=24))
    assert session.reviewed_until(s.config) == short
    assert s.cycle(short - timedelta(seconds=126))["evaluated"]
    assert not s.cycle(short - timedelta(seconds=125))["evaluated"]
    assert not s.cycle(NOW.replace(day=25))["evaluated"]
    assert s.config.enabled and not session.active_name(OWNER, 101, 11)
    assert not s.cycle(NOW)["evaluated"]
    assert session.reviewed_until(s.config) == END
    assert s.cycle(NOW + timedelta(seconds=1))["evaluated"]
