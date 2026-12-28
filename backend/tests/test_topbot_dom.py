from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import os

os.environ.setdefault("DATABASE_URL", "sqlite+pysqlite:///:memory:")

import pytest

from app.services import topbot_strategy as strategy, bot_service
from app.services.topbot_depth import DepthState, feed
from app.services.topbot_runner import desired_stop, runner_plan, finalize, manage
from app.services.topbot_session import runner_window
from app.services.topbot_time_exit import process_time_exit
from test_bot_execution_safety import USER_A, CONTRACT_ID, RecordingClient, _add_account_and_config, db_session, open_exchange_session
from test_topbot_time_exit import lease


def observation(now, imbalance=.2):
    return {"ready": True, "imbalance": imbalance, "bid_total": 1500, "ask_total": 1000,
            "bid": 20000., "ask": 20000.25, "observed_at": now.isoformat(),
            "episode_at": (now-timedelta(seconds=30)).isoformat(), "persistence_seconds": 30}


@pytest.mark.parametrize("imbalance,action,stop", [(.2,"SELL",20025),(-.2,"BUY",19975.25)])
def test_contrarian_directions_and_fixed_stop(imbalance, action, stop):
    now = datetime(2026, 11, 3, 15, tzinfo=timezone.utc)
    result = strategy.evaluate([], strategy_params=strategy.DEFAULTS, observation=observation(now, imbalance), now=now)
    assert result.action == action
    assert result.raw_payload["stop_loss"] == stop
    assert result.raw_payload["protective_stop_ticks"] == 100
    assert "take_profit" not in result.raw_payload


@pytest.mark.parametrize("patch", [{"ready": False}, {"imbalance": .09}, {"persistence_seconds": 29.9}, {"imbalance": 0}])
def test_nonqualifying_depth_holds(patch):
    now = datetime(2026, 11, 3, 15, tzinfo=timezone.utc)
    assert strategy.evaluate([], strategy_params=strategy.DEFAULTS,
        observation={**observation(now), **patch}, now=now).action == "HOLD"


def snapshot_event(at, sequence=1, bids=100, asks=100):
    return {"event": "snapshot", "data": {"contract_id": CONTRACT_ID, "sequence": sequence,
        "timestamp": at.isoformat(), "bids": [{"price":20000-i*.25,"size":15} for i in range(bids)],
        "asks": [{"price":20000.25+i*.25,"size":10} for i in range(asks)]}}


@pytest.mark.parametrize("heavy_side,action", [("bids", "BUY"), ("asks", "SELL")])
def test_stronger_entry_reading_uses_original_timer(heavy_side, action):
    now = datetime(2026, 11, 3, 15, tzinfo=timezone.utc)
    params = {**strategy.DEFAULTS, "entry_imbalance_threshold": .2, "imbalance_direction": "following",
              "exit_mode": "fixed", "take_profit_points": 37.5}
    state = DepthState(CONTRACT_ID, threshold=.1)
    for i in range(32):
        at = now + timedelta(seconds=i)
        event = snapshot_event(at, i + 1)
        for side in ("bids", "asks"):
            size = (13 if i < 31 else 15) if side == heavy_side else 10
            for level in event["data"][side]:
                level["size"] = size
        state.apply(event, at)
        if i == 30:
            reading = state.snapshot(at)
            assert reading["persistence_seconds"] == 30
            weak = strategy.evaluate([], strategy_params=params, observation=reading, now=at)
            assert weak.action == "HOLD" and weak.raw_payload["hold_reason"] == "imbalance_below_entry_threshold"
    reading = state.snapshot(at)
    assert abs(reading["imbalance"]) == .2 and reading["persistence_seconds"] == 31
    signal = strategy.evaluate([], strategy_params=params, observation=reading, now=at)
    assert signal.action == action
    assert signal.raw_payload["protective_stop_ticks"] == 100 and signal.raw_payload["take_profit_ticks"] == 150
    assert strategy.qualifying_action({**reading, "persistence_seconds": 29.9}, params) == "HOLD"


def test_depth_persistence_freshness_gaps_and_top100():
    now = datetime.now(timezone.utc)
    state = DepthState(CONTRACT_ID)
    for i in range(31): state.apply(snapshot_event(now+timedelta(seconds=i), i+1, 110, 110), now+timedelta(seconds=i))
    result = state.snapshot(now+timedelta(seconds=30))
    assert result["bid_total"] == 1500 and result["ask_total"] == 1000
    assert result["persistence_seconds"] == 30
    assert not state.snapshot(now+timedelta(seconds=33))["ready"]
    state.apply(snapshot_event(now+timedelta(seconds=34), 40), now+timedelta(seconds=34))
    assert state.snapshot(now+timedelta(seconds=34))["persistence_seconds"] == 0
    state.apply({"event":"state", "data":{"state":"reconnecting"}}, now)
    assert not state.snapshot(now)["ready"]


@pytest.mark.parametrize("bid_heavy", [True, False])
def test_level_count_changes_preserve_30_second_imbalance_and_allow_entry(bid_heavy):
    now = datetime(2026, 11, 3, 15, tzinfo=timezone.utc)
    state = DepthState(CONTRACT_ID)
    for i in range(31):
        at = now + timedelta(seconds=i)
        event = snapshot_event(at, i+1, bids=99 if i % 2 == 0 else 100, asks=100 if i % 2 == 0 else 99)
        if not bid_heavy:
            for row in event["data"]["asks"]: row["size"] = 25
        state.apply(event, at)
    result = state.snapshot(at)
    assert result["ready"] and result["bid_levels"] == 99
    assert result["persistence_seconds"] == 30
    assert result["qualification_reset"] is None
    signal = strategy.evaluate([], strategy_params=strategy.DEFAULTS, observation=result, now=at)
    assert signal.action == ("SELL" if bid_heavy else "BUY")


