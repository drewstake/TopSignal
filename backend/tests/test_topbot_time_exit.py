from datetime import datetime, timedelta, timezone

import pytest

from app.models import BotRuntimeLease
from app.services import bot_service, topbot_mathematical
from app.services.topbot_time_exit import pending_exits, process_time_exit
from test_bot_execution_safety import (
    USER_A, CONTRACT_ID, RecordingClient, _add_account_and_config,
    _patch_actionable_signal, db_session, open_exchange_session,
)


@pytest.fixture
def live_entry(db_session, monkeypatch, open_exchange_session):
    # Build an obligation that predates the reset, then verify exits with the
    # strategy disabled. This is a synthetic client and SQLite fixture only.
    from app.services import topbot_strategy
    monkeypatch.setattr(topbot_strategy, "CONFIGURED", True)
    for key in ("TOPSIGNAL_LIVE_EXECUTION_ENABLED", "TOPSIGNAL_BOT_WORKER_ENABLED",
                "TOPSIGNAL_BOT_WORKER_ALLOW_LIVE_EXECUTION"):
        monkeypatch.setenv(key, "true")
    monkeypatch.setattr(bot_service, "running_under_tests", lambda: False)
    monkeypatch.setattr("app.services.topbot_session.entry_boundary_reason", lambda *a, **kw: None)
    account, config = _add_account_and_config(db_session, execution_mode="live", enabled=False)
    config.strategy_type = "topbot_adaptive"
    config.strategy_params = dict(topbot_mathematical.RULES)
    config.cooldown_seconds = 300
    db_session.commit()
    _patch_actionable_signal(monkeypatch, raw_payload={
        "signal_category": "entry", "target_position_qty": 1,
        "stop_loss": 97, "take_profit": 107, "entry_price": 101,
        "live_routing_allowed": True,
    })
    client = RecordingClient()
    # Seed an already-submitted legacy obligation. New production entries must
    # never reopen the retired model merely to exercise exit recovery.
    from types import SimpleNamespace
    from app.models import BotRun, BotOrderAttempt
    from app.services.topbot_time_exit import exit_plan
    config.enabled = True
    run = BotRun(user_id=USER_A, bot_config_id=config.id, account_id=config.account_id,
                 status="running", dry_run=False,
                 raw_state={"continuous": True, "live_routing_confirmed": True})
    db_session.add(run); db_session.flush()
    entry = BotOrderAttempt(user_id=USER_A, bot_config_id=config.id, bot_run_id=run.id,
        account_id=config.account_id, contract_id=CONTRACT_ID, execution_mode="live", side="BUY",
        order_type="market", size=1, status="submitted", provider_order_id="provider-order-1",
        raw_request={"customTag": "topsignal-legacy-test", "timeExit": exit_plan(),
                     "stopLossBracket": {"ticks":16,"type":4}, "takeProfitBracket":{"ticks":24,"type":1}},
        raw_response={"accepted":True})
    db_session.add(entry); db_session.commit()
    client.trades = [dict(account_id=9001, contract_id=CONTRACT_ID, order_id=entry.provider_order_id,
                          side="BUY", timestamp=bot_service._as_utc(entry.created_at), source_trade_id="fill",
                          size=1, price=101, fees=.5, voided=False)]
    client.place_order(account_id=config.account_id,contract_id=CONTRACT_ID,size=1,side=0)
    result = SimpleNamespace(config=config, run=run, order_attempt=entry)
    monkeypatch.setattr(topbot_strategy, "CONFIGURED", False)
    return result, client


def lease(db):
    now = datetime.now(timezone.utc)
    if db.query(BotRuntimeLease).filter_by(lease_name="test-time-exits").first() is None:
        db.add(BotRuntimeLease(lease_name="test-time-exits", owner_id="test-worker",
                              acquired_at=now, heartbeat_at=now, expires_at=now + timedelta(minutes=2)))
    db.commit()
    return bot_service.BotWorkerLeaseToken(
        lease_name="test-time-exits", owner_id="test-worker", lease_ttl_seconds=45,
        mutation_allowed=lambda: True,
    )


def due(entry):
    return datetime.fromisoformat(entry.raw_request["timeExit"]["deadline"])


