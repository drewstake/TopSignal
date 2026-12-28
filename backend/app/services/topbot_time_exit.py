"""Durable, contract-scoped exits for experimental Practice orders.

The obligation is attached to the entry audit before submission. It survives
stopping/restarting a run and does not depend on candles or model availability.
The deadline is anchored to the decision close and clamped before session close.
"""
from datetime import datetime, timedelta, timezone
from copy import deepcopy
import math
from time import monotonic, perf_counter

from sqlalchemy import and_, column, select, text

from ..models import BotOrderAttempt, BotRiskEvent
from . import bot_exposure
from .bot_execution_safety import live_execution_environment_enabled


def _pending():
    return and_(
        BotOrderAttempt.execution_mode == "live",
        BotOrderAttempt.raw_request["timeExit"]["status"].as_string().in_(("pending", "accounting", "review")),
    )


def pending_exits(db):
    """All entry blockers. Only a pending obligation may manage exposure."""
    return db.query(BotOrderAttempt).filter(_pending())


class WorkerExitScan:
    """Avoid repeatedly parsing unchanged historical JSON in the worker loop.

    Each pass still reads *all* live row versions. Only an empty result can
    be reused, and only when the database proves the exact same rows are
    visible. Other callers (including final entry admission) always use the
    ordinary pending_exits query.
    """

    _versions = text("""
        SELECT pg_postmaster_start_time() AS started, current_database() AS db_name, current_user AS role_name,
               pg_snapshot_xmin(pg_current_snapshot())::text AS oldest,
               pg_snapshot_xmax(pg_current_snapshot())::text AS upper_bound,
               max(xmin::text::bigint) AS newest,
               array_agg(ROW(tableoid, id, xmin, ctid)::text ORDER BY id) AS versions
        FROM (SELECT tableoid, id, xmin, ctid FROM bot_order_attempts
              WHERE execution_mode = 'live' LIMIT 4097) AS live
    """).columns(*(column(k) for k in (
        "started", "db_name", "role_name", "oldest", "upper_bound", "newest", "versions"
    ))).subquery()

    def __init__(self):
        self._empty = None

    def load(self, db):
        prior, self._empty = self._empty, None
        if db.get_bind().dialect.name != "postgresql":
            return pending_exits(db).order_by(BotOrderAttempt.id).all()
        if prior and perf_counter() < prior[1]:
            if self._stamp(db.execute(select(self._versions)).one()) == prior[0]:
                self._empty = prior
                return []
        # Bind the empty-set proof and the versions to ONE statement
        # snapshot, even at READ COMMITTED. Never save a positive result.
        stmt = (select(self._versions, BotOrderAttempt).select_from(self._versions)
                .outerjoin(BotOrderAttempt, _pending()).order_by(BotOrderAttempt.id))
        result = db.execute(stmt).all()
        if result[0][-1] is not None:
            return [row[-1] for row in result]
        stamp = self._stamp(result[0][:-1])
        if stamp is not None:
            self._empty = stamp, perf_counter() + 60
        return []

    @staticmethod
    def _stamp(result):
        server, name, role, oldest, upper, newest, rows = result
        # Only compare committed versions below the oldest active xid.
        # Refuse comparisons across xid wrap, rewrites or large histories.
        if (rows and len(rows) <= 4096 and newest < int(oldest)
                and int(oldest) <= int(upper) < 2**32):
            return server, name, role, rows


def exit_plan(now=None, *, decision_at=None):
    now = now or datetime.now(timezone.utc)
    from .topbot_session import exit_deadline
    return {"status": "pending", "deadline": exit_deadline(now, decision_at=decision_at).isoformat(),
            "prepared_at": now.isoformat(), "decision_at": (decision_at or now).isoformat(),
            "horizon_minutes": 15, "attempts": 0, "reconciliation_cycles": 0}


