"""One Eastern day of setup evidence, joined to authoritative order attempts."""
from datetime import datetime, time, timedelta, timezone
import sqlite3

from ..models import BotOrderAttempt
from .topbot_depth import feed
from .topbot_reclaim import REVISION
from .topbot_reclaim_log import read, writer
from .topbot_reclaim_review import identity
from .trading_day import TRADING_TZ


def _worker(scope, now):
    owner, account, config = scope
    result = writer.status(scope)
    with feed.lock:
        for (user, _), stream in feed.streams.items():
            if user != owner:
                continue
            detector = stream.get("reclaims", {}).get(account)
            if detector and detector.review and detector.review.scope[2] == config:
                if now - detector.touched <= 30:
                    result.update(heartbeat=detector.touched, sample=detector.last or None, reason=detector.reason)
    return result


def _attempts(db, scope, day):
    owner, account, config = scope
    start = datetime.combine(day, time.min, TRADING_TZ)
    end = start+timedelta(days=1)
    return db.query(BotOrderAttempt).filter_by(user_id=owner, account_id=account, bot_config_id=config).filter(
        BotOrderAttempt.created_at >= start.astimezone(timezone.utc),
        BotOrderAttempt.created_at < end.astimezone(timezone.utc),
        BotOrderAttempt.raw_request["strategySnapshot"]["rules"]["entry"]["revision"].as_string() == REVISION
    ).order_by(BotOrderAttempt.id).all()


def _actual(order):
    request = order.raw_request
    evidence = request.get("entryEvidence") or {}
    plan = request.get("timeExit") or {}
    runner = plan.get("runner") or {}
    actual = {k: runner[k] for k in (
        "stats_status", "entry_at", "exit_at", "entry_price", "exit_price", "fees_usd", "net_pnl_usd",
        "gross_points", "hold_seconds", "mfe_points", "mae_points", "coverage_complete", "exit_reason",
        "exit_reason_basis", "entry_fill_id", "exit_fill_id", "commission_basis") if k in runner}
    checks = {k: {field: (evidence.get(k) or {}).get(field) for field in
                  ("checked_at", "bid", "ask", "imbalance", "failed_checks")} for k in ("recheck", "pre_submit", "dispatch")}
    actual.update(order_id=order.id, decision_id=order.bot_decision_id, status=order.status,
                  quantity=float(order.size), checks=checks, exit_intent=plan.get("runner_exit_reason"),
                  strategy_version=request["strategySnapshot"].get("strategy_version_id"))
    return actual


def _classify(row, now):
    order = row.get("actual", {})
    gate = row.get("routing", {})
    codes = gate.get("codes") or []
    reason = ", ".join(codes) or gate.get("reason")
    if order.get("entry_at"):
        closed = order.get("stats_status") == "complete" and order.get("net_pnl_usd") is not None
        return ("closed" if closed else "filled"), order.get("exit_reason") or order.get("stats_status") or "awaiting_exit"
    if order:
        status = order["status"]
        failed = order["checks"]["dispatch"]["failed_checks"]
        if status in ("blocked", "rejected", "dry_run") or order.get("stats_status") == "not_filled":
            return "skipped", ", ".join(failed or []) or reason or status
        return "unresolved", status
    if reason:
        return ("unresolved" if reason in ("evaluation_error", "error", "submitted") else "skipped"), reason
    decision = row.get("decision", {}).get("reason")
    if decision and decision != "confirmed":
        return "skipped", decision
    if row.get("expiry"):
        return "skipped", row["expiry"]["reason"]
    if now-row["at"] < 35:
        return "pending", decision or "watching"
    return "unresolved", "missing_disposition" if decision else "interrupted"


def report(db, owner, account, config, day=None, *, now=None):
    now = now or datetime.now(timezone.utc)
    day = day or now.astimezone(TRADING_TZ).date()
    scope = str(owner), account, config
    rows = {}
    health = _worker(scope, now.timestamp())
    try:
        events = read(scope, day.isoformat())
    except (sqlite3.Error, OSError, ValueError):
        health["error"] = "history_unavailable"
        events = []
    outages = []
    previous = None
    dropped = 0
    for key, stage, at, data in events:
        if stage == "monitor":
            continue
        if stage == "pulse":
            if previous and at-previous > 90:
                outages.append(dict(at=previous, reason="Missing worker observations", until=at))
            previous = at
            dropped = max(dropped, data.get("dropped", 0))
            continue
        if stage == "coverage":
            if data.get("reason"):
                outages.append({"at": at, **data})
            continue
        row = rows.setdefault(key, dict(id=key, at=at))
        row[stage] = {**data, "at": at}
    for order in _attempts(db, scope, day):
        request = order.raw_request
        signal = (request.get("entryEvidence") or {}).get("signal") or {}
        s = signal.get("reclaim") or {}
        # Surface even a fill whose optional setup evidence is missing.
        key = identity(order.bot_run_id, s) if s.get("approach") else f"order/{order.id}"
        if "actual" in rows.get(key, {}):
            key = f"order/{order.id}"
        created = order.created_at
        at = s.get("approach") or (created if created.tzinfo else created.replace(tzinfo=timezone.utc)).timestamp()
        row = rows.setdefault(key, dict(id=key, at=at))
        if "approach" not in row:
            row["missing_approach"] = True
            row["approach"] = dict(contract=order.contract_id, run_id=order.bot_run_id,
                setup=s, params=request["strategySnapshot"]["rules"]["entry"],
                quote={k: signal.get(k) for k in ("bid", "ask", "bid_total", "ask_total", "imbalance")})
        row["actual"] = _actual(order)
    # Do not leave PostgreSQL transactions open during response serialization.
    db.rollback()
    for row in rows.values():
        if "approach" not in row:
            row["missing_approach"] = True
        row["status"], row["reason"] = _classify(row, now.timestamp())
        if row.get("decision", {}).get("recovered") and "simulation" not in row:
            decision = row["decision"]
            # Old observations had a two-minute time exit. New simulations can
            # remain in progress past the entry reservation through the close.
            until = decision.get("session_cutoff", decision["at"] + 120)
            row["simulation"] = {"status": "pending" if now.timestamp() < until + 10 else "interrupted"}
    return dict(account_id=account, config_id=config, day=day.isoformat(), health=health,
                last_observation=previous, losses_observed=dropped,
                interruptions=len(outages), latest_interruption=outages[-1] if outages else None,
                items=sorted(rows.values(), key=lambda r: r["at"], reverse=True))