@pytest.mark.parametrize("first,last,identity,closes,completed", [
    (1, -1, "original", 0, False),
    (1, 2, "original", 0, False),
    (1, 0, None, 0, True),
    (0, 1, "new", 0, False),
    (1, 1, "replacement", 0, False),
    (1, 1, None, 0, False),
    (1, 1, "original", 1, True),
])
def test_ordinary_exit_rechecks_identity_at_close(db_session, live_entry, first, last, identity, closes, completed):
    result, client = live_entry
    entry = result.order_attempt
    row = dict(account_id=9001, contract_id=CONTRACT_ID, id="original", signed_size=first)
    client.positions = [row] if first else []
    client.open_orders = [protective_stop()] if first else []
    read = client.search_open_positions
    reads = []

    def positions(**kwargs):
        if len(reads) == 1:
            client.positions = [dict(row, id=identity, signed_size=last)] if last else []
        reads.append(kwargs)
        return read(**kwargs)

    client.search_open_positions = positions
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=lease(db_session), now=due(entry)) is completed
    assert len(reads) >= 2
    assert client.close_position_calls == [dict(account_id=9001, contract_id=CONTRACT_ID)] * closes
    assert client.cancel_order_calls == ([dict(account_id=9001, order_id="bracket")] if completed else [])
    if not completed:
        assert entry.raw_request["timeExit"]["last_error"]


@pytest.mark.parametrize("child", ["bracket", "unrelated", None])
def test_ordinary_exit_partial_requires_attributable_fills(db_session, live_entry, child):
    result, client = live_entry
    entry = result.order_attempt
    entry.size = 2
    client.trades[0]["size"] = 2
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, id="p", signed_size=2)]
    client.open_orders = [dict(protective_stop(), size=2)]
    read = client.search_open_positions
    reads = []

    def positions(**kwargs):
        if len(reads) == 1:
            client.positions[0]["signed_size"] = 1
            client.open_orders = [protective_stop()]
            if child:
                client.trades.append(dict(client.trades[0], source_trade_id="partial", size=1,
                                          order_id=child, side="SELL"))
        reads.append(kwargs)
        return read(**kwargs)

    client.search_open_positions = positions
    authorized = child == "bracket"
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=lease(db_session), now=due(entry)) is authorized
    assert client.close_position_calls == [dict(account_id=9001, contract_id=CONTRACT_ID)] * authorized
    assert client.cancel_order_calls == [dict(account_id=9001, order_id="bracket")] * authorized


def test_verified_emergency_retires_open_exit_authority(db_session, live_entry):
    result, client = live_entry
    entry = result.order_attempt
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=1)]
    client.open_orders = [protective_stop()]
    outcome = bot_service.emergency_flatten_account(db_session, user_id=USER_A, account_id=9001, client=client,
                                                    confirm_broker_flatten=True)
    assert outcome.confirmed_flat and entry.raw_request["timeExit"]["emergency_audit_id"] == outcome.audit_id
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=1)]
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=lease(db_session), now=due(entry))
    assert len(client.close_position_calls) == 1 and len(client.cancel_order_calls) == 1


@pytest.mark.parametrize("fault", ["missing", "synthetic", "unrelated", "opposing_rows"])
def test_missing_or_conflicting_execution_proof_preserves_protection(db_session, live_entry, fault):
    result, client = live_entry
    entry = result.order_attempt
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=1)]
    client.open_orders = [protective_stop()]
    if fault == "missing":
        client.trades = []
    if fault == "synthetic":
        client.trades[0]["raw_payload"] = {"id": entry.provider_order_id}
    if fault == "unrelated":
        client.trades[0]["order_id"] = "manual"
    if fault == "opposing_rows":
        client.positions.append(dict(client.positions[0], signed_size=-1, id="other"))
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=lease(db_session), now=due(entry))
    assert not client.close_position_calls and not client.cancel_order_calls
    assert entry.raw_request["timeExit"]["last_error"]


def test_ordinary_exit_leaves_unrelated_orders_alone(db_session, live_entry):
    result, client = live_entry
    entry = result.order_attempt
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, id="p", signed_size=1)]
    other = dict(protective_stop(), order_id="manual", parent_order_id="someone-else")
    client.open_orders = [protective_stop(), other]
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=lease(db_session), now=due(entry))
    assert client.close_position_calls == [dict(account_id=9001, contract_id=CONTRACT_ID)]
    assert client.cancel_order_calls == [dict(account_id=9001, order_id="bracket")]
    assert client.open_orders == [other]


