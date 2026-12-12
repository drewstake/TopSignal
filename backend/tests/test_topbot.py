import os

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

import app.main as main
from app.bot_schemas import TopBotStartIn
from app.db import Base
from app.models import Account, BotConfig, BotRun
from app.services.bot_service import _is_contract_allowed
from app.services.topbot import prepare_topbot, resolve_topbot_contract

USER = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[Account.__table__, BotConfig.__table__, BotRun.__table__])
    with Session(engine) as session:
        for account_id in (101, 102):
            session.add(Account(user_id=USER, provider="projectx", external_id=str(account_id),
                                name=f"Practice {account_id}", can_trade=True, is_visible=True))
        session.commit()
        yield session
    engine.dispose()


def test_orderflow_editor_updates_only_its_practice_config_and_survives_restart(db, monkeypatch):
    from fastapi import HTTPException
    from app import main
    from app.bot_schemas import OrderflowSettingsIn
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: USER)
    row = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    db.commit()
    settings = OrderflowSettingsIn(contracts=2, daily_profit_target=850, daily_loss_limit=425,
                                   take_profit_points=37.5, stop_loss_points=25, entry_imbalance_threshold=.2,
                                   expected_updated_at=row.updated_at)
    with pytest.raises(HTTPException) as denied:
        main.update_orderflow_settings(row.id, settings, db)
    assert denied.value.status_code == 400
    db.query(Account).filter_by(external_id="101").one().provider_simulated = True
    db.commit()
    with pytest.raises(HTTPException) as too_weak:
        main.update_orderflow_settings(row.id, settings.model_copy(update={"entry_imbalance_threshold": .05}), db)
    assert too_weak.value.status_code == 400
    result = main.update_orderflow_settings(row.id, settings, db)
    assert result["enabled"] is False and result["max_daily_loss"] == 425
    assert result["strategy_params"]["entry_imbalance_threshold"] == .2
    assert result["strategy_params"]["imbalance_threshold"] == .1
    assert result["strategy_params"]["take_profit_points"] == 37.5
    with pytest.raises(HTTPException) as stale:
        main.update_orderflow_settings(row.id, settings, db)
    assert stale.value.status_code == 409
    legacy = settings.model_copy(update={"entry_imbalance_threshold": None, "expected_updated_at": row.updated_at})
    result = main.update_orderflow_settings(row.id, legacy, db)
    assert result["strategy_params"]["entry_imbalance_threshold"] == .2
    restarted = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
    assert restarted.strategy_params == result["strategy_params"]
    assert restarted.order_size == 2 and restarted.max_daily_loss == 425
    other = prepare_topbot(db, user_id=USER, account_id=102, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
    assert "entry_imbalance_threshold" not in other.strategy_params


def test_preset_is_mnq_only_and_reused_with_code_defaults(db):
    config = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    original_id = config.id
    assert config.enabled is False
    assert config.execution_mode == "dry_run"
    assert config.strategy_type == "topbot_adaptive"
    assert config.trading_start_time == "09:30"
    assert config.trading_end_time == "14:30"
    from app.services.topbot_strategy import DEFAULTS
    assert config.strategy_params == DEFAULTS
    assert "ema_period" not in config.strategy_params
    assert "source_strategies" not in config.strategy_params
    assert _is_contract_allowed(config, contract_id="CON.F.US.MNQ.U26", symbol="F.US.MNQ")
    assert _is_contract_allowed(config, contract_id="CON.F.US.MNQ.Z26", symbol="F.US.MNQ")
    assert not _is_contract_allowed(config, contract_id="CON.F.US.NQ.U26", symbol="F.US.NQ")
    config.contract_id = "CON.F.US.ES.U26"
    config.order_size = 8
    config.strategy_params = {"minimum_score": 10}
    db.commit()

    config = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
    assert config.id == original_id
    assert config.contract_id == "CON.F.US.MNQ.Z26"
    assert config.order_size == config.max_contracts == 1
    assert config.strategy_params == DEFAULTS
    assert "minimum_score" not in config.strategy_params
    assert config.execution_mode == "dry_run"
    assert config.enabled is False
    assert db.query(BotConfig).count() == 1


def test_multiple_saved_configs_show_the_active_or_next_start_settings(db):
    from app.services.topbot import monitored_topbot
    from app.services.topbot_study_report import exit_settings

    contract = "CON.F.US.MNQ.Z26"
    first = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id=contract)
    other = BotConfig(user_id=USER, account_id=101, name="Second", contract_id=contract,
                      strategy_type="topbot_adaptive", enabled=True,
                      strategy_params={**first.strategy_params, "exit_mode": "fixed", "take_profit_points": 35})
    db.add(other)
    db.commit()
    assert monitored_topbot(db, user_id=USER, account_id=101) is other
    assert exit_settings(db, USER, 101, [])["future_entries"]["take_profit_points"] == 35
    other.enabled = False
    db.commit()
    assert monitored_topbot(db, user_id=USER, account_id=101) is first
    assert exit_settings(db, USER, 101, [])["future_entries"]["exit_mode"] == "trailing"
    assert prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id=contract) is first