def test_level_deletion_and_replacement_do_not_restart_imbalance():
    now = datetime.now(timezone.utc)
    state = DepthState(CONTRACT_ID)
    for i in range(11):
        at = now + timedelta(seconds=i)
        state.apply(snapshot_event(at, i+1), at)
    removed_at = at + timedelta(milliseconds=10)
    state.apply({"event": "update", "data": {"contract_id": CONTRACT_ID, "sequence": 12,
        "timestamp": removed_at.isoformat(), "side": "ask", "price": 20025, "size": 0}}, removed_at)
    result = state.snapshot(removed_at)
    assert result["ready"] and result["ask_levels"] == 99
    assert result["persistence_seconds"] == 10.01
    assert result["qualification_reset"] is None
    recovered_at = removed_at + timedelta(milliseconds=10)
    state.apply(snapshot_event(recovered_at, 13), recovered_at)
    assert state.snapshot(recovered_at)["persistence_seconds"] == 10.02


@pytest.mark.parametrize("invalid", ["missing_bid", "missing_ask", "crossed"])
def test_invalid_book_still_resets_imbalance_and_blocks_entry(invalid):
    now = datetime(2026, 11, 3, 15, tzinfo=timezone.utc)
    state = DepthState(CONTRACT_ID)
    state.apply(snapshot_event(now), now)
    at = now + timedelta(seconds=1)
    event = snapshot_event(at, 2)
    if invalid == "crossed": event["data"]["bids"][0]["price"] = 20001
    else: event["data"]["bids" if invalid == "missing_bid" else "asks"] = []
    state.apply(event, at)
    result = state.snapshot(at)
    assert not result["ready"] and result["qualification_reset"]["reason"] == "invalid_book"
    assert state.episode_at is None
    assert strategy.evaluate([], observation=result, now=at).action == "HOLD"


@pytest.mark.parametrize("cause", ["below_threshold", "side_changed", "sequence_gap", "depth_gap", "provider_reset", "disconnected"])
def test_qualification_reset_reason_and_entry_duration(cause):
    now = datetime.now(timezone.utc)
    state = DepthState(CONTRACT_ID)
    state.apply(snapshot_event(now), now)
    at = now + timedelta(seconds=3 if cause == "depth_gap" else 1)
    event = snapshot_event(at, 3 if cause == "sequence_gap" else 2)
    if cause in {"below_threshold", "side_changed"}:
        for row in event["data"]["bids"]: row["size"] = 10 if cause == "below_threshold" else 5
    elif cause == "provider_reset": event["data"]["reset"] = True
    elif cause == "disconnected": event = {"event": "state", "data": {"state": "reconnecting"}}
    state.apply(event, at)
    result = state.snapshot(at)
    assert result["qualification_reset"]["reason"] == cause
    assert result.get("persistence_seconds", 0) == 0


@pytest.mark.parametrize("side,entry,mfe,current,expected", [
    ("BUY",20000,24.75,19975,19975), ("BUY",20000,25,19975,20000),
    ("BUY",20000,40,20000,20015), ("BUY",20000,30,20020,20020),
    ("SELL",20000,25,20025,20000), ("SELL",20000,40,20000,19985),
    ("SELL",20000,30,19980,19980)])
def test_trail_activation_and_never_widen(side,entry,mfe,current,expected):
    assert desired_stop(side,entry,mfe,current) == expected


def _arm_dom(db_session, monkeypatch, policy=None):
    def unexpected_context(*args, **kwargs):
        raise AssertionError("Optional context must not delay a DOM entry")
    monkeypatch.setattr("app.services.market_context_bundle.build_collected_context", unexpected_context)
    for key in ("TOPSIGNAL_LIVE_EXECUTION_ENABLED", "TOPSIGNAL_BOT_WORKER_ENABLED", "TOPSIGNAL_BOT_WORKER_ALLOW_LIVE_EXECUTION"):
        monkeypatch.setenv(key,"true")
    monkeypatch.setattr(bot_service,"running_under_tests",lambda:False)
    monkeypatch.setattr(feed,"ensure",lambda *a,**kw:None)
    now = datetime.now(timezone.utc)
    # These runner/order tests hold the session open independently of wall time.
    # The real cutoff and overnight behavior are covered by the risk-gate tests below.
    monkeypatch.setattr("app.services.topbot_session.runner_window",
                        lambda *a, **kw: (now - timedelta(hours=1), now + timedelta(hours=1)))
    monkeypatch.setattr("app.services.topbot_session.futures_session_is_open", lambda *a, **kw: True)
    observed = observation(now, .2 if policy == "following_bid" else -.2)
    observed.update(bid_levels=99, ask_levels=99)
    monkeypatch.setattr(feed,"snapshot",lambda *a,**kw:observed)
    account, config = _add_account_and_config(db_session, enabled=False, execution_mode="live")
    config.strategy_type = "topbot_adaptive"
    config.strategy_params = dict(strategy.DEFAULTS)
    if policy == "fixed":
        from app.services.trading_day import trading_day_key
        config.strategy_params = {**config.strategy_params, "fixed_bracket_session": trading_day_key(now)}
    elif policy == "persistent_fixed":
        config.strategy_params = {**config.strategy_params, "exit_mode": "fixed"}
    elif policy in ("following_bid", "following_ask", "custom_bracket"):
        config.strategy_params = {**config.strategy_params, "imbalance_direction": "following", "exit_mode": "fixed",
                                  "entry_contracts": 2, "daily_pnl_limit": 800}
        if policy == "custom_bracket":
            config.strategy_params.update(initial_stop_points=12.25, take_profit_points=32.5, daily_loss_limit=450)
        config.order_size = config.max_contracts = config.max_open_position = 2
        config.max_daily_loss = 800
    db_session.commit()
    client = RecordingClient()
    result = bot_service.start_bot_run(db_session,user_id=USER_A,bot_config_id=config.id,client=client,
                                     dry_run=False,confirm_live_order_routing=True,continuous=True)
    assert result.order_attempt is None  # Only the fenced worker may enter.
    return result, client, lease(db_session), observed