def test_ordinary_exit_lost_ownership_at_dispatch(db_session, live_entry):
    from dataclasses import replace
    result, client = live_entry
    entry = result.order_attempt
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, id="p", signed_size=1)]
    client.open_orders = [protective_stop()]
    read = client.search_open_positions
    calls = []
    def observe(**kwargs):
        calls.append(kwargs)
        return read(**kwargs)
    client.search_open_positions = observe
    token = replace(lease(db_session), mutation_allowed=lambda: len(calls) < 2)
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=token, now=due(entry))
    assert len(calls) == 2
    assert not client.close_position_calls and not client.cancel_order_calls


def test_durable_exit_cancels_brackets_and_closes_even_after_run_stopped(db_session, live_entry):
    result, client = live_entry
    entry = result.order_attempt
    result.run.status = "stopped"
    result.config.enabled = False
    db_session.commit()
    token = lease(db_session)
    client.positions = [{"account_id": 9001, "contract_id": CONTRACT_ID, "signed_size": 1}]
    client.open_orders = [protective_stop()]
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=token, now=due(entry)-timedelta(seconds=1))
    assert client.close_position_calls == [] and client.cancel_order_calls == []
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=token, now=due(entry))
    db_session.commit()
    assert len(client.close_position_calls) == len(client.cancel_order_calls) == 1
    assert pending_exits(db_session).count() == 0
    assert entry.raw_request["timeExit"]["outcome"] == "verified_flat"
    # Entry outcome remains an entry audit; exit audit is separate and durable.
    assert entry.provider_order_id == "provider-order-1"
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=token, now=due(entry))
    assert len(client.close_position_calls) == 1


@pytest.mark.parametrize("fault", ["unknown_submission", "funded", "lost_lease", "unconfirmed_cancel"])
def test_exit_fails_closed_and_keeps_obligation(db_session, live_entry, fault):
    result, client = live_entry
    entry = result.order_attempt
    token = lease(db_session)
    client.positions = [{"account_id": 9001, "contract_id": CONTRACT_ID, "signed_size": 1}]
    if fault == "unknown_submission": entry.status = "submission_unknown"
    if fault == "funded": client.account_simulated = False
    if fault == "lost_lease":
        token = bot_service.BotWorkerLeaseToken(lease_name="test-time-exits", owner_id="other", lease_ttl_seconds=45)
    if fault == "unconfirmed_cancel":
        client.open_orders = [protective_stop()]
        client.cancel_order = lambda **kw: {"success": False}
    db_session.commit()
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=token, now=due(entry))
    assert len(client.close_position_calls) == (1 if fault == "unconfirmed_cancel" else 0)
    assert pending_exits(db_session).count() == 1


def test_flat_position_is_noop_and_unrelated_contract_is_untouched(db_session, live_entry):
    result, client = live_entry
    entry = result.order_attempt
    client.positions = [{"account_id": 9001, "contract_id": "OTHER", "signed_size": 1}]
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=lease(db_session), now=due(entry))
    assert client.close_position_calls == []
    assert len(client.positions) == 1


@pytest.fixture(params=["pending", "accounting", "review"])
def blocked_exit(live_entry, request, db_session):
    entry = live_entry[0].order_attempt
    entry.raw_request = {**entry.raw_request, "timeExit": dict(entry.raw_request["timeExit"], status=request.param)}
    db_session.commit()


def test_pending_obligation_blocks_next_entry(db_session, live_entry, monkeypatch, blocked_exit):
    result, client = live_entry
    _patch_actionable_signal(monkeypatch, candle_timestamp=datetime.now(timezone.utc), raw_payload={
        "signal_category": "entry", "target_position_qty": 1,
        "stop_loss": 97, "take_profit": 107, "entry_price": 101,
    })
    following = bot_service.evaluate_bot_config(
        db_session, user_id=USER_A, config=result.config, account=None, client=client,
        run=result.run, dry_run=False, confirm_live_order_routing=True,
        worker_lease_token=lease(db_session),
    )
    assert following.decision.action == "HOLD"
    assert following.decision.reason == "mathematical_exit_pending"
    assert following.run.status == "running" and following.config.enabled
    assert len(client.place_order_calls) == 1