def _protected_wall_cutoff(plan, snapshot, prepared):
    """Only a new, explicitly saved fixed-wall policy can outlive the entry window."""
    from . import topbot_reclaim as reclaim
    rules = snapshot.get("rules") or {}
    runner = plan["runner"]
    policy = runner.get("cutoff_policy")
    if (plan.get("hold_seconds") or runner.get("exit_mode") != "fixed"
            or policy not in ("equity_close", reclaim.POSITION_POLICY)
            or (rules.get("exit") or {}).get("cutoff_policy") != policy
            or not reclaim.selected(rules.get("entry"))):
        return None
    try:
        saved = datetime.fromisoformat(plan["session_cutoff"])
        reviewed = datetime.fromisoformat(plan["reviewed_entry_cutoff"])
        # Validate the recorded entry using its own window, including positions
        # from older releases. Today's entry policy never rewrites a saved exit.
        hours = reclaim.equity_window(prepared)
        safety_close = min(saved, reclaim.position_cutoff(prepared, policy=policy))
        if (saved.tzinfo is None or reviewed.tzinfo is None or reviewed > saved
                or plan["session_cutoff"] != snapshot.get("session_cutoff")
                or plan["reviewed_entry_cutoff"] != snapshot.get("reviewed_entry_cutoff")
                or not hours or prepared.timestamp() < hours[0]
                or prepared + timedelta(seconds=reclaim.LAST_ENTRY_BUFFER) > min(reviewed, safety_close)):
            return None
    except (KeyError, ValueError, TypeError):
        return None
    return min(reviewed, safety_close), safety_close


def _verified_bracket(runner):
    return all(runner.get(k) for k in ("entry_at", "confirmed_stop", "confirmed_target"))


def _read_entry_order(service, client, entry, now):
    orders = client.search_orders(
        account_id=entry.account_id,
        start=service._as_utc(entry.created_at) - timedelta(minutes=5), end=now,
    )
    return service._matching_reconciled_order(entry, orders)


def _record_entry_order(entry, order):
    entry.provider_order_id = str(order["order_id"]).strip()
    entry.raw_response = {"reconciled": True, "provider_order": order.get("raw_payload") or order}
    if order.get("status") in {2, 3, 4}:
        entry.status = "submitted" if order["status"] == 2 else "cancelled"
        entry.rejection_reason = None


