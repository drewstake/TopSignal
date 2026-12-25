"""Exercise the real worker, row locks and execution fence with offline broker reads."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import bot_worker, main
from app.bot_schemas import MnqRolloverIn
from app.models import Account, AccountEmergencyAction, BotConfig, BotDecision, BotOrderAttempt, BotRun
from app.services import bot_service, topbot_depth, topbot_profit_guard, topbot_rollover, topbot_strategy
from app.services.projectx_client import ProjectXClientError
from app.services.topbot import prepare_topbot
from test_bot_worker import session_factory, _runtime, _seed_run


OLD = "CON.F.US.MNQ.Z26"
NEW = "CON.F.US.MNQ.H27"
PARAMS = dict(topbot_strategy.DEFAULTS, auto_roll_mnq=True, practice_auto_resume=True,
              daily_entry_limit_enabled=False, exit_mode="fixed", imbalance_direction="following",
              entry_contracts=2, take_profit_points=37.5, entry_imbalance_threshold=.2,
              daily_loss_limit=500., daily_pnl_limit=800.)


class Broker:
    def __init__(self):
        self.contracts = [dict(id=NEW, active_contract=True, symbol_id="F.US.MNQ", tick_size=.25, tick_value=.5)]
        self.accounts = [dict(id=101, name="Practice", status="ACTIVE", simulated=True, can_trade=True)]
        self.orders, self.positions, self.searches = [], [], 0

    def search_contracts(self, *, search_text, live):
        assert search_text == "MNQ" and live is False
        self.searches += 1
        return self.contracts

    def list_accounts(self, *, only_active_accounts):
        assert not only_active_accounts
        return self.accounts

    def search_open_orders(self, *, account_id):
        assert account_id == 101
        return self.orders

    def search_open_positions(self, *, account_id):
        assert account_id == 101
        return self.positions


@pytest.fixture
def setup(session_factory, monkeypatch):
    _seed_run(session_factory, dry_run=False)
    with session_factory() as db:
        account = db.query(Account).one()
        account.provider_simulated = True
        account.provider_classification_observed_at = datetime.now(timezone.utc)
        cfg = db.get(BotConfig, 1)
        cfg.strategy_type, cfg.strategy_params = "topbot_adaptive", PARAMS.copy()
        cfg.symbol, cfg.contract_id, cfg.allowed_contracts = "MNQ", OLD, ["MNQ", "F.US.MNQ"]
        cfg.order_size = cfg.max_contracts = cfg.max_open_position = 2
        cfg.max_daily_loss = 500
        cfg.trading_start_time, cfg.trading_end_time = "00:00", "14:30"
        run = db.get(BotRun, 1)
        run.raw_state = {**run.raw_state, "dom_episode_evaluated": "old",
                         "instrument_pause": {"contract_id": OLD}, "preserve": "history"}
        db.commit()
    broker = Broker()
    runtime = _runtime(session_factory)
    assert runtime._acquire_or_renew_lease()
    monkeypatch.setattr(runtime, "_client_for_user", lambda owner: broker)
    monkeypatch.setattr(bot_worker, "_background_live_execution_enabled", lambda: True)
    monkeypatch.setattr(bot_worker, "_evaluation_is_due", lambda *args, **kw: False)
    monkeypatch.setattr(bot_worker, "evaluate_bot_config", lambda *a, **kw: pytest.fail("unexpected evaluation"))
    monkeypatch.setattr("app.services.topbot_session.runner_entry_pause_reason", lambda *a, **kw: None)
    guard = {"trigger": None, "has_open_position": False}
    monkeypatch.setattr(topbot_profit_guard, "poll", lambda *args, **kw: guard)
    feeds = []
    monkeypatch.setattr(topbot_depth.feed, "ensure", lambda owner, contract, *a, **kw: feeds.append(contract))
    monkeypatch.setattr(topbot_depth.feed, "snapshot", lambda *a, **kw: {"ready": False})

    def cycle(**options):
        return runtime._process_run(run_id=1, now=datetime.now(timezone.utc), startup_recovery=False,
            blocked_accounts=options.get("blocked", set()), probe_provider=False, probed_users=set())
    return SimpleNamespace(cycle=cycle, runtime=runtime, broker=broker, guard=guard, feeds=feeds)


@pytest.mark.parametrize("old,new", [("H27", "M27"), ("M27", "U27"), ("U27", "Z27"), ("Z26", "H27")])
def test_next_quarter(old, new):
    assert topbot_rollover.next_delivery("CON.F.US.MNQ." + old) == "CON.F.US.MNQ." + new


def test_roll_changes_only_delivery_and_contract_state(session_factory, setup):
    with session_factory() as db:
        original = db.get(BotConfig, 1)
        fields = {col.name: getattr(original, col.name) for col in BotConfig.__table__.columns
                  if col.name not in ("updated_at", "contract_id")}
    assert not setup.cycle()["evaluated"]
    assert not setup.cycle()["evaluated"]
    assert setup.feeds == [OLD, NEW]
    with session_factory() as db:
        cfg = db.get(BotConfig, 1)
        assert cfg.contract_id == NEW
        assert {key: getattr(cfg, key) for key in fields} == fields
        run = db.query(BotRun).one()
        assert run.id == 1 and run.status == "running" and run.raw_state["live_routing_confirmed"]
        assert run.raw_state["preserve"] == "history"
        assert "dom_episode_evaluated" not in run.raw_state and "instrument_pause" not in run.raw_state
        assert db.query(BotOrderAttempt).count() == 0
        receipt = db.query(BotDecision).one()
        assert receipt.bot_run_id == run.id and receipt.decision_type == "lifecycle"
        assert receipt.contract_id == NEW and receipt.raw_payload["previous_contract"] == OLD


@pytest.mark.parametrize("fault", ["missing", "ambiguous", "inactive", "wrong_root", "wrong_tick",
    "wrong_value", "wrong_symbol", "malformed", "backward", "skip_quarter", "order", "position",
    "unknown_positions", "unknown_orders", "not_simulated", "not_tradable", "duplicate_account",
    "blocked", "lost_lease", "shutdown", "expired_classification", "restricted", "opt_out", "emergency",
    "pending", "submission_unknown", "submitted", "pending_exit", "accounting_exit", "review_exit",
    "changed_delivery", "network", "copy_linked", "funded"])
def test_uncertain_or_unsafe_roll_never_switches(session_factory, setup, fault):
    b = setup.broker
    row = b.contracts[0]
    if fault == "missing": b.contracts = []
    if fault == "ambiguous": b.contracts.append(row.copy())
    if fault == "inactive": row["active_contract"] = False
    if fault == "wrong_root": row["id"] = "CON.F.US.NQ.H27"
    if fault == "wrong_tick": row["tick_size"] = .5
    if fault == "wrong_value": row["tick_value"] = 5
    if fault == "wrong_symbol": row["symbol_id"] = "F.US.NQ"
    if fault == "malformed": row["id"] = NEW + ".spread"
    if fault == "backward": row["id"] = "CON.F.US.MNQ.U26"
    if fault == "skip_quarter": row["id"] = "CON.F.US.MNQ.M27"
    if fault == "order": b.orders = [{"contract_id": OLD}]
    if fault == "position": b.positions = [{"contract_id": "other"}]
    if fault == "unknown_positions": b.positions = None
    if fault == "unknown_orders": b.orders = None
    if fault == "not_simulated": b.accounts[0]["simulated"] = False
    if fault == "not_tradable": b.accounts[0]["can_trade"] = False
    if fault == "duplicate_account": b.accounts *= 2
    if fault == "copy_linked": b.accounts[0]["copyRole"] = "follower"
    if fault == "funded": b.accounts[0]["accountType"] = "funded"
    if fault == "lost_lease": setup.runtime._release_lease()
    if fault == "shutdown": setup.runtime._shutdown_requested.set()
    if fault == "changed_delivery":
        replies = iter([b.contracts, [{**row, "id": OLD}]])
        b.search_contracts = lambda **kw: next(replies)
    if fault == "network":
        def unavailable(**kw):
            raise ProjectXClientError("test outage")
        b.search_contracts = unavailable
    with session_factory() as db:
        cfg = db.get(BotConfig, 1)
        if fault == "emergency":
            db.add(AccountEmergencyAction(user_id="user-a", account_id=101, status="unconfirmed",
                                          completed_at=datetime.now(timezone.utc)))
        if fault == "expired_classification":
            db.query(Account).one().provider_classification_observed_at -= timedelta(hours=1)
        if fault == "restricted": cfg.allowed_contracts = [OLD]
        if fault == "opt_out": cfg.strategy_params = dict(topbot_strategy.DEFAULTS)
        if fault in ("pending", "submission_unknown", "submitted") or fault.endswith("_exit"):
            db.add(BotOrderAttempt(user_id="user-a", account_id=101, contract_id=OLD, side="BUY",
                size=1, execution_mode="live", status="submitted" if fault.endswith("_exit") else fault,
                raw_request={"timeExit": {"status": fault.split("_")[0]}} if fault.endswith("_exit") else {},
                created_at=datetime.now(timezone.utc) - timedelta(hours=1),
                updated_at=datetime.now(timezone.utc) - timedelta(hours=1) if fault.endswith("_exit") else datetime.now(timezone.utc)))
        db.commit()
    assert not setup.cycle(blocked={("user-a", 101)} if fault == "blocked" else set())["evaluated"]
    if fault in ("opt_out", "blocked"): assert b.searches == 0
    with session_factory() as db:
        assert db.get(BotConfig, 1).contract_id == OLD
        assert db.query(BotDecision).count() == 0


def test_retry_waits_for_flat_and_rate_limits_probes(session_factory, setup, monkeypatch):
    clock = [topbot_rollover.monotonic()]
    monkeypatch.setattr(topbot_rollover, "monotonic", lambda: clock[0])
    setup.broker.orders = [{"contract_id": OLD}]
    setup.cycle()
    setup.broker.orders = []
    setup.cycle()
    assert setup.broker.searches == 1
    clock[0] += 61
    setup.cycle()
    with session_factory() as db:
        assert db.get(BotConfig, 1).contract_id == NEW


def test_worker_confirms_current_delivery_and_logs_recovery_once(setup, monkeypatch):
    clock = [topbot_rollover.monotonic()]
    monkeypatch.setattr(topbot_rollover, "monotonic", lambda: clock[0])
    events = []
    monkeypatch.setattr(topbot_rollover, "diagnostic", lambda logger, name, **fields: events.append(fields))
    for active in [True, True, False, False, True]:
        setup.broker.contracts[0].update(id=OLD, active_contract=active)
        setup.cycle()
        clock[0] += 61
    assert [event["reason_code"] for event in events] == ["current", "delivery_unverified", "current"]
    assert all(event["account_id"] == 101 and event["bot_run_id"] == 1 for event in events)


def test_same_run_follows_multiple_quarters_without_resetting_settings(session_factory, setup):
    for delivery in (NEW, "CON.F.US.MNQ.M27", "CON.F.US.MNQ.U27", "CON.F.US.MNQ.Z27"):
        setup.broker.contracts[0]["id"] = delivery
        setup.cycle()
        with session_factory() as db:
            cfg = db.get(BotConfig, 1)
            assert cfg.contract_id == delivery and cfg.strategy_params == PARAMS
            assert db.query(BotRun).one().id == 1
    with session_factory() as db:
        assert db.query(BotDecision).count() == 4
        assert db.query(BotOrderAttempt).count() == 0


def test_current_delivery_rechecked_at_entry_between_polls(session_factory, setup, monkeypatch):
    setup.broker.contracts[0]["id"] = OLD
    setup.cycle()
    setup.cycle()
    assert setup.broker.searches == 1
    setup.broker.contracts[0]["id"] = NEW
    monkeypatch.setattr(bot_service, "_requires_live_execution_preflight", lambda **kw: True)
    monkeypatch.setattr(bot_service, "_fetch_live_execution_preflight",
                        lambda *a, **kw: pytest.fail("entry on inactive delivery"))
    with session_factory() as db:
        blocks = bot_service.evaluate_risk_gates(db, user_id="user-a", config=db.get(BotConfig, 1),
            account=db.query(Account).one(), latest_candle=None, contract_id=OLD, symbol="MNQ", action="BUY",
            dry_run=False, confirm_live_order_routing=True, client=setup.broker)
    assert setup.broker.searches == 2
    assert "live_preflight_unavailable" in {block.code for block in blocks}


def test_does_not_reuse_a_shared_episode_from_before_roll(setup, monkeypatch):
    before = datetime.now(timezone.utc) - timedelta(minutes=1)
    setup.cycle()
    monkeypatch.setattr(bot_worker, "_evaluation_is_due", lambda *a, **kw: True)
    monkeypatch.setattr(topbot_depth.feed, "snapshot", lambda *a, **kw: {
        "ready": True, "episode_at": before.isoformat(), "persistence_seconds": 60, "imbalance": .4})
    assert not setup.cycle()["evaluated"]
    assert setup.feeds[-1] == NEW


def test_profit_guard_keeps_priority_and_roll_does_not_clear_daily_stop(session_factory, setup, monkeypatch):
    setup.guard["has_open_position"] = True
    setup.cycle()
    assert setup.broker.searches == 0
    setup.guard.update(has_open_position=False, trigger="daily_loss_limit")
    observations = []
    monkeypatch.setattr(setup.runtime, "_observe_daily_block", lambda *args: observations.append(args[2]))
    setup.cycle()
    setup.cycle()
    assert observations == [NEW]
    with session_factory() as db:
        assert db.get(BotRun, 1).status == "running"
        assert db.get(BotConfig, 1).strategy_params == PARAMS


@pytest.mark.parametrize("stop", [True, False])
def test_operator_wins_during_provider_reads(session_factory, setup, stop):
    def intervene(**kwargs):
        with session_factory() as db:
            config = db.get(BotConfig, 1)
            if stop:
                config.enabled = False
                db.get(BotRun, 1).status = "stopped"
            else:
                config.max_daily_loss = 450
            db.commit()
        return []
    setup.broker.search_open_positions = intervene
    setup.cycle()
    with session_factory() as db:
        config = db.get(BotConfig, 1)
        assert config.contract_id == OLD
        assert not config.enabled if stop else config.max_daily_loss == 450


def test_preference_is_scoped_and_survives_start_without_changing_exits(session_factory, setup, monkeypatch):
    monkeypatch.setattr(main, "get_authenticated_user_id", lambda: "user-a")
    with session_factory() as db:
        cfg = db.get(BotConfig, 1)
        cfg.strategy_params = dict(topbot_strategy.DEFAULTS)
        db.commit()
        edit = MnqRolloverIn(auto_roll_mnq=True, expected_updated_at=cfg.updated_at)
        result = main.update_orderflow_settings(1, edit, db)
        assert result["strategy_params"] == {**topbot_strategy.DEFAULTS, "auto_roll_mnq": True}
        assert result["enabled"] is True and result["contract_id"] == OLD
        with pytest.raises(HTTPException) as conflict:
            main.update_orderflow_settings(1, edit, db)
        assert conflict.value.status_code == 409
        db.rollback()
        cfg.enabled = False
        db.get(BotRun, 1).status = "stopped"
        db.commit()
        restarted = prepare_topbot(db, user_id="user-a", account_id=101, dry_run=True, contract_id=NEW)
        assert restarted.strategy_params["auto_roll_mnq"] is True
        assert restarted.strategy_params["exit_mode"] == "trailing"
        db.commit()
        off = MnqRolloverIn(auto_roll_mnq=False, expected_updated_at=restarted.updated_at)
        assert "auto_roll_mnq" not in main.update_orderflow_settings(1, off, db)["strategy_params"]
    with pytest.raises(ValidationError):
        MnqRolloverIn(auto_roll_mnq="true", expected_updated_at=datetime.now(timezone.utc))
    with pytest.raises(ValueError):
        topbot_strategy.normalize_params({**PARAMS, "auto_roll_mnq": 1})
