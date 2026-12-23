from datetime import datetime, timedelta, timezone

import pytest

from app.models import BotOrderAttempt
from app.services import bot_service, topbot_profit_guard as guard, topbot_reclaim as wall
from app.services.topbot_wall_loss import WallLoss
from test_bot_worker import _runtime, _seed_run, session_factory
from test_bot_execution_safety import (
    CONTRACT_ID, USER_A, USER_B, RecordingClient, _add_account_and_config, db_session, open_exchange_session,
)
from test_topbot_dom import _arm_dom
from test_topbot_reclaim import PARAMS, approach


NOW = datetime(2026, 12, 17, 17, tzinfo=timezone.utc)
LIMITS = (800, 500)


def trade(order, offset, side, net=None, **kwargs):
    return dict(account_id=9001, contract_id=CONTRACT_ID, timestamp=NOW+timedelta(seconds=offset),
                order_id=order, source_trade_id="fill-"+order, side=side, size=1, price=20000,
                pnl=net, fees=0.50, commissions=0.20, **kwargs)


def attempt(db, config, order, **changes):
    defaults = dict(user_id=USER_A, account_id=9001, bot_config_id=config.id, contract_id=CONTRACT_ID,
                    created_at=NOW-timedelta(minutes=1), execution_mode="live", status="submitted",
                    side="BUY", size=1, provider_order_id=order, raw_request={"timeExit": {"runner": {}}})
    entry = BotOrderAttempt(**{**defaults, **changes})
    db.add(entry)
    db.flush()
    return entry


@pytest.mark.parametrize("bot_net,manual_net,expected", [
    (None, -681, None),
    (-390, -350, None),
    (-399, 600, "proposed_stop_risk_exceeds_daily_loss_budget"),
    (-500, 600, "daily_loss_limit_reached"),
    (None, 900, "daily_profit_target_reached"),
])
def test_locked_dispatch_uses_bot_budget_and_account_target(db_session, monkeypatch, open_exchange_session,
                                                            bot_net, manual_net, expected):
    armed, client, token, _ = _arm_dom(db_session, monkeypatch)
    config = armed.config
    config.strategy_params = {**PARAMS, "daily_loss_limit": 500, "daily_pnl_limit": 800,
                              "initial_stop_points": 50, "take_profit_points": 70}
    config.max_daily_loss = 500
    now = datetime.now(timezone.utc)
    if bot_net is not None:
        attempt(db_session, config, "prior", created_at=now-timedelta(minutes=2), updated_at=now-timedelta(seconds=80),
                raw_request={"timeExit": {"status": "complete", "runner": {"exit_order_id": "bracket"}}})
        client.trades += [trade("prior", -105, "BUY"), trade("bracket", -90, "SELL", bot_net)]
    client.trades += [trade("manual", -10, "BUY"), trade("flatten", -9, "SELL", manual_net)]
    for row in client.trades:
        row["timestamp"] += now - NOW
    db_session.commit()
    monkeypatch.setattr(wall, "equity_window", lambda dt: (now.timestamp()-3600, now.timestamp()+3600))
    approach(monkeypatch, armed.run, now-timedelta(seconds=1), weight=1)
    ticket = wall.checkpoint(armed.run, config, lambda: None, now, wall.filled_levels(db_session, armed.run, now))
    db_session.commit()
    wall.release(ticket)
    result = bot_service.evaluate_bot_config(db_session, user_id=USER_A, config=config, account=None,
        client=client, run=armed.run, dry_run=False, confirm_live_order_routing=True, worker_lease_token=token)
    codes = {r.code for r in result.risk_events}
    if expected is None:
        assert result.order_attempt and result.order_attempt.status == "submitted", codes
        assert len(client.place_order_calls) == 1
    else:
        assert expected in codes and not client.place_order_calls, codes
    state = guard.read(USER_A, 9001)
    assert state["loss_pnl"] == pytest.approx(bot_net-1.20 if bot_net is not None else 0)


@pytest.fixture
def config(db_session):
    return _add_account_and_config(db_session, execution_mode="live")[1]


def check(db, config, client, now=NOW):
    return guard.poll(USER_A, 9001, CONTRACT_ID, client, LIMITS, now=now,
                      load_loss_scope=lambda at: WallLoss.load(db, USER_A, 9001, config.id, at))