def test_stopped_run_with_pending_exit_still_blocks_manual_tests(db_session, live_entry, blocked_exit):
    from app.services.manual_order_tests import _require_idle
    result, _ = live_entry
    result.config.enabled = False
    result.run.status = "stopped"
    db_session.flush()
    with pytest.raises(ValueError, match="timed bot exit is pending"):
        _require_idle(db_session, USER_A, result.config.account_id)


def test_roll_stops_run_explicitly_and_keeps_original_exit_obligation(db_session, live_entry, monkeypatch):
    from app.models import BotRiskEvent
    result, client = live_entry
    original = bot_service.fetch_candles_and_evaluate_strategy
    def rolled(*args, **kwargs):
        candles, signal = original(*args, **kwargs)
        candles[-1].contract_id = "CON.F.US.MNQ.Z26"
        return candles, signal
    monkeypatch.setattr(bot_service, "fetch_candles_and_evaluate_strategy", rolled)
    # The fixture uses M26. A newly resolved delivery must stop explicitly.
    following = bot_service.evaluate_bot_config(db_session, user_id=USER_A, config=result.config,
        account=None, client=client, run=result.run, dry_run=False, confirm_live_order_routing=True,
        worker_lease_token=lease(db_session))
    assert following.decision.action == "HOLD" and following.decision.reason == "contract_rolled"
    assert following.run.status == "blocked" and not following.config.enabled
    assert db_session.query(BotRiskEvent).filter_by(code="contract_rolled").count() == 1
    assert pending_exits(db_session).count() == 1 and len(client.place_order_calls) == 1


def test_worker_recovers_due_exit_without_rearming_or_fetching_candles(db_session, live_entry, monkeypatch):
    from sqlalchemy.orm import sessionmaker
    from app.bot_worker import BotWorkerRuntime, BotWorkerSettings

    result, client = live_entry
    entry = result.order_attempt
    request = dict(entry.raw_request)
    request["timeExit"] = {**request["timeExit"],
                           "deadline": (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()}
    entry.raw_request = request
    db_session.commit()
    client.positions = [{"account_id": 9001, "contract_id": CONTRACT_ID, "signed_size": 1}]
    monkeypatch.setattr(bot_service, "fetch_candles_and_evaluate_strategy", lambda *a, **kw: pytest.fail("no candles needed"))
    runtime = BotWorkerRuntime(
        session_factory=sessionmaker(bind=db_session.bind, expire_on_commit=False),
        client_factory=lambda *a, **kw: client, settings=BotWorkerSettings(enabled=True),
    )
    assert runtime._acquire_or_renew_lease()
    result_cycle = runtime._run_cycle(startup_recovery=True)
    db_session.expire_all()
    assert result_cycle["errors"] == 0
    assert result.run.status != "running"
    assert result.config.enabled is False
    assert len(client.close_position_calls) == 1
    assert len(client.place_order_calls) == 1
    assert pending_exits(db_session).count() == 0


def protective_stop():
    return {"account_id": 9001, "contract_id": CONTRACT_ID, "order_id": "bracket",
            "order_type": 4, "side": 1, "size": 1, "status": 1,
            "parent_order_id": "provider-order-1", "raw_payload": {"stopPrice": 97}}


def test_unknown_entry_escalates_once_without_resubmission(db_session, live_entry):
    from app.models import BotRiskEvent
    result, client = live_entry
    result.order_attempt.status = "submission_unknown"
    token = lease(db_session)
    for _ in range(4):
        assert not process_time_exit(db_session, entry_id=result.order_attempt.id, client=client,
                                     worker_lease_token=token, now=due(result.order_attempt))
    assert db_session.query(BotRiskEvent).filter_by(code="mathematical_entry_unresolved").count() == 1
    assert len(client.place_order_calls) == 1
    assert client.close_position_calls == []


def test_current_durable_attempt_does_not_block_itself_under_cooldown(db_session, live_entry):
    result, _ = live_entry
    entry = result.order_attempt
    now = bot_service._as_utc(entry.created_at) + timedelta(seconds=1)
    assert bot_service._cooldown_block(db_session, user_id=USER_A, config=result.config, now=now).code == "cooldown_after_entry"
    assert bot_service._cooldown_block(db_session, user_id=USER_A, config=result.config, now=now, ignore_order_attempt_id=entry.id) is None


def test_cancelled_remainder_does_not_discard_an_observed_fill(db_session, live_entry):
    result, client = live_entry
    entry = result.order_attempt
    entry.status = "cancelled"
    entry.raw_response = {"provider_order": {"fillVolume": 1}}
    client.positions = [{"account_id": 9001, "contract_id": CONTRACT_ID, "signed_size": 1}]
    client.open_orders = [protective_stop()]
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=lease(db_session), now=due(entry)-timedelta(seconds=1))
    assert pending_exits(db_session).count() == 1
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=lease(db_session), now=due(entry))
    assert len(client.close_position_calls) == 1