@pytest.fixture
def dom_entry(db_session, monkeypatch, open_exchange_session, request):
    policy = getattr(request, "param", None)
    result, client, token, _ = _arm_dom(db_session, monkeypatch, policy)
    config = result.config
    result = bot_service.evaluate_bot_config(db_session,user_id=USER_A,config=config,account=None,client=client,
        run=result.run,dry_run=False,confirm_live_order_routing=True,worker_lease_token=token)
    assert result.order_attempt is not None, [(r.code,r.message) for r in result.risk_events]
    expected = "blocked" if policy == "dispatch_reset" else "submitted"
    assert result.order_attempt.status == expected, [(r.code,r.message) for r in result.risk_events]
    db_session.commit()
    if expected == "submitted":
        entry = result.order_attempt
        client.trades = [dict(account_id=9001, contract_id=CONTRACT_ID, order_id=entry.provider_order_id,
                              side=entry.side, timestamp=bot_service._as_utc(entry.created_at),
                              source_trade_id="entry", size=entry.size, price=20000, fees=0,
                              commissions=0, voided=False, profit_and_loss=None)]
    return result, client, token


@pytest.mark.parametrize("contract,quantity", [(CONTRACT_ID, 3), (CONTRACT_ID, -3), ("CON.F.US.MES.Z26", 1)])
def test_position_opened_before_dispatch_waits_then_enters_when_flat(
    db_session, monkeypatch, open_exchange_session, contract, quantity,
):
    armed, client, token, depth = _arm_dom(db_session, monkeypatch, "following_bid")
    client.positions = [dict(account_id=9001, contract_id=contract, signed_size=quantity, unrealized_pnl=0)]

    def evaluate():
        return bot_service.evaluate_bot_config(
            db_session, user_id=USER_A, config=armed.config, account=None, client=client,
            run=armed.run, dry_run=False, confirm_live_order_routing=True, worker_lease_token=token,
        )

    waiting = evaluate()
    assert waiting.order_attempt.status == "blocked"
    assert "dom_entry_requires_flat" in {event.code for event in waiting.risk_events}
    assert waiting.order_attempt.raw_request["strategyOrderPlan"]["effective_order_size"] == 0
    assert armed.config.enabled and armed.run.status == "running"
    assert process_time_exit(db_session, entry_id=waiting.order_attempt.id, client=client, worker_lease_token=token)
    assert not (client.place_order_calls or client.cancel_order_calls or client.close_position_calls)
    db_session.commit()

    client.positions = []
    depth.update(observation(datetime.now(timezone.utc), .2))
    resumed = evaluate()
    assert resumed.order_attempt is not None, (resumed.decision.reason, [e.code for e in resumed.risk_events])
    assert resumed.order_attempt.status == "submitted"
    assert resumed.run.id == armed.run.id and len(client.place_order_calls) == 1


@pytest.fixture
def reset_after_entry_audit(monkeypatch):
    from app.services import topbot_audit as audit
    record = audit.record

    def record_then_reset(*args, **kwargs):
        seq = record(*args, **kwargs)
        if kwargs.get("kind") == "broker_request" and kwargs.get("action") == "place_order":
            prior = kwargs["entry_evidence"]["pre_submit"]
            # Same direction and above threshold again; the qualified episode ended.
            restarted = {**prior, "episode_at": prior["observed_at"], "persistence_seconds": 0.01}
            monkeypatch.setattr(feed, "snapshot", lambda *a, **kw: restarted)
        return seq

    monkeypatch.setattr(audit, "record", record_then_reset)


@pytest.mark.parametrize("dom_entry", ["dispatch_reset"], indirect=True)
def test_entry_reset_after_durable_intent_skips_order_and_keeps_run_active(reset_after_entry_audit, dom_entry):
    from app.services import topbot_audit as audit
    result, client, _ = dom_entry
    attempt = result.order_attempt
    assert client.place_order_calls == []
    assert attempt.provider_order_id is None and "submissionTiming" not in attempt.raw_request
    assert result.run.status == "running"
    assert [r.code for r in result.risk_events] == ["dom_signal_expired"]
    check = attempt.raw_request["entryEvidence"]["dispatch"]
    assert check["failed_checks"] == ["episode_changed", "persistence_too_short"]
    events = [e for e in audit.page(USER_A, attempt.account_id)["items"] if e["kind"].startswith("broker_")]
    assert [e["kind"] for e in events] == ["broker_request_withheld", "broker_request"]
    assert events[0]["operation"] == events[1]["operation"]
    assert events[0]["details"]["dispatch_check"] == check


def test_uninterrupted_signal_reaches_broker_once(dom_entry):
    result, client, _ = dom_entry
    evidence = result.order_attempt.raw_request["entryEvidence"]
    assert evidence["dispatch"]["failed_checks"] == []
    assert evidence["dispatch"]["episode_at"] == evidence["signal"]["episode_at"]
    assert len(client.place_order_calls) == 1
    assert client.place_order_calls[0]["submit_before"] == datetime.fromisoformat(result.order_attempt.raw_request["timeExit"]["deadline"])