def test_restart_preference_survives_new_run_preparation(db):
    config = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    config.strategy_params = {**config.strategy_params, "practice_auto_resume": True}
    db.commit()
    updated = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
    assert updated.strategy_params["practice_auto_resume"] is True
    other = prepare_topbot(db, user_id=USER, account_id=102, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
    assert other.strategy_params["practice_auto_resume"] is False


def test_account_and_user_isolation(db):
    first = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    second = prepare_topbot(db, user_id=USER, account_id=102, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    assert first.id != second.id
    assert first.name != second.name
    with pytest.raises(LookupError):
        prepare_topbot(db, user_id="another-user", account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    assert first.execution_mode == "dry_run"


def test_midnight_window_survives_restart_only_for_the_selected_account(db, monkeypatch):
    from app.bot_schemas import BotConfigUpdateIn
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: USER)
    current = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    legacy = prepare_topbot(db, user_id=USER, account_id=102, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    legacy.trading_start_time, legacy.trading_end_time = "00:00", "23:59"
    db.commit()
    saved = main.update_trading_bot(current.id, BotConfigUpdateIn(trading_start_time="00:00", trading_end_time="14:30"), db)
    assert saved["enabled"] is False
    for account, start in [(101, "00:00"), (102, "09:30")]:
        bot = prepare_topbot(db, user_id=USER, account_id=account, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
        assert (bot.trading_start_time, bot.trading_end_time) == (start, "14:30")


def test_fixed_exit_preference_survives_stop_start_and_contract_roll_without_crossing_accounts(db):
    config = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    config.strategy_params = {**config.strategy_params, "exit_mode": "fixed", "imbalance_direction": "following",
                              "entry_contracts": 2, "daily_pnl_limit": 800}
    db.commit()
    updated = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
    db.commit()
    db.expire_all()
    assert db.get(BotConfig, updated.id).strategy_params["exit_mode"] == "fixed"
    assert updated.strategy_params["imbalance_direction"] == "following"
    other = prepare_topbot(db, user_id=USER, account_id=102, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
    assert other.strategy_params["exit_mode"] == "trailing"
    assert "imbalance_direction" not in other.strategy_params
    assert updated.order_size == updated.max_contracts == updated.max_open_position == 2
    assert updated.max_daily_loss == 800
    assert other.order_size == 1 and other.max_daily_loss == 500


@pytest.mark.parametrize("dry_run", [True, False])
def test_saved_bot_cannot_restart_even_with_old_strategy_params(db, dry_run):
    from app.services.bot_service import start_bot_run
    config = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    config.strategy_params = {"revision": "mnq_bayesian_payoff_v1"}
    db.commit()
    with pytest.raises(ValueError, match="no strategy configured"):
        start_bot_run(db, user_id=USER, bot_config_id=config.id, client=object(), dry_run=dry_run,
                      continuous=True, confirm_live_order_routing=not dry_run)
    assert config.enabled is False
    assert db.query(BotRun).count() == 0


def test_blank_strategy_rejects_entries_but_preserves_protective_exit_path():
    from app.services.bot_service import SignalResult, _strategy_protection_block
    config = BotConfig(strategy_type="topbot_adaptive", strategy_params={"revision": "mnq_bayesian_payoff_v1"})
    for action in ("BUY", "SELL"):
        signal = SignalResult(action, "old model", None, 25000, {"live_routing_allowed": True})
        block = _strategy_protection_block(None, config=config, signal=signal, contract_id="CON.F.US.MNQ.U26", symbol="MNQ")
        assert block.code == "strategy_not_configured"
    exit_signal = SignalResult("SELL", "protective exit", None, 25000, {"signal_category": "exit"})
    assert _strategy_protection_block(None, config=config, signal=exit_signal, contract_id="CON.F.US.MNQ.U26", symbol="MNQ") is None


@pytest.mark.parametrize("running_row", [False, True])
def test_never_overwrites_an_active_bot_or_changes_its_mode(db, running_row):
    config = prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.U26")
    if running_row:
        db.add(BotRun(user_id=USER, bot_config_id=config.id, account_id=101, status="running", dry_run=True))
    else:
        config.enabled = True
    db.commit()
    with pytest.raises(ValueError, match="Stop automation"):
        prepare_topbot(db, user_id=USER, account_id=101, dry_run=True, contract_id="CON.F.US.MNQ.Z26")
    assert config.execution_mode == "dry_run"


def test_start_schema_requires_explicit_live_confirmation_and_forbids_tuning():
    assert TopBotStartIn().dry_run is True
    for values in ({"dry_run": False}, {"dry_run": "false"}, {"order_size": 5}, {"contract_id": "ES"}):
        with pytest.raises(ValidationError):
            TopBotStartIn.model_validate(values)
    assert TopBotStartIn(dry_run=False, confirm_live_order_routing=True).dry_run is False


@pytest.mark.parametrize("dry_run", [True, False])
def test_account_start_rejects_blank_strategy_before_provider_or_config_changes(monkeypatch, dry_run):
    from app.services import topbot_strategy
    monkeypatch.setattr(topbot_strategy, "CONFIGURED", False)
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: USER)
    monkeypatch.setattr(main, "_require_owned_projectx_account", lambda *a, **k: type("Account", (), {"trade_data_source": "projectx"})())
    monkeypatch.setattr(main, "_validate_bot_start_admission", lambda *a: None)
    monkeypatch.setattr(main, "_projectx_client_for_user", lambda *a, **k: pytest.fail("no provider access"))
    monkeypatch.setattr(main, "prepare_topbot", lambda *a, **k: pytest.fail("no config writes"))
    with pytest.raises(HTTPException) as error:
        main.start_account_topbot(101, TopBotStartIn(dry_run=dry_run, confirm_live_order_routing=not dry_run),
                                 db=type("Db", (), {"rollback": lambda self: None})())
    assert error.value.status_code == 409
    assert "no strategy configured" in error.value.detail


def test_unavailable_worker_does_not_prepare_a_config(monkeypatch):
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: USER)
    monkeypatch.setattr(main, "_bot_worker_runtime", None)
    monkeypatch.setattr(main, "prepare_topbot", lambda *args, **kwargs: pytest.fail("must not prepare"))
    with pytest.raises(HTTPException) as error:
        main.start_account_topbot(101, TopBotStartIn(), db=object())
    assert error.value.status_code == 503


def test_live_preset_route_requires_worker_before_provider_or_prepare_config(monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_BOT_WORKER_ENABLED", "false")
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: USER)
    monkeypatch.setattr(main, "_validate_bot_start_admission", lambda *a: None)
    monkeypatch.setattr(main, "_require_owned_projectx_account", lambda *a, **k: type("Account", (), {"trade_data_source": "projectx"})())
    monkeypatch.setattr(main, "_projectx_client_for_user", lambda *a, **k: pytest.fail("no provider client"))
    monkeypatch.setattr(main, "prepare_topbot", lambda *a, **k: pytest.fail("no config changes"))
    with pytest.raises(HTTPException) as error:
        main.start_account_topbot(101, TopBotStartIn(dry_run=False, confirm_live_order_routing=True),
                                 db=type("Db", (), {"rollback": lambda self: None})())
    assert error.value.status_code == 409
    assert "requires the live worker" in error.value.detail


def test_contract_resolution_ignores_other_instruments_and_expired_deliveries():
    class Client:
        def search_contracts(self, **kwargs):
            assert kwargs == {"search_text": "MNQ", "live": False}
            return [
                {"id": "CON.F.US.NQ.U26", "active_contract": True},
                {"id": "CON.F.US.MNQ.M26", "active_contract": False},
                {"id": "CON.F.US.MNQ.U26", "active_contract": True},
            ]
    assert resolve_topbot_contract(Client()) == "CON.F.US.MNQ.U26"


def test_contract_resolution_fails_closed_without_an_active_mnq():
    class Client:
        def search_contracts(self, **kwargs):
            return [{"id": "CON.F.US.MNQ.M26", "active_contract": False}]
    with pytest.raises(ValueError, match="No active MNQ"):
        resolve_topbot_contract(Client())