def test_worker_refreshes_fills_while_reconciliation_blocks_entries(session_factory, monkeypatch):
    import app.bot_worker as worker
    from app.models import BotConfig, BotRun
    from app.services.topbot_depth import WorkerDepthState, feed

    _seed_run(session_factory, dry_run=False, started_at=NOW-timedelta(hours=1))
    until = NOW.timestamp()+45
    with session_factory() as db:
        config, run = db.get(BotConfig, 1), db.get(BotRun, 1)
        config.strategy_type, config.strategy_params = "topbot_adaptive", PARAMS
        run.raw_state = {**run.raw_state, "wall_reclaim": dict(day="2026-12-17", used=["C:500"], until=until)}
        request = {"entryEvidence": {"signal": {"reclaim": dict(side="C", strike=501)}},
                   "strategySnapshot": {"rules": {"entry": PARAMS}}, "timeExit": {"runner": {}}}
        order = attempt(db, config, "accepted", user_id=run.user_id, account_id=run.account_id, raw_request=request)
        monkeypatch.setitem(feed.streams, (run.user_id, config.contract_id), {"state": WorkerDepthState(config.contract_id)})
        db.commit()

    runtime = _runtime(session_factory)
    monkeypatch.setattr(runtime, "_client_for_user", lambda owner: object())
    monkeypatch.setattr(worker, "evaluate_bot_config", lambda *a, **k: pytest.fail("Awaiting reconciliation"))
    for filled in (False, True):
        if filled:
            with session_factory() as db:
                db.get(BotOrderAttempt, order.id).raw_request = {
                    **request, "timeExit": {"runner": {"entry_at": NOW.isoformat()}}}
                db.commit()
        result = runtime._process_run(run_id=1, now=NOW, startup_recovery=False,
                                      blocked_accounts={("user-a", 101)}, probe_provider=False, probed_users=set())
        assert not result["evaluated"]
        with session_factory() as db:
            ledger = db.get(BotRun, 1).raw_state["wall_reclaim"]
            assert ledger["used"] == (["C:501"] if filled else [])
            assert ledger["until"] == (NOW.timestamp()+126 if filled else 0)


def test_background_poll_still_waits_for_manual_position_without_latching(session_factory, monkeypatch):
    import app.bot_worker as worker
    from app.models import BotConfig
    from app.services.topbot_depth import feed

    _seed_run(session_factory, dry_run=False)
    with session_factory() as db:
        config = db.get(BotConfig, 1)
        config.strategy_type = "topbot_adaptive"
        config.strategy_params = {**PARAMS, "daily_pnl_limit": 800, "daily_loss_limit": 500}
        client = RecordingClient(positions=[dict(account_id=101, contract_id=config.contract_id,
                                                 signed_size=1, unrealized_pnl=-590)])
        db.commit()
    runtime = _runtime(session_factory)
    monkeypatch.setattr(worker, "_background_live_execution_enabled", lambda: True)
    monkeypatch.setattr(worker, "_evaluation_is_due", lambda *a, **k: True)
    monkeypatch.setattr(runtime, "_client_for_user", lambda owner: client)
    monkeypatch.setattr(feed, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(feed, "snapshot", lambda *a, **k: {"ready": False})
    monkeypatch.setattr(wall, "checkpoint", lambda *a, **k: None)
    monkeypatch.setattr(worker, "evaluate_bot_config", lambda *a, **k: pytest.fail("Account is occupied"))
    runtime._process_run(run_id=1, now=datetime.now(timezone.utc), startup_recovery=False,
                         blocked_accounts=set(), probe_provider=False, probed_users=set())
    state = guard.read("user-a", 101)
    assert state["has_open_position"] and state["trigger"] is None
    assert state["pnl"] == -590 and state["loss_pnl"] == 0 and state["loss_config_id"] == 1


def test_manual_open_loss_and_close_do_not_latch_or_release_exposure(db_session, config):
    client = RecordingClient(positions=[dict(account_id=9001, contract_id=CONTRACT_ID,
                                             signed_size=1, unrealized_pnl=-590)])
    client.trades = [trade("manual", -4, "BUY")]
    first = check(db_session, config, client)
    assert first["has_open_position"] and first["pnl"] == -590
    assert first["loss_pnl"] == 0 and first["trigger"] is None
    client.positions = []
    client.trades.append(trade("manual-close", -2, "SELL", -681))
    flat = check(db_session, config, client)
    assert flat["pnl"] == pytest.approx(-682.20)
    assert flat["loss_pnl"] == 0 and not flat["has_open_position"] and flat["trigger"] is None
    assert not client.close_position_calls and not client.place_order_calls


def test_manual_profit_cannot_mask_net_bot_loss_or_change_stop_evidence(db_session, config):
    attempt(db_session, config, "bot")
    attempt(db_session, config, "short", side="SELL")
    client = RecordingClient(trades=[
        trade("manual", -10, "BUY"), trade("manual-close", -9, "SELL", 650),
        trade("bot", -8, "BUY"), trade("manual-flatten", -7, "SELL", -250),
        trade("short", -6, "SELL"), trade("bracket", -5, "BUY", -248),
        trade("after", -4, "BUY"), trade("after-close", -3, "SELL", 40),
    ])
    state = check(db_session, config, client)
    assert state["loss_pnl"] == pytest.approx(-500.40)
    assert state["pnl"] > 0 and state["trigger"] == "daily_loss_limit_reached"
    assert guard.public_status(USER_A, 9001, now=NOW)["trigger_pnl"] == pytest.approx(-500.40)
    guard.observe(USER_A, 9001, 10, loss_config_id=config.id, loss_pnl=20, now=NOW+timedelta(seconds=1))
    saved = guard.public_status(USER_A, 9001, now=NOW+timedelta(seconds=2))
    assert saved["trigger_pnl"] == pytest.approx(-500.40) and saved["trigger_loss_config_id"] == config.id
    assert not check(db_session, config, client, NOW+timedelta(days=1))["trigger"]


def test_account_target_and_existing_account_stop_survive(db_session, config):
    manual = RecordingClient(trades=[trade("manual", -5, "BUY"), trade("target", -4, "SELL", 810)])
    assert check(db_session, config, manual)["trigger"] == "daily_profit_target_reached"
    tomorrow = NOW + timedelta(days=1)
    guard.observe(USER_A, 9001, -590, now=tomorrow)
    assert check(db_session, config, object(), tomorrow)["trigger"] == "daily_loss_limit_reached"
    saved = guard.public_status(USER_A, 9001, now=tomorrow)
    assert saved["trigger_pnl"] == -590 and not saved.get("trigger_loss_config_id")


@pytest.mark.parametrize("side,qty", [("BUY", 1), ("SELL", -1)])
def test_only_the_verified_open_bot_lot_counts(db_session, config, side, qty):
    attempt(db_session, config, "bot", side=side)
    client = RecordingClient(trades=[trade("bot", -3, side)], positions=[
        dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=qty, unrealized_pnl=-500),
        dict(account_id=9001, contract_id="OTHER", signed_size=1, unrealized_pnl=600)])
    state = check(db_session, config, client)
    assert state["pnl"] == 100 and state["loss_pnl"] == -500
    assert state["trigger"] == "daily_loss_limit_reached"