def test_exit_drift_includes_time_spent_verifying_the_close(db_session, live_entry, monkeypatch):
    result, client = live_entry
    ticks = iter([10.0, 12.0])
    monkeypatch.setattr("app.services.topbot_time_exit.perf_counter", lambda: next(ticks))
    client.positions = [{"account_id": 9001, "contract_id": CONTRACT_ID, "signed_size": 1}]
    assert process_time_exit(db_session, entry_id=result.order_attempt.id, client=client,
                             worker_lease_token=lease(db_session), now=due(result.order_attempt)+timedelta(seconds=1))
    assert result.order_attempt.raw_request["timeExit"]["exit_drift_seconds"] == 3


def test_failed_close_preserves_protective_stop(db_session, live_entry):
    result, client = live_entry
    client.positions = [{"account_id": 9001, "contract_id": CONTRACT_ID, "signed_size": 1}]
    client.open_orders = [protective_stop()]
    def failed_close(**kwargs):
        raise RuntimeError("broker unavailable")
    client.close_position = failed_close
    assert not process_time_exit(db_session, entry_id=result.order_attempt.id, client=client,
                                 worker_lease_token=lease(db_session), now=due(result.order_attempt))
    assert client.open_orders == [protective_stop()]
    assert not client.cancel_order_calls


def test_missing_bracket_flattens_before_deadline(db_session, live_entry):
    result, client = live_entry
    client.positions = [{"account_id": 9001, "contract_id": CONTRACT_ID, "signed_size": 1}]
    assert process_time_exit(db_session, entry_id=result.order_attempt.id, client=client,
                             worker_lease_token=lease(db_session), now=due(result.order_attempt)-timedelta(minutes=10))
    assert len(client.close_position_calls) == 1
    assert result.order_attempt.raw_request["timeExit"]["missing_stop_alerted_at"]


def test_pending_exit_prevents_deleting_its_config(db_session, live_entry, blocked_exit):
    result, _ = live_entry
    with pytest.raises(ValueError, match="timed Practice exit is pending"):
        bot_service.delete_bot_config(db_session, user_id=USER_A, bot_config_id=result.config.id)
    assert pending_exits(db_session).count() == 1


def test_failed_exit_records_warning_and_retries_only_after_backoff(db_session, live_entry):
    from app.models import BotRiskEvent

    result, client = live_entry
    entry = result.order_attempt
    token = lease(db_session)
    client.account_simulated = False
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=token, now=due(entry))
    db_session.commit()
    retry_at = datetime.fromisoformat(entry.raw_request["timeExit"]["retry_at"])
    assert db_session.query(BotRiskEvent).filter_by(code="mathematical_time_exit_pending").count() == 1
    client.account_simulated = True
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=token, now=retry_at-timedelta(seconds=1))
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=token, now=retry_at)
    assert pending_exits(db_session).count() == 0


def recovered_working_entry(db, result, client, *, status=1, filled=0):
    entry = result.order_attempt
    entry.status = "submission_unknown"
    entry.provider_order_id = None
    entry.size = 2
    entry.raw_request = {**entry.raw_request, "size": 2}
    order = {"account_id": entry.account_id, "contract_id": entry.contract_id,
             "order_id": "provider-order-1", "custom_tag": entry.raw_request["customTag"],
             "status": status, "raw_payload": {"fillVolume": filled}}
    client.orders = [order]
    client.trades = [dict(client.trades[0], size=filled)] if filled else []
    client.open_orders = [order, protective_stop()]
    client.positions = ([{"account_id": entry.account_id, "contract_id": entry.contract_id,
                          "signed_size": filled}] if filled else [])
    cancel = client.cancel_order

    def cancel_and_record(**kwargs):
        response = cancel(**kwargs)
        if kwargs["order_id"] == "provider-order-1":
            client.orders[0] = {**client.orders[0], "status": 3}
        return response
    client.cancel_order = cancel_and_record
    db.commit()
    return entry