@pytest.mark.parametrize("policy", ["following_bid", "following_ask"])
@pytest.mark.parametrize("pre_submit,dispatch,failed", [
    (.19, .20, ["pre_submit_imbalance_below_entry_threshold"]),
    (.20, .19, ["imbalance_below_entry_threshold"]),
    (.20, .20, []),
])
def test_strong_entry_requires_confirmation_before_broker_order(db_session, monkeypatch, open_exchange_session,
                                                                policy, pre_submit, dispatch, failed):
    armed, client, token, signal = _arm_dom(db_session, monkeypatch, policy)
    armed.config.strategy_params = {**armed.config.strategy_params, "entry_imbalance_threshold": .2, "take_profit_points": 37.5}
    db_session.commit()
    sign = 1 if policy == "following_bid" else -1
    submit = bot_service._submit_order_attempt

    def submit_with_recorded_readings(**kwargs):
        readings = iter(({**signal, "imbalance": sign * strength} for strength in (pre_submit, dispatch)))
        with monkeypatch.context() as patch:
            patch.setattr(feed, "snapshot", lambda *a, **kw: next(readings))
            return submit(**kwargs)

    monkeypatch.setattr(bot_service, "_submit_order_attempt", submit_with_recorded_readings)
    result = bot_service.evaluate_bot_config(db_session, user_id=USER_A, config=armed.config, account=None, client=client,
        run=armed.run, dry_run=False, confirm_live_order_routing=True, worker_lease_token=token)
    request = result.order_attempt.raw_request
    assert request["entryEvidence"]["dispatch"]["failed_checks"] == failed
    assert request["strategySnapshot"]["rules"]["entry"]["entry_imbalance_threshold"] == .2
    if failed:
        assert result.order_attempt.status == "blocked" and client.place_order_calls == []
    else:
        assert result.order_attempt.status == "submitted" and len(client.place_order_calls) == 1
        call = client.place_order_calls[0]
        assert call["stop_loss_bracket"] == {"ticks": 100, "type": 4}
        assert call["take_profit_bracket"] == {"ticks": 150, "type": 1}


def test_entry_withheld_after_cutoff_keeps_run_armed(db_session, monkeypatch, open_exchange_session):
    from app.services.projectx_client import OrderWindowClosed
    armed, client, token, _ = _arm_dom(db_session, monkeypatch)
    client.order_error = OrderWindowClosed("The entry window closed during authentication.")
    result = bot_service.evaluate_bot_config(db_session, user_id=USER_A, config=armed.config, account=None,
        client=client, run=armed.run, dry_run=False, confirm_live_order_routing=True, worker_lease_token=token)
    assert result.order_attempt.status == "blocked"
    assert result.config.enabled and result.run.status == "running"
    assert [event.code for event in result.risk_events] == ["outside_session"]
    assert result.order_attempt.raw_request["entryEvidence"]["dispatch"]["failed_checks"] == ["outside_session"]


@pytest.mark.parametrize("prepared_hour,end_time,cutoff_hour,cutoff_minute", [
    (15, "23:59", 19, 30), (6, "23:59", 6, 0), (6, "14:30", 19, 30),
])
def test_runner_closes_owned_position_at_saved_session_cutoff(db_session, dom_entry, monkeypatch,
                                                              prepared_hour, end_time, cutoff_hour, cutoff_minute):
    result, client, token = dom_entry
    entry = result.order_attempt
    prepared = datetime(2026, 12, 2, prepared_hour, tzinfo=timezone.utc)
    cutoff = prepared.replace(hour=cutoff_hour, minute=cutoff_minute)
    old_plan = {**entry.raw_request["timeExit"], "prepared_at": prepared.isoformat(),
                "deadline": prepared.replace(hour=21, minute=8).isoformat()}
    snapshot = entry.raw_request["strategySnapshot"]
    limits = {**snapshot["risk_limits"], "trading_start_time": "00:00", "trading_end_time": end_time}
    entry.raw_request = {**entry.raw_request, "timeExit": old_plan, "strategySnapshot": {**snapshot, "risk_limits": limits}}
    db_session.commit()
    monkeypatch.setattr("app.services.topbot_session.runner_window", runner_window)
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=1)]
    client.open_orders = [dict(order_id="123", account_id=9001, contract_id=CONTRACT_ID, order_type=4,
        side=1, status=1, parent_order_id=entry.provider_order_id, size=1, raw_payload={"stopPrice": 19975})]
    process_time_exit(db_session, entry_id=entry.id, client=client, worker_lease_token=token, now=cutoff)
    plan = entry.raw_request["timeExit"]
    assert datetime.fromisoformat(plan["deadline"]) == cutoff
    assert plan["runner_exit_reason"] == "session_cutoff"
    assert client.close_position_calls == [dict(account_id=9001, contract_id=CONTRACT_ID)]
    assert not client.positions and not client.open_orders


@pytest.mark.parametrize("case", ["protected", "missing_target", "missing_stop", "late", "legacy", "risk",
                                  "afternoon", "afternoon_missing_stop", "mismatch", "policy_mismatch",
                                  "take_profit", "initial_stop", "late_risk", "prior_regular"])