@pytest.mark.parametrize("fault", ["mixed", "missing", "wrong_side", "wrong_size", "unknown", "wrong_fill",
                                   "wrong_delivery", "duplicate_order", "manual_overlap", "changed_quantity",
                                   "fallback_id", "different_price"])
def test_unverified_bot_fills_fail_closed(db_session, config, fault):
    entry = attempt(db_session, config, "bot")
    client = RecordingClient(trades=[trade("bot", -5, "BUY")], positions=[
        dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=1, unrealized_pnl=-600)])
    if fault == "mixed":
        client.trades.append(trade("other", -4, "BUY"))
    if fault == "missing":
        client.trades = []
    if fault == "wrong_side":
        client.trades[0]["side"] = "SELL"
    if fault == "wrong_size":
        client.trades[0]["size"] = 2
    if fault == "unknown":
        entry.status = "submission_unknown"
    if fault == "wrong_fill":
        entry.raw_request = {"timeExit": {"runner": {"entry_fill_id": "different"}}}
    if fault == "wrong_delivery":
        client.trades[0]["contract_id"] = "OTHER"
    if fault == "duplicate_order":
        attempt(db_session, config, "bot")
    if fault == "manual_overlap":
        client.trades.append(trade("other", -6, "BUY"))
    if fault == "changed_quantity":
        client.positions[0]["signed_size"] = 2
    if fault == "fallback_id":
        client.trades[0]["raw_payload"] = {"id": "bot"}
    if fault == "different_price":
        client.positions[0]["average_price"] = 20005
    db_session.flush()
    with pytest.raises(ValueError):
        check(db_session, config, client)
    assert not guard.read(USER_A, 9001, now=NOW)["trigger"]


def test_owner_account_configuration_and_session_are_scoped(db_session, config):
    attempt(db_session, config, "mine")
    attempt(db_session, config, "foreign", user_id=USER_B)
    attempt(db_session, config, "other-account", account_id=9002)
    attempt(db_session, config, "dry", execution_mode="dry_run")
    attempt(db_session, config, "prior", created_at=NOW-timedelta(days=1))
    attempt(db_session, config, "blocked", status="blocked")
    attempt(db_session, config, "different-config", bot_config_id=None)
    pending = attempt(db_session, config, None, status="pending")
    scope = WallLoss.load(db_session, USER_A, 9001, config.id, NOW, exclude=pending.id)
    assert list(scope.entries) == ["mine"]
    with pytest.raises(ValueError, match="crossed sessions"):
        scope.pnl([], [], NOW+timedelta(days=1))