def process_time_exit(db, *, entry_id, client, worker_lease_token, now=None, clock=None, queued_at=None):
    from . import bot_service as service

    started = perf_counter()
    admitted = monotonic()
    if clock is None and now is None:
        clock = lambda: datetime.now(timezone.utc)
    initial = service._as_utc(clock() if clock else now)

    def utc():
        return service._as_utc(clock()) if clock else initial

    timing = dict(queue=round(1000*max(0, admitted-queued_at), 3) if queued_at is not None else 0.,
                  lock=0., provider=0., verification=0.)

    def provider_read(operation, *args, **kwargs):
        before = monotonic()
        try:
            return operation(*args, **kwargs)
        finally:
            timing["provider"] += (monotonic()-before)*1000

    candidate = pending_exits(db).filter(BotOrderAttempt.id == entry_id).one_or_none()
    if candidate is None:
        return True
    # Match the evaluator's config/account/audit lock order. A stopped config
    # still owns its outstanding exit; it need not be re-armed to reduce risk.
    lock_started = monotonic()
    config = service._require_bot_config(db, user_id=candidate.user_id,
                                bot_config_id=candidate.bot_config_id, lock_for_update=True)
    account = service._require_owned_account(
        db, user_id=candidate.user_id, account_id=candidate.account_id,
        lock_for_update=True, refresh_from_database=True,
    )
    entry = pending_exits(db).filter(BotOrderAttempt.id == entry_id).populate_existing().with_for_update().one_or_none()
    if entry is None:
        return True
    timing["lock"] = (monotonic()-lock_started)*1000
    now = utc()
    request = dict(entry.raw_request)
    plan = dict(request["timeExit"])
    is_runner = isinstance(plan.get("runner"), dict)
    from .topbot_audit import record, scope, client_for, exit_evidence
    operation = f"exit:{entry.id}:{service._as_utc(entry.created_at).isoformat()}"
    if plan["status"] == "review":
        return False
    if plan["status"] == "pending":
        evidence, verified_at, close_id = exit_evidence(entry, operation)
        if evidence == "flat_verified":
            plan.update(outcome="verified_flat", completed_at=verified_at)
            if close_id:
                plan["audit"] = {"close_response": {"orderId": close_id}}
        if plan.get("outcome") == "verified_flat" and plan.get("completed_at"):
            plan["status"] = "accounting" if is_runner else "complete"
        elif (evidence == "exit_check" or plan.get("completed_at") or plan.get("outcome") == "verified_flat"
              or plan.get("last_error") == "Awaiting unambiguous broker exit fills"
              or (plan.get("audit") or {}).get("remaining_order_ids") == []
              and (plan.get("audit") or {}).get("position_after_close") == 0):
            plan.update(status="review", last_error="Uncertain previous exit verification. Review broker history.")
            db.add(BotRiskEvent(user_id=entry.user_id, bot_config_id=entry.bot_config_id,
                bot_run_id=entry.bot_run_id, account_id=entry.account_id, severity="critical",
                code="exit_review_required", message=plan["last_error"],
                raw_payload={"entry_order_attempt_id": entry.id}))
    extend_to = None
    if is_runner and plan["status"] == "pending":
        from .topbot_session import runner_window
        # Manage this entry using its saved hours, even after an account settings change.
        snapshot = request.get("strategySnapshot") or {}
        limits = snapshot.get("risk_limits") or {}
        trading_hours = (limits.get("trading_start_time"), limits.get("trading_end_time"))
        prepared = service._as_utc(datetime.fromisoformat(plan["prepared_at"]))
        opens, closes = runner_window(prepared, symbol=entry.contract_id, trading_hours=trading_hours)
        cutoff = prepared if prepared < opens else closes
        reviewed_window = _protected_wall_cutoff(plan, snapshot, prepared)
        if reviewed_window is not None:
            cutoff, protected_cutoff = reviewed_window
            # A restart must honor the saved position window only after a
            # verified fill and both owned children. Never defer reconciliation.
            if _verified_bracket(plan["runner"]):
                cutoff = protected_cutoff
            elif service._as_utc(datetime.fromisoformat(plan["deadline"])) == cutoff < protected_cutoff:
                extend_to = protected_cutoff
        if plan.get("hold_seconds") and cutoff < service._as_utc(datetime.fromisoformat(plan["session_cutoff"])):
            plan["session_cutoff"] = cutoff.isoformat()
        if cutoff < service._as_utc(datetime.fromisoformat(plan["deadline"])):
            plan["deadline"] = cutoff.isoformat()
        client = client_for(client, entry, reason="Position protection, reconciliation, or session exit")
        record(**scope(entry), kind="management_check", entry_status=entry.status, deadline=plan["deadline"])

    def save():
        plan["timing_ms"] = {key: round(value, 3) for key, value in timing.items()}
        # Keep the ORM's prior JSON snapshot independent of subsequent nested
        # plan edits, including the cancel audit and final retry/completion.
        entry.raw_request = {**request, "timeExit": deepcopy(plan)}
        db.flush()
        if is_runner:
            record(**scope(entry), kind="management_decision", state=plan.get("runner"),
                   status=plan.get("status"), reason=plan.get("last_error") or plan.get("runner_exit_reason")
                   or plan.get("outcome") or plan.get("runner", {}).get("decision_reason")
                   or plan.get("runner", {}).get("management_status") or "Awaiting broker reconciliation",
                   retry_at=plan.get("retry_at"), cycle_duration_ms=round((perf_counter()-started)*1000, 3))

    def account_fills():
        from .topbot_runner import finalize
        # If finalization fails halfway through, discard partial accounting
        # changes. The independent fill journal deduplicates replay after rollback.
        updated = deepcopy(plan)
        try:
            complete = finalize(entry, updated, client, now)
            plan.update(updated)
            if complete:
                plan["status"] = "complete"
                plan.pop("last_error", None)
                plan.pop("retry_at", None)
                return
            plan["last_error"] = "Awaiting unambiguous broker exit fills"
        except Exception as exc:
            plan["last_error"] = service.sanitize_error(exc, max_length=180)
        plan["retry_at"] = (now + timedelta(seconds=5)).isoformat()

    if plan["status"] != "pending":
        if plan["status"] == "accounting":
            if plan.get("retry_at") and now < service._as_utc(datetime.fromisoformat(plan["retry_at"])):
                return False
            account_fills()
        save()
        return plan["status"] == "complete"

    if plan.get("profit_stop_reason") == "daily_profit_breakeven_stop":
        plan.pop("profit_stop_reason")
        if plan.get("runner_exit_reason") == "daily_profit_breakeven_stop":
            plan.pop("runner_exit_reason")
        save()
    deadline = service._as_utc(datetime.fromisoformat(plan["deadline"]))
    if is_runner and live_execution_environment_enabled() and worker_lease_token is not None:
        from . import topbot_profit_guard, topbot_reclaim
        try:
            from .topbot_wall_loss import WallLoss
            def load_loss_scope(at):
                return WallLoss.load(db, entry.user_id, entry.account_id, entry.bot_config_id, at)
            guard = topbot_profit_guard.poll(entry.user_id, entry.account_id, entry.contract_id, client,
                                             topbot_profit_guard.configured_limits(config.strategy_params or {}),
                                             load_loss_scope=load_loss_scope if topbot_reclaim.selected(config.strategy_params) else None)
            if guard["trigger"]:
                plan["profit_stop_reason"] = guard["trigger"]
                plan["runner_exit_reason"] = guard["trigger"]
                save()
                # A daily stop can occur after entry hours. Cancel any remaining
                # scheduled dates independently of this position's saved exit.
                from .practice_session import end_schedule
                end_schedule(entry.bot_run_id)
            plan.pop("profit_monitor_error", None)
        except Exception:
            # Failed telemetry cannot disable the existing stop/session exits.
            plan["profit_monitor_error"] = "Daily P&L unavailable; existing protection continues"
            try:
                topbot_profit_guard.mark_unavailable(entry.user_id, entry.account_id)
            except Exception:
                pass
    now = utc()
    if plan.get("profit_stop_reason"):
        # Persisted exit intent also survives a session rollover during retries.
        deadline = min(deadline, now)
    if plan.get("retry_at") and now < service._as_utc(datetime.fromisoformat(plan["retry_at"])):
        return False
    recovered_entry = False
    working_entry = None
    # Keep the no-resubmission latch, but distinguish an unidentified submission
    # from an exact working order that can be cancelled after its deadline.
    # Read again here: an older reconciliation is not authorization to mutate.
    if (entry.status in {"pending", "submission_unknown"} and now >= deadline
            and live_execution_environment_enabled() and worker_lease_token is not None):
        try:
            order = provider_read(_read_entry_order, service, client, entry, now)
            now = utc()
            plan.pop("reconciliation_error", None)
            plan.pop("reconciliation_read_failures", None)
            if order is not None and order.get("status") in {1, 2, 3, 4, 6}:
                _record_entry_order(entry, order)
                recovered_entry = True
                if order["status"] in {1, 6}:
                    working_entry = order
        except Exception as exc:
            plan["reconciliation_error"] = service.sanitize_error(exc, max_length=180)
            failures = int(plan.get("reconciliation_read_failures", 0)) + 1
            plan["reconciliation_read_failures"] = failures
            plan["retry_at"] = (now + timedelta(seconds=min(300, 5 * 2 ** min(failures, 6)))).isoformat()

    # A rejected/blocked entry never created exposure. Unknown submissions must
    # be reconciled by the existing tagged-order reconciler before any close.
    if entry.status in {"rejected", "risk_blocked", "blocked", "error"}:
        plan.update(status="complete", outcome="entry_not_submitted")
        save()
        return True
    if entry.status not in {"submitted", "cancelled"} and working_entry is None:
        plan["reconciliation_cycles"] = int(plan.get("reconciliation_cycles", 0)) + 1
        if plan["reconciliation_cycles"] >= 3 and not plan.get("operator_alerted_at"):
            plan["operator_alerted_at"] = now.isoformat()
            db.add(BotRiskEvent(
                user_id=entry.user_id, bot_config_id=entry.bot_config_id,
                bot_run_id=entry.bot_run_id, account_id=entry.account_id, severity="critical",
                code="mathematical_entry_unresolved",
                message="Entry remains unresolved after three reconciliation cycles. Check the original broker tag and position; do not resubmit.",
                raw_payload={"entry_order_attempt_id": entry.id, "cycles": plan["reconciliation_cycles"]},
            ))
        save()
        return False
    if not live_execution_environment_enabled() or worker_lease_token is None:
        if is_runner:
            record(**scope(entry), kind="management_blocked", reason="Execution environment or worker lease unavailable")
        return False

    audit = service._BrokerActionAuditAttempt(raw_request={})
    prior_error = plan.get("last_error")
    plan.update(attempts=int(plan.get("attempts", 0)) + 1, last_attempt_at=now.isoformat())
    try:
        # Refresh only the owned account's authoritative classification. Never
        # infer Practice eligibility from its name or from a requested mode.
        accounts = provider_read(client.list_accounts, only_active_accounts=False)
        now = utc()
        provider = next((row for row in accounts if row.get("id") == entry.account_id), None)
        if provider is None:
            raise ValueError("Time exit requires verified simulated Practice classification.")
        simulated = provider.get("simulated")
        if isinstance(simulated, bool):
            account.provider_simulated = simulated
            # Provider freshness and the mutation lease use the actual wall
            # clock; `now` is the injected strategy/deadline clock.
            account.provider_classification_observed_at = datetime.now(timezone.utc)
        elif service._fresh_cached_account_automation_eligibility(account) is not True:
            raise ValueError("Time exit requires a fresh Practice-account classification.")
        if simulated is False:
            raise ValueError("Time exit is blocked for non-simulated accounts.")
        if provider.get("can_trade") is not True or provider.get("status") != "ACTIVE":
            raise ValueError("ProjectX has not confirmed this account is active and tradable.")
        if working_entry is not None:
            cancellation = {"order_id": entry.provider_order_id}
            plan["entry_cancellation"] = cancellation
            save()
            fence = service._ProviderMutationFence(
                db=db, token=worker_lease_token, user_id=entry.user_id, account_id=entry.account_id,
            )
            fence.require()
            try:
                response = client.cancel_order(account_id=entry.account_id, order_id=entry.provider_order_id)
                cancellation["response"] = response.get("raw_payload")
            except Exception as exc:
                cancellation["error"] = service.sanitize_error(exc, max_length=180)
            # Never infer cancellation from an acknowledgement or an empty
            # position. A fill can race cancellation; require a terminal order
            # read before closing anything, leaving protective stops intact.
            terminal = provider_read(_read_entry_order, service, client, entry, utc())
            if terminal is None or terminal.get("status") not in {2, 3, 4}:
                raise ValueError("Entry cancellation is unconfirmed; reconcile the original order before closing.")
            _record_entry_order(entry, terminal)
            cancellation["terminal_status"] = terminal["status"]
            if is_runner:
                record(**scope(entry), kind="entry_terminal_verified", order_id=entry.provider_order_id,
                       terminal_status=terminal["status"])
        positions = provider_read(client.search_open_positions, account_id=entry.account_id)
        now = utc()
        quantity = service._provider_contract_position_qty(
            positions,
            account_id=entry.account_id, contract_id=entry.contract_id,
        )
        expected_sign = 1 if entry.side == "BUY" else -1
        parent = bot_exposure.identifier(entry.provider_order_id)
        if not parent or parent != plan.setdefault("entry_order_id", parent):
            raise ValueError("Unverified entry order identity.")
        position = bot_exposure.identity(positions, entry.account_id, entry.contract_id)
        if (quantity * expected_sign < 0 or abs(quantity) > min(float(entry.size), plan.get("remaining", entry.size))
                or (quantity and position != plan.setdefault("position_identity", position))):
            raise ValueError("Position differs from the bot entry; manual reconciliation is required.")
        authority = bot_exposure.CloseAuthority(
            entry.account_id, entry.contract_id, quantity, position or plan.get("position_identity"),
            1 if expected_sign > 0 else 0, parent,
        )
        orders = []

        def verify_balance(amount):
            bot_exposure.verify_entry_balance(client, entry, plan, authority, amount,
                                              max(now, datetime.now(timezone.utc)), orders)
        if quantity and (entry.status == "cancelled" or recovered_entry):
            original = (entry.raw_response or {}).get("provider_order", {})
            filled = service._finite_optional_float(original.get("fillVolume"))
            if filled is None or filled < abs(quantity) or filled > float(entry.size):
                raise ValueError("Reconciled entry has no verified fill matching this exposure; manual reconciliation is required.")
        if quantity:
            from .topbot_runner import working_size
            two_contracts = is_runner and float(entry.size) == 2
            plan["position_observed_at"] = now.isoformat()
            orders = provider_read(client.search_open_orders, account_id=entry.account_id)
            provider_read(verify_balance, quantity)
            now = utc()
            opposite = 1 if entry.side == "BUY" else 0
            stops = [row for row in orders if row.get("account_id") == entry.account_id
                     and row.get("contract_id") == entry.contract_id
                     and row.get("order_type") == 4 and row.get("side") == opposite
                     and row.get("status") == 1 and row.get("parent_order_id") == str(entry.provider_order_id)
                     and isinstance(row.get("size"), (float, int))
                     and math.isfinite(row["size"])
                     and (working_size(row) > 0 if two_contracts else row["size"] == abs(quantity))
                     and isinstance((row.get("raw_payload") or {}).get("stopPrice"), (float, int))
                     and math.isfinite(row["raw_payload"]["stopPrice"]) and row["raw_payload"]["stopPrice"] > 0]
            if two_contracts and sum(working_size(row) for row in stops) != abs(quantity):
                stops = []
            if stops:
                plan["protection_verified_at"] = now.isoformat()
            elif not plan.get("missing_stop_alerted_at"):
                plan["missing_stop_alerted_at"] = now.isoformat()
                db.add(BotRiskEvent(
                    user_id=entry.user_id, bot_config_id=entry.bot_config_id,
                    bot_run_id=entry.bot_run_id, account_id=entry.account_id, severity="critical",
                    code="mathematical_protective_stop_missing",
                    message="No correctly sized protective stop was verified after entry. Flattening the bot position.",
                    raw_payload={"entry_order_attempt_id": entry.id},
                ))
            now = utc()
            if now < deadline and stops:
                flatten_runner = False
                if is_runner:
                    from .topbot_runner import manage
                    flatten_runner = manage(db, entry=entry, plan=plan, client=client, stops=stops,
                                            worker_lease_token=worker_lease_token, now=now, orders=orders,
                                            remaining=abs(quantity))
                    if plan.get("hold_seconds"):
                        deadline = service._as_utc(datetime.fromisoformat(plan["deadline"]))
                now = utc()
                if not flatten_runner and now < deadline:
                    # A successful fixed-bracket check verified both broker
                    # children before the entry deadline. Save this transition once.
                    if extend_to is not None and _verified_bracket(plan["runner"]):
                        plan["deadline"] = extend_to.isoformat()
                    save()
                    return False
            if is_runner and now >= deadline:
                timed = plan.get("hold_seconds") and plan["deadline"] != plan["session_cutoff"]
                plan["runner_exit_reason"] = plan.get("profit_stop_reason") or ("time_limit" if timed else "session_cutoff")
            elif is_runner and not stops:
                plan["runner_exit_reason"] = "missing_protective_stop"
        elif now < deadline and not plan.get("position_observed_at") and entry.status != "cancelled":
            # An accepted market order can still be settling. Zero exposure is
            # not proof that an unobserved entry has already exited.
            save()
            return False
        db.flush()
        if not quantity:
            plan["remaining"] = 0
        fence = service._ProviderMutationFence(
            db=db, token=worker_lease_token, user_id=entry.user_id, account_id=entry.account_id,
        )
        fence.require()
        if is_runner:
            record(**scope(entry), kind="flatten_decision", quantity=quantity,
                   reason=plan.get("runner_exit_reason") or "Reconcile flat position and remaining orders")
        # An interrupted verification is never permission to manage again.
        record(**scope(entry), kind="exit_check", operation=operation)
        verifying = monotonic()
        try:
            block = service._execute_verified_reduce_only_flatten(
                client=client, account_id=entry.account_id, contract_id=entry.contract_id,
                authority=authority, verify_partial=verify_balance,
                order_attempt=audit, before_provider_mutation=fence.require,
            )
        except service._ProviderMutationBlocked:
            record(**scope(entry), kind="exit_unconfirmed", operation=operation, reason="mutation_withheld")
            raise
        finally:
            timing["verification"] = (monotonic()-verifying)*1000
        plan["audit"] = audit.raw_response
        if audit.raw_response.get("position_after_close") == 0:
            plan["remaining"] = 0
        if block is None:
            observed_flat = utc() if clock else initial + timedelta(seconds=max(0, perf_counter() - started))
            plan.update(status="accounting" if is_runner else "complete",
                        outcome="verified_flat", completed_at=observed_flat.isoformat())
            close = audit.raw_response.get("close_response") or {}
            record(**scope(entry), kind="flat_verified", operation=operation,
                   observed_at=plan["completed_at"], close_order_id=close.get("orderId", close.get("order_id")),
                   reason="Broker position flat and remaining working orders cleared")
            plan["exit_observation_kind"] = "timed_close_verified" if quantity and now >= deadline else "protective_flatten_verified" if quantity else "already_flat_observed"
            plan["exit_drift_seconds"] = (observed_flat - deadline).total_seconds() if quantity and now >= deadline else None
            plan.pop("last_error", None)
            plan.pop("retry_at", None)
            if is_runner:
                account_fills()
        else:
            record(**scope(entry), kind="exit_unconfirmed", operation=operation, reason=block.code)
            plan["last_error"] = block.code
    except Exception as exc:
        # Leave the durable obligation pending and block new entries. Retry
        # re-reads broker state; it never blindly repeats an entry/close order.
        plan["last_error"] = service.sanitize_error(exc, max_length=180)
        plan["audit"] = audit.raw_response
    if plan.get("last_error"):
        delay = 5 if is_runner else min(300, 5 * 2 ** min(plan["attempts"], 6))
        plan["retry_at"] = (utc() + timedelta(seconds=delay)).isoformat()
    if plan.get("last_error") and prior_error is None:
        db.add(BotRiskEvent(
            user_id=entry.user_id, bot_config_id=entry.bot_config_id,
            bot_run_id=entry.bot_run_id, account_id=entry.account_id, severity="critical",
            code="mathematical_time_exit_pending",
            message="Position management needs reconciliation. New entries are blocked; check the position in ProjectX.",
            raw_payload={"entry_order_attempt_id": entry.id, "deadline": plan["deadline"],
                         "reason": plan["last_error"]},
        ))
    save()
    return plan["status"] == "complete"