def test_reviewed_wall_position_deadline_requires_verified_protection(db_session, dom_entry, monkeypatch, case):
    from app.services import practice_session, topbot_profit_guard, topbot_reclaim, topbot_study
    result, client, token = dom_entry
    config, entry = result.config, result.order_attempt
    afternoon = case.startswith("afternoon") or case == "mismatch"
    prepared = datetime(2026, 12, 28, 20 if afternoon else 18, tzinfo=timezone.utc)
    end = prepared.replace(hour=19, minute=30)
    equity_close = prepared.replace(hour=21)
    close = equity_close if afternoon or case == "prior_regular" else equity_close + timedelta(minutes=7)
    monkeypatch.setattr("app.services.topbot_session.runner_window", runner_window)
    expiry = close if afternoon else end
    monkeypatch.setattr(practice_session, "reviewed_until", lambda config: expiry if case != "legacy" else None)
    monkeypatch.setattr(topbot_profit_guard, "poll", lambda *a, **kw: {"trigger": None})
    config.strategy_params = strategy.normalize_params({"revision": topbot_reclaim.REVISION,
                                                        "initial_stop_points": 50, "take_profit_points": 70})
    config.trading_end_time = "14:30"
    plan = runner_plan(prepared, exit_mode="fixed", params=config.strategy_params, config=config)
    if afternoon:
        # Current entries cannot use a later review. Reconstruct an existing
        # order from the prior version to check its saved management policy.
        assert "reviewed_entry_cutoff" not in plan and datetime.fromisoformat(plan["deadline"]) == end
        plan.update(deadline=close.isoformat(), reviewed_entry_cutoff=close.isoformat(),
                    session_cutoff=close.isoformat())
        plan["runner"]["cutoff_policy"] = "equity_close"
    if case == "prior_regular":
        plan["session_cutoff"] = equity_close.isoformat()
        plan["runner"]["cutoff_policy"] = "equity_close"
    snapshot = topbot_study.entry_snapshot(config, account=entry.account_id, contract=entry.contract_id,
                                           side=entry.side, quantity=1, plan=plan, now=prepared)
    assert datetime.fromisoformat(plan["deadline"]) == expiry
    assert snapshot["risk_limits"]["trading_end_time"] == ("16:00" if afternoon else "14:30")
    if case == "mismatch":
        snapshot["reviewed_entry_cutoff"] = end.isoformat()
    if case == "policy_mismatch":
        snapshot["rules"]["exit"]["cutoff_policy"] = "equity_close"
    assert datetime.fromisoformat(snapshot["session_cutoff"]) == (end if case == "legacy" else close)
    entry.raw_request = {**entry.raw_request, "timeExit": plan, "strategySnapshot": snapshot}
    entry.created_at = prepared
    client.trades[0]["timestamp"] = prepared
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=1)]
    child = dict(account_id=9001, contract_id=CONTRACT_ID, parent_order_id=entry.provider_order_id,
                 side=1, size=1, status=1)
    client.open_orders = [
        dict(child, order_id="stop", order_type=4, raw_payload={"stopPrice": 19950}),
        dict(child, order_id="target", order_type=1, raw_payload={"limitPrice": 20070}),
    ]
    if "missing_" in case:
        client.open_orders.pop(0 if case.endswith("missing_stop") else 1)
    db_session.commit()

    def check(at):
        process_time_exit(db_session, entry_id=entry.id, client=client, worker_lease_token=token, now=at)
        db_session.commit()
        return entry.raw_request["timeExit"]

    if case != "late":
        saved = check(prepared + timedelta(seconds=2))
        if "missing_" in case or case == "mismatch":
            assert client.close_position_calls and not client.positions
            assert datetime.fromisoformat(saved["deadline"]) == (end if case == "mismatch" else expiry)
            return
        assert not client.close_position_calls
        assert datetime.fromisoformat(saved["deadline"]) == (end if case in ("legacy", "policy_mismatch") else close)
    # Simulate an expired review, disarm and a fresh ORM read. Entry settings
    # must never be re-applied to an existing protected trade.
    monkeypatch.setattr(practice_session, "reviewed_until", lambda config: None)
    config.enabled = False
    db_session.commit()
    saved = check(prepared + timedelta(minutes=1) if afternoon else end)
    if case in ("protected", "risk", "late_risk", "afternoon", "prior_regular", "take_profit", "initial_stop"):
        assert not client.close_position_calls and len(client.open_orders) == 2
        assert saved["runner"]["confirmed_stop"] == 19950
        assert saved["runner"]["confirmed_target"] == 20070
        if close > equity_close and case != "risk":
            assert check(equity_close)["status"] == "pending"
            assert not client.close_position_calls and len(client.open_orders) == 2
        if case in ("take_profit", "initial_stop"):
            order, price = ("target", 20070) if case == "take_profit" else ("stop", 19950)
            at = equity_close + timedelta(minutes=4)
            client.positions, client.open_orders = [], []
            client.trades.append(dict(client.trades[0], side="SELL", source_trade_id="exit",
                                      order_id=order, price=price, timestamp=at))
            saved = check(at + timedelta(seconds=1))
            assert saved["runner"]["exit_reason"] == case
            assert not client.close_position_calls
            return
        if case in ("risk", "late_risk"):
            monkeypatch.setattr(topbot_profit_guard, "poll", lambda *a, **kw: {"trigger": "daily_loss_limit"})
            saved = check((end if case == "risk" else equity_close) + timedelta(minutes=1))
        else:
            assert check(close - timedelta(seconds=1))["status"] == "pending"
            assert not client.close_position_calls
            saved = check(close)
    assert saved["runner_exit_reason"] == ("daily_loss_limit" if case in ("risk", "late_risk") else "session_cutoff")
    assert client.close_position_calls == [dict(account_id=9001, contract_id=CONTRACT_ID)]
    assert not client.positions and not client.open_orders


@pytest.mark.parametrize("end_time", ["23:59", "14:30"])
@pytest.mark.parametrize("value,daytime,midnight", [
    ("2026-11-01T18:00", "outside_session", "outside_session"),
    ("2026-11-01T23:59:59", "outside_session", "outside_session"),
    ("2026-11-02T00:00", "outside_session", None),
    ("2026-11-02T02:00", "outside_session", None),
    ("2026-11-02T09:29:59", "outside_session", None),
    ("2026-11-02T09:30", None, None),
    ("2026-11-02T09:34", None, None),
    ("2026-11-02T14:29:59", None, None),
    ("2026-11-02T14:30", "outside_session", "outside_session"),
    ("2026-11-02T16:45", "outside_session", "outside_session"),
    ("2026-11-02T17:30", "exchange_session_closed", "exchange_session_closed"),
    ("2026-11-02T18:00", "outside_session", "outside_session"),
    ("2026-11-26T12:57:59", None, None),
    ("2026-11-26T12:58", "outside_session", "outside_session"),
    ("2026-11-07T00:00", "exchange_session_closed", "exchange_session_closed"),
    ("2026-11-07T10:00", "exchange_session_closed", "exchange_session_closed"),
])
def test_dom_entry_session_risk_gate(db_session, monkeypatch, value, daytime, midnight, end_time):
    from zoneinfo import ZoneInfo
    from app.services.trading_day import futures_session_is_open
    now = datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("America/New_York"))
    account, config = _add_account_and_config(db_session)
    config.strategy_type = "topbot_adaptive"
    config.strategy_params = dict(strategy.DEFAULTS)
    config.trading_start_time, config.trading_end_time = "00:00", end_time
    expected = midnight if end_time == "14:30" else daytime
    observed = observation(now, -.2)
    monkeypatch.setattr(feed, "snapshot", lambda *a, **kw: observed)
    monkeypatch.setattr(bot_service, "futures_session_is_open", futures_session_is_open)
    decision = SimpleNamespace(raw_payload={"depth_entry": observed})
    blocks = bot_service.evaluate_risk_gates(
        db_session, user_id=USER_A, config=config, account=account,
        latest_candle=None, contract_id=CONTRACT_ID, symbol="MNQ", action="BUY",
        dry_run=True, confirm_live_order_routing=False, decision=decision, now=now,
    )
    codes = {block.code for block in blocks}
    assert "outside_trading_session" not in codes
    assert "outside_research_session" not in codes
    assert "dom_signal_expired" not in codes
    assert "stale_market_data" not in codes
    if expected:
        assert expected in codes
    else:
        assert not codes, codes