@pytest.mark.parametrize("status", [1, 6])
@pytest.mark.parametrize("filled", [0, 1, 2])
def test_recovered_working_entry_exits_without_resubmitting(db_session, live_entry, status, filled):
    result, client = live_entry
    entry = recovered_working_entry(db_session, result, client, status=status, filled=filled)
    # The worker commits reconciliation before processing exits, including on restart.
    outcome = bot_service.reconcile_unresolved_order_attempts(
        db_session, user_id=entry.user_id, account_id=entry.account_id, client=client, now=due(entry))
    assert outcome.unresolved_count == 1
    db_session.commit()
    result.run.status = "stopped"
    result.config.enabled = False
    db_session.commit()
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=lease(db_session), now=due(entry))
    db_session.commit()
    assert client.cancel_order_calls[0]["order_id"] == "provider-order-1"
    assert len(client.close_position_calls) == (1 if filled else 0)
    assert len(client.place_order_calls) == 1
    assert entry.status == "cancelled"
    assert pending_exits(db_session).count() == 0


def test_working_entry_is_not_cancelled_before_deadline(db_session, live_entry):
    result, client = live_entry
    entry = recovered_working_entry(db_session, result, client)
    bot_service.reconcile_unresolved_order_attempts(db_session, user_id=entry.user_id,
        account_id=entry.account_id, client=client, now=due(entry)-timedelta(seconds=1))
    db_session.commit()
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
        worker_lease_token=lease(db_session), now=due(entry)-timedelta(seconds=1))
    assert not client.cancel_order_calls and not client.close_position_calls


@pytest.mark.parametrize("fault", ["duplicate_tag", "wrong_account", "wrong_contract", "wrong_id", "missing_tag", "lost_lease", "funded", "live_disabled"])
def test_recovered_entry_requires_identity_and_execution_fences(db_session, live_entry, monkeypatch, fault):
    result, client = live_entry
    entry = recovered_working_entry(db_session, result, client)
    token = lease(db_session)
    if fault == "duplicate_tag": client.orders.append(dict(client.orders[0]))
    if fault == "wrong_account": client.orders[0]["account_id"] = 9999
    if fault == "wrong_contract": client.orders[0]["contract_id"] = "OTHER"
    if fault == "wrong_id": entry.provider_order_id = "conflicting-id"
    if fault == "missing_tag": client.orders[0]["custom_tag"] = None
    if fault == "lost_lease": token = bot_service.BotWorkerLeaseToken(lease_name="test-time-exits", owner_id="other", lease_ttl_seconds=45)
    if fault == "funded": client.account_simulated = False
    if fault == "live_disabled": monkeypatch.setenv("TOPSIGNAL_LIVE_EXECUTION_ENABLED", "false")
    db_session.commit()
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=token, now=due(entry))
    assert not client.cancel_order_calls and not client.close_position_calls
    assert len(client.place_order_calls) == 1
    assert pending_exits(db_session).count() == 1


@pytest.mark.parametrize("lost_ack", [False, True])
def test_fill_racing_entry_cancellation_is_read_before_close(db_session, live_entry, lost_ack):
    result, client = live_entry
    entry = recovered_working_entry(db_session, result, client)
    cancel = client.cancel_order
    def race(**kwargs):
        response = cancel(**kwargs)
        if kwargs["order_id"] == entry.provider_order_id:
            client.orders[0] = {**client.orders[0], "status": 2, "raw_payload": {"fillVolume": 2}}
            client.trades = [dict(account_id=9001, contract_id=CONTRACT_ID, order_id=entry.provider_order_id,
                                  side="BUY", timestamp=due(entry), size=2, voided=False)]
            client.positions = [{"account_id": entry.account_id, "contract_id": entry.contract_id, "signed_size": 2}]
            if lost_ack: raise RuntimeError("lost cancel acknowledgement")
        return response
    client.cancel_order = race
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=lease(db_session), now=due(entry))
    assert len(client.close_position_calls) == 1
    assert len(client.place_order_calls) == 1


