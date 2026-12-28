"""Offline host, fake ProjectX account search and an in-memory execution database."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from unittest.mock import Mock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

from app import auth, main
from app.bot_schemas import PracticeReviewIn
from app.db import Base
from app.models import Account, AccountEmergencyAction, BotConfig, BotOrderAttempt, BotRun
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
    client = Mock(spec=["list_accounts"])
    client.list_accounts.return_value = [ROW]

    def client_factory(db, *, user_id):
        assert user_id == OWNER
        db.rollback()
        return client

    monkeypatch.setattr(main, "_projectx_client_for_user_without_open_transaction", client_factory)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in (
        Account, AccountEmergencyAction, BotRun, BotConfig, BotOrderAttempt)])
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
                                             provider_name=NAME, version="a"*32)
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