def test_api_entry_has_only_25_point_stop_and_durable_runner(dom_entry):
    result, client, _ = dom_entry
    assert client.place_order_calls[0]["stop_loss_bracket"] == {"ticks":100,"type":4}
    assert client.place_order_calls[0].get("take_profit_bracket") is None
    assert result.order_attempt.raw_request["timeExit"]["runner"]["activation_points"] == 25
    assert result.analysis["collected_context"]["status"] == "not_collected"
    checks = result.decision.raw_payload["entry_checks"]
    assert checks["phase"] == "broker"
    assert checks["episode_at"] == result.decision.raw_payload["depth_entry"]["episode_at"]
    assert all(row["status"] == "passed" for row in checks["checks"])


def test_run_serialization_only_exposes_the_consumed_episode(dom_entry):
    from app.bot_schemas import BotRunOut, BotDecisionOut
    from app.services.bot_serialization import serialize_bot_run
    from app.services.bot_serialization import serialize_bot_decision
    result, _, _ = dom_entry
    result.run.raw_state = {"dom_episode_evaluated": "episode", "private_worker_state": "hidden"}
    run = BotRunOut.model_validate(serialize_bot_run(result.run)).model_dump()
    assert run["raw_state"] == {"dom_episode_evaluated": "episode"}
    result.decision.raw_payload = {**result.decision.raw_payload, "private_research": [1, 2, 3]}
    decision = BotDecisionOut.model_validate(serialize_bot_decision(result.decision)).model_dump()
    assert "private_research" not in decision["raw_payload"]
    assert decision["raw_payload"]["entry_checks"]["phase"] == "broker"
    assert list(decision["raw_payload"]["depth_entry"]) == ["episode_at"]


@pytest.mark.parametrize("tick_age,blocked", [(0.25, False), (3.0, True), (-0.25, True)])
def test_dom_risk_reads_clock_with_depth_after_database_work(db_session, monkeypatch, tick_age, blocked):
    from app.services import topbot_depth
    account, config = _add_account_and_config(db_session)
    config.strategy_type = "topbot_adaptive"
    config.strategy_params = dict(strategy.DEFAULTS)
    started = datetime(2026, 11, 2, 18, 0, tzinfo=timezone.utc)
    clock = [started]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz or timezone.utc)

    monkeypatch.setattr(bot_service, "datetime", Clock)
    monkeypatch.setattr(topbot_depth, "datetime", Clock)
    state = DepthState(CONTRACT_ID)
    for i in range(31):
        at = started - timedelta(seconds=30-i)
        state.apply(snapshot_event(at, i+1), at)
    decision = SimpleNamespace(raw_payload={"depth_entry": state.snapshot(started)})
    monkeypatch.setitem(feed.streams, (str(USER_A), CONTRACT_ID), {"state": state})

    def database_work(*args, **kwargs):
        # A fresh tick arrives while database/provider checks are in progress.
        tick_at = started + timedelta(seconds=.5)
        state.apply(snapshot_event(tick_at, 32), tick_at)
        assert not state.snapshot(started)["ready"]  # reproduces the old false rejection
        clock[0] = tick_at + timedelta(seconds=tick_age)
        return 0

    monkeypatch.setattr(bot_service, "_todays_account_net_pnl", database_work)
    blocks = bot_service.evaluate_risk_gates(db_session, user_id=USER_A, config=config, account=account,
        latest_candle=None, contract_id=CONTRACT_ID, symbol="MNQ", action="SELL",
        dry_run=True, confirm_live_order_routing=False, decision=decision)
    assert ("dom_signal_expired" in {b.code for b in blocks}) is blocked
    details = decision.raw_payload["depth_recheck"]
    assert details["checked_at"] == clock[0].isoformat()
    assert details["failed_checks"] == (["depth_unavailable"] if blocked else [])
    if not blocked:
        assert not blocks
        assert details["age_seconds"] == .25


@pytest.mark.parametrize("patch,reason", [
    ({"ready": False, "reason": "Depth disconnected or stale"}, "depth_unavailable"),
    ({"episode_at": None}, "no_qualifying_episode"),
    ({"episode_at": "2026-11-02T17:59:59+00:00"}, "episode_changed"),
    ({"imbalance": .09}, "imbalance_below_threshold"),
    ({"persistence_seconds": 29}, "persistence_too_short"),
    ({"imbalance": -.2}, "direction_changed"),
])
def test_dom_recheck_keeps_each_validity_fence_and_records_reason(db_session, monkeypatch, patch, reason):
    account, config = _add_account_and_config(db_session)
    config.strategy_type = "topbot_adaptive"
    config.strategy_params = dict(strategy.DEFAULTS)
    now = datetime(2026, 11, 2, 18, 0, tzinfo=timezone.utc)
    initial = observation(now)
    decision = SimpleNamespace(raw_payload={"depth_entry": initial})
    monkeypatch.setattr(feed, "snapshot", lambda *args, **kwargs: {**initial, **patch})
    blocks = bot_service.evaluate_risk_gates(db_session, user_id=USER_A, config=config, account=account,
        latest_candle=None, contract_id=CONTRACT_ID, symbol="MNQ", action="SELL",
        dry_run=True, confirm_live_order_routing=False, decision=decision, now=now)
    assert "dom_signal_expired" in {b.code for b in blocks}
    assert reason in decision.raw_payload["depth_recheck"]["failed_checks"]
    assert reason.replace("_", " ") in next(b.message for b in blocks if b.code == "dom_signal_expired")
    assert decision.raw_payload["depth_entry"] == initial