def test_uncertain_cancel_keeps_protection_and_retry_reads_before_mutating(db_session, live_entry):
    result, client = live_entry
    entry = recovered_working_entry(db_session, result, client, filled=1)
    token = lease(db_session)
    def timeout(**kwargs):
        client.cancel_order_calls.append(kwargs)
        raise RuntimeError("cancel response unavailable")
    client.cancel_order = timeout
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=token, now=due(entry))
    db_session.commit()
    assert client.open_orders[-1] == protective_stop()
    assert not client.close_position_calls
    assert entry.status == "submission_unknown"
    assert len(client.cancel_order_calls) == 1
    retry = datetime.fromisoformat(entry.raw_request["timeExit"]["retry_at"])
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=token, now=retry-timedelta(seconds=1))
    # Broker now confirms the original cancellation. Don't cancel that entry twice.
    client.orders[0] = {**client.orders[0], "status": 3}
    client.open_orders = []
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
                             worker_lease_token=token, now=retry)
    assert len(client.cancel_order_calls) == len(client.close_position_calls) == 1


def test_recovered_order_cannot_close_unattributed_position(db_session, live_entry):
    result, client = live_entry
    entry = recovered_working_entry(db_session, result, client, filled=0)
    client.positions = [{"account_id": entry.account_id, "contract_id": entry.contract_id, "signed_size": 1}]
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
                                 worker_lease_token=lease(db_session), now=due(entry))
    assert len(client.cancel_order_calls) == 1  # Only the exact entry, not its stop.
    assert client.open_orders == [protective_stop()]
    assert not client.close_position_calls
    assert pending_exits(db_session).count() == 1


def test_recovery_read_outage_preserves_exit_and_backs_off(db_session, live_entry):
    result, client = live_entry
    entry = recovered_working_entry(db_session, result, client, filled=1)
    token = lease(db_session)
    search = client.search_orders
    reads = []

    def unavailable(**kwargs):
        reads.append(kwargs)
        raise RuntimeError("order history unavailable")

    client.search_orders = unavailable
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
        worker_lease_token=token, now=due(entry))
    db_session.commit()
    db_session.expire_all()
    retry = datetime.fromisoformat(entry.raw_request["timeExit"]["retry_at"])
    assert retry == due(entry) + timedelta(seconds=10)
    assert not process_time_exit(db_session, entry_id=entry.id, client=client,
        worker_lease_token=token, now=retry-timedelta(seconds=1))
    assert len(reads) == 1
    assert not client.cancel_order_calls and not client.close_position_calls
    assert client.open_orders[-1] == protective_stop()
    assert pending_exits(db_session).count() == 1

    client.search_orders = search
    assert process_time_exit(db_session, entry_id=entry.id, client=client,
        worker_lease_token=token, now=retry)
    db_session.commit()
    assert len(client.cancel_order_calls) >= 1
    assert len(client.close_position_calls) == len(client.place_order_calls) == 1
    assert "reconciliation_error" not in entry.raw_request["timeExit"]


def test_protected_exit_becoming_due_during_preflight_is_verified_this_pass(db_session, live_entry):
    result, client = live_entry
    entry = result.order_attempt
    deadline = due(entry)
    clock = [deadline-timedelta(seconds=1)]
    client.positions = [{"account_id": 9001, "contract_id": CONTRACT_ID, "signed_size": 1}]
    client.open_orders = [protective_stop()]
    original = client.search_open_orders

    def delayed(**kwargs):
        clock[0] = deadline+timedelta(seconds=4)
        return original(**kwargs)

    client.search_open_orders = delayed
    assert process_time_exit(db_session, entry_id=entry.id, client=client, worker_lease_token=lease(db_session),
                             clock=lambda: clock[0])
    assert len(client.close_position_calls) == 1
    plan = entry.raw_request["timeExit"]
    assert plan["exit_drift_seconds"] == 4
    assert set(plan["timing_ms"]) == {"queue", "lock", "provider", "verification"}
    assert min(plan["timing_ms"].values()) >= 0