def test_dom_execution_still_rejects_depth_that_expires_after_the_signal(db_session, monkeypatch, open_exchange_session):
    monkeypatch.setattr("app.services.topbot_session.runner_entry_pause_reason", lambda *a, **kw: None)
    account, config = _add_account_and_config(db_session)
    config.strategy_type = "topbot_adaptive"
    config.strategy_params = dict(strategy.DEFAULTS)
    db_session.commit()
    now = datetime.now(timezone.utc)
    snapshots = iter([observation(now), {"ready": False, "reason": "depth_gap"}])
    monkeypatch.setattr(feed, "ensure", lambda *args, **kwargs: None)
    monkeypatch.setattr(feed, "snapshot", lambda *args, **kwargs: next(snapshots))
    client = RecordingClient()
    result = bot_service.evaluate_bot_config(db_session, user_id=USER_A, config=config,
        account=account, client=client, dry_run=True)
    assert result.decision.action == "SELL"
    assert result.status == "risk_blocked"
    assert "dom_signal_expired" in {event.code for event in result.risk_events}
    event = next(event for event in result.risk_events if event.code == "dom_signal_expired")
    assert event.raw_payload["depth_recheck"]["failed_checks"] == ["depth_unavailable"]
    assert event.raw_payload["depth_recheck"]["reason"] == "depth_gap"
    assert not client.place_order_calls

    checks = result.decision.raw_payload["entry_checks"]
    assert checks["phase"] == "preliminary"
    assert next(row for row in checks["checks"] if row["id"] == "signal")["status"] == "blocked"
    assert not any(row["status"] == "passed" for row in checks["checks"])


def test_same_episode_never_places_twice(db_session,dom_entry):
    result,client,token = dom_entry
    bot_service.evaluate_bot_config(db_session,user_id=USER_A,config=result.config,account=None,client=client,
        run=result.run,dry_run=False,confirm_live_order_routing=True,worker_lease_token=token)
    assert len(client.place_order_calls) == 1


def test_fill_stats_use_actual_fills_and_fees(monkeypatch):
    now = datetime.now(timezone.utc)
    entry = SimpleNamespace(id=1,user_id=USER_A,account_id=9001,contract_id=CONTRACT_ID,
                            provider_order_id="entry",side="BUY",size=1,created_at=now)
    client = RecordingClient(trades=[
        dict(account_id=9001,contract_id=CONTRACT_ID,order_id="entry",side="BUY",size=1,price=20000.25,
             timestamp=now,fees=.61,voided=False),
        dict(account_id=9001,contract_id=CONTRACT_ID,order_id="stop",side="SELL",size=1,price=20030.25,
             timestamp=now+timedelta(minutes=7),fees=.61,voided=False)])
    plan = runner_plan(now)
    assert finalize(entry,plan,client,now+timedelta(minutes=8))
    r = plan["runner"]
    assert r["hold_seconds"] == 420 and r["net_pnl_usd"] == pytest.approx(58.28)
    assert r["gross_points"] == 30 and r["fees_usd"] == 1.72


@pytest.mark.parametrize("status,complete,stats_status", [
    ("cancelled", True, "not_filled"), ("submitted", False, "awaiting_fill"),
])
def test_missing_fill_only_completes_for_verified_cancel(status, complete, stats_status):
    now = datetime.now(timezone.utc)
    entry = SimpleNamespace(id=1, user_id=USER_A, account_id=9001, contract_id=CONTRACT_ID,
                            provider_order_id="entry", side="BUY", size=1, created_at=now, status=status)
    plan = runner_plan(now)
    assert finalize(entry, plan, RecordingClient(trades=[]), now) is complete
    assert plan["runner"]["stats_status"] == stats_status
    assert "net_pnl_usd" not in plan["runner"]


def test_trail_modifies_owned_stop_in_place(db_session,dom_entry,monkeypatch):
    result,client,token=dom_entry
    entry=result.order_attempt
    now=datetime.now(timezone.utc)
    plan=entry.raw_request["timeExit"]
    plan["runner"].update(entry_at=now.isoformat(),entry_price=20000,side="BUY",mfe_points=40,mae_points=-2)
    stop={"order_id":"123","account_id":9001,"contract_id":CONTRACT_ID,"raw_payload":{"stopPrice":19975}}
    client.open_orders=[stop]
    calls=[]
    def modify(**kw):
        calls.append(kw); stop["raw_payload"]["stopPrice"]=kw["stop_price"]
    client.modify_stop_order=modify
    monkeypatch.setattr(feed,"snapshot",lambda *a,**kw:{**observation(now),"bid":20035,"ask":20035.25})
    assert not manage(db_session,entry=entry,plan=plan,client=client,stops=[stop],worker_lease_token=token,now=now)
    assert calls == [{"account_id":9001,"order_id":"123","stop_price":20015}]
    assert not client.cancel_order_calls
    assert plan["runner"]["confirmed_stop"] == 20015
    from app.services.topbot_audit import page
    events = page(USER_A, 9001)["items"]
    verified = next(e for e in events if e["kind"] == "stop_change_verified")
    requested = next(e for e in events if e["kind"] == "broker_request" and e["details"]["action"] == "modify_stop_order")
    assert verified["operation"] == requested["operation"]
    assert verified["details"]["old_stop"] == 19975
    assert verified["details"]["new_stop"] == 20015


@pytest.mark.parametrize("fault", ["funded", "lost_lease", "unknown_classification"])
def test_runner_never_mutates_without_practice_and_lease(db_session,dom_entry,fault):
    from app.services.topbot_time_exit import process_time_exit
    result,client,token=dom_entry
    entry=result.order_attempt
    client.positions=[{"account_id":9001,"contract_id":CONTRACT_ID,"signed_size":1}]
    if fault == "funded": client.account_simulated=False
    if fault == "unknown_classification":
        client.account_simulated=None
        from app.models import Account
        account=db_session.query(Account).filter_by(external_id="9001").one()
        account.provider_simulated=None
        account.provider_classification_observed_at=None
        db_session.commit()
    if fault == "lost_lease":
        token=bot_service.BotWorkerLeaseToken(lease_name="test-time-exits",owner_id="wrong",lease_ttl_seconds=45)
    assert not process_time_exit(db_session,entry_id=entry.id,client=client,worker_lease_token=token)
    assert client.close_position_calls == [] and client.cancel_order_calls == []


@pytest.mark.parametrize("restart", ["commit", "rollback", "fill_error", "legacy", "ambiguous"])
def test_flat_obligation_never_manages_a_later_position(db_session, dom_entry, monkeypatch, restart):
    from app.services import topbot_audit, topbot_runner
    from app.services.topbot_time_exit import WorkerExitScan, pending_exits
    from test_topbot_time_exit import lease
    result, client, token = dom_entry
    entry = result.order_attempt
    entry_id = entry.id
    at = datetime.now(timezone.utc) + timedelta(seconds=1)
    plan = dict(entry.raw_request["timeExit"], position_observed_at=at.isoformat())
    if restart in ("legacy", "ambiguous"):
        plan["completed_at"] = at.isoformat()
        if restart == "legacy":
            plan["outcome"] = "verified_flat"
    entry.raw_request = {**entry.raw_request, "timeExit": plan}
    db_session.commit()
    original = topbot_runner.finalize
    if restart == "fill_error":
        def unavailable(*args):
            raise TimeoutError("History offline")
        monkeypatch.setattr(topbot_runner, "finalize", unavailable)
    # The later trade is two simulated seconds after flat verification. Keep
    # the observation on that clock even if journal I/O takes longer on CI.
    assert not process_time_exit(db_session, entry_id=entry_id, client=client, worker_lease_token=token, clock=lambda: at)
    if restart == "rollback":
        db_session.rollback()
        operation = f"exit:{entry_id}:{bot_service._as_utc(entry.created_at).isoformat()}"
        evidence, verified_at, _ = topbot_audit.exit_evidence(entry, operation)
        assert evidence == "flat_verified" and datetime.fromisoformat(verified_at) == at
    else:
        assert entry.raw_request["timeExit"]["status"] == ("review" if restart == "ambiguous" else "accounting")
        db_session.commit()
    db_session.expire_all()
    assert [e.id for e in WorkerExitScan().load(db_session)] == [entry_id]
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=1, id="new")]
    client.open_orders = [dict(account_id=9001, contract_id=CONTRACT_ID, order_id="new-stop")]
    def forbidden(**kwargs):
        pytest.fail("Accounting may read only historical broker data")
    client.list_accounts = client.search_open_positions = client.search_open_orders = forbidden
    client.close_position = client.cancel_order = client.modify_stop_order = client.place_order = forbidden
    monkeypatch.setattr(topbot_runner, "finalize", original)
    client.trades.append(dict(client.trades[0], side="SELL", source_trade_id="later",
                              order_id="new-sale", timestamp=at+timedelta(seconds=2)))
    token = lease(db_session)
    assert not process_time_exit(db_session, entry_id=entry_id, client=client, worker_lease_token=token,
                                 now=at+timedelta(seconds=10))
    db_session.commit()
    assert pending_exits(db_session).count() == 1
    from app.services.topbot_study_report import display_status
    status = display_status(topbot_runner.statistics_item(pending_exits(db_session).one()))
    assert status["label"] == ("Exit requires review" if restart == "ambiguous" else "Flat · awaiting fills")
    close = dict(client.trades[0], side="SELL", price=20010, source_trade_id="exit", order_id="old-stop",
                 timestamp=at-timedelta(milliseconds=100))
    client.trades.extend([close, dict(close)])
    for delay in [20, 30]:
        assert process_time_exit(db_session, entry_id=entry_id, client=client, worker_lease_token=token,
                                 now=at+timedelta(seconds=delay)) is (restart != "ambiguous")
        db_session.commit()
    fills = [e for e in topbot_audit.page(USER_A, 9001)["items"] if e["kind"] == "exit_fill_verified"]
    assert len(fills) == (0 if restart == "ambiguous" else 1)
    if fills:
        assert fills[0]["details"]["fill_id"] == "exit"
        assert not pending_exits(db_session).count()


def test_stats_scoped_to_owner_and_account(db_session,dom_entry):
    from app.services.topbot_runner import statistics
    result,_,_=dom_entry
    assert len(statistics(db_session,user_id=USER_A,account_id=9001)["items"]) == 1
    assert statistics(db_session,user_id=USER_A,account_id=9002)["items"] == []
    assert statistics(db_session,user_id="00000000-0000-0000-0000-000000000099",account_id=9001)["items"] == []


def test_restart_keeps_tighter_broker_stop(db_session,dom_entry,monkeypatch):
    result,client,token=dom_entry
    entry=result.order_attempt
    now=datetime.now(timezone.utc)
    plan=entry.raw_request["timeExit"]
    plan["runner"].update(entry_at=now.isoformat(),entry_price=20000,side="BUY",mfe_points=50,mae_points=-2)
    stop={"order_id":"123","account_id":9001,"contract_id":CONTRACT_ID,"raw_payload":{"stopPrice":20030}}
    client.modify_stop_order=lambda **kw: pytest.fail("Must not widen the existing broker stop")
    monkeypatch.setattr(feed,"snapshot",lambda *a,**kw:{**observation(now),"bid":20040,"ask":20040.25})
    assert not manage(db_session,entry=entry,plan=plan,client=client,stops=[stop],worker_lease_token=token,now=now)
    assert plan["runner"]["confirmed_stop"] == 20030
