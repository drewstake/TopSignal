"""Account/session profit stops, durable locally across runs and SQL rollbacks.

One bounded state row per account in the backed-up action journal. Only state
transitions add audit events. No broker mutation is performed by this module.
"""
from datetime import datetime, timezone
import json
import math
import sqlite3
from time import monotonic, perf_counter

from .topbot_audit import connection, location
from .trading_day import as_utc, trading_day_key

TARGET = 500.0
LOSS_LIMIT = 500.0
# In-flight observations can finish out of order in the worker process.
# Access under the same journal's BEGIN IMMEDIATE. This can only reject
# older observations, never authorize an entry or provide a P&L value.
_verified_at = {}
MESSAGES = {
    "daily_profit_target_reached": "Daily P&L reached +${target:g}. Close the TopBot position and pause entries until the next trading session.",
    "daily_loss_limit_reached": "Daily P&L reached -${loss_limit:g}. Close the TopBot position and pause entries until the next trading session.",
}


def _table(db):
    db.execute("CREATE TABLE IF NOT EXISTS daily_profit_guard(account INTEGER PRIMARY KEY, state TEXT NOT NULL)")


def _empty(now):
    return dict(trading_day=trading_day_key(now), target=TARGET, loss_limit=LOSS_LIMIT, arm_at=None, floor=None,
                armed=False, trigger=None, triggered_at=None, observed_at=None, pnl=None, peak_pnl=None, error=None)


def _current_policy(state, limit=TARGET):
    """Retire saved break-even latches without deleting historical audit events."""
    target, loss = limit if isinstance(limit, tuple) else (limit, limit)
    if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in (target, loss)):
        raise ValueError("Invalid daily P&L limit")
    state.update(target=target, loss_limit=loss, armed=False, arm_at=None, floor=None)
    if state.get("trigger") == "daily_profit_breakeven_stop":
        state.update(trigger=None, triggered_at=None)
    return state


def configured_limits(params):
    target = params.get("daily_pnl_limit", TARGET)
    return (target, params["daily_loss_limit"]) if "daily_loss_limit" in params else target


def read(owner, account_id, *, limit=TARGET, now=None):
    now = as_utc(now or datetime.now(timezone.utc))
    with connection(owner) as db:
        _table(db)
        row = db.execute("SELECT state FROM daily_profit_guard WHERE account=?", (int(account_id),)).fetchone()
    state = json.loads(row[0]) if row else _empty(now)
    if state["trading_day"] > trading_day_key(now):
        raise ValueError("Profit guard cannot move backwards to an older session")
    return _current_policy(state if state["trading_day"] == trading_day_key(now) else _empty(now), limit)


def observe(owner, account_id, pnl, *, limit=TARGET, now=None, has_open_position=None,
            loss_pnl=None, loss_config_id=None, verify_flat=False, marks=None):
    if isinstance(pnl, bool) or not isinstance(pnl, (float, int)) or not math.isfinite(pnl):
        raise ValueError("Daily profit protection requires finite complete account P&L")
    if loss_config_id is not None:
        if type(loss_pnl) not in (int, float) or not math.isfinite(loss_pnl):
            raise ValueError("The daily loss limit requires verified bot P&L")
    elif loss_pnl is not None:
        raise ValueError("Missing daily loss configuration")
    else:
        loss_pnl = pnl
    now = as_utc(now or datetime.now(timezone.utc))
    with connection(owner) as db:
        _table(db)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM daily_profit_guard WHERE account=?", (int(account_id),)).fetchone()
        state = json.loads(row[0]) if row else _empty(now)
        if marks is not None:
            marks["journal_lock_and_read"] = perf_counter()
        recorded = state.get("observed_at")
        recorded_at = as_utc(datetime.fromisoformat(recorded)) if recorded else None
        key = location(owner), int(account_id)
        day = trading_day_key(now)
        if state["trading_day"] > day or (recorded_at and recorded_at > now) or _verified_at.get(key, now) > now:
            raise ValueError("Out-of-order daily profit observation")
        if state["trading_day"] != day:
            state = _empty(now)
        state = _current_policy(state, limit)
        previous_trigger = state["trigger"]
        state.update(pnl=float(pnl), loss_pnl=float(loss_pnl), loss_config_id=loss_config_id,
                     observed_at=now.isoformat(), error=None, has_open_position=has_open_position,
                     peak_pnl=max(state["peak_pnl"] if state["peak_pnl"] is not None else pnl, pnl))
        if not state["trigger"]:
            if loss_pnl <= -state["loss_limit"]:
                state["trigger"] = "daily_loss_limit_reached"
            elif pnl >= state["target"]:
                state["trigger"] = "daily_profit_target_reached"
            if state["trigger"]:
                state["triggered_at"] = now.isoformat()
        # A signal wake can arrive between regular monitoring polls. Verify
        # the complete, freshly calculated state against the locked journal.
        # Only a timestamp-only repeat of a recent flat check may leave the
        # existing receipt untouched. Never advance its reported freshness.
        if (verify_flat and has_open_position is False and loss_config_id is not None
                and not state["trigger"] and recorded_at
                and (now - recorded_at).total_seconds() <= 10
                and json.dumps(dict(state, observed_at=recorded), allow_nan=False, separators=(",", ":")) == row[0]):
            _verified_at[key] = now
            if marks is not None:
                marks["flat_state_verified"] = perf_counter()
            return dict(state, observed_at=recorded)
        db.execute("INSERT INTO daily_profit_guard(account,state) VALUES(?,?) ON CONFLICT(account) DO UPDATE SET state=excluded.state",
                   (int(account_id), json.dumps(state, allow_nan=False, separators=(",", ":"))))
        if state["trigger"] != previous_trigger:
            # State and its explanation commit together, before any close order.
            db.execute("INSERT INTO events(account,at,kind,payload) VALUES(?,?,?,?)",
                       (int(account_id), now.isoformat(), "daily_profit_stop",
                        json.dumps(state, allow_nan=False, separators=(",", ":"))))
        if recorded_at and key in _verified_at and recorded_at >= _verified_at[key]:
            _verified_at.pop(key, None)
    return state


def risk_block(state):
    from .bot_risk import RiskBlock
    code = state.get("trigger")
    return RiskBlock(code=code, message=MESSAGES[code].format(**state)) if code in MESSAGES else None


def mark_unavailable(owner, account_id, *, now=None):
    """Keep any latch intact while showing a failed monitor read to the operator."""
    now = as_utc(now or datetime.now(timezone.utc))
    with connection(owner) as db:
        _table(db)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM daily_profit_guard WHERE account=?", (int(account_id),)).fetchone()
        state = json.loads(row[0]) if row else _empty(now)
        state["error"] = "Daily P&L could not be verified. New entries are paused; existing position protection continues."
        db.execute("INSERT INTO daily_profit_guard(account,state) VALUES(?,?) ON CONFLICT(account) DO UPDATE SET state=excluded.state",
                   (int(account_id), json.dumps(state, allow_nan=False)))


def poll(owner, account_id, contract_id, client, limit=TARGET, *, now=None, load_loss_scope=None, marks=None,
         verify_flat=False):
    """Read complete realized P&L, then fresh positions and executable quotes."""
    from . import bot_service as service
    from .topbot_depth import feed
    injected_clock = now is not None
    now = as_utc(now or datetime.now(timezone.utc))
    state = read(owner, account_id, limit=limit, now=now)
    if state["trigger"]:
        return state  # A latched close must not depend on another P&L request.
    started = monotonic()
    loss_scope = load_loss_scope(now) if load_loss_scope else None
    if load_loss_scope and (loss_scope is None or loss_scope.account_id != account_id):
        raise ValueError("Missing or mismatched bot loss scope")
    def position_signature(rows):
        if not isinstance(rows, list) or any(not isinstance(row, dict) or row.get("account_id") != account_id for row in rows):
            raise ValueError("Daily P&L position account mismatch or unavailable positions")
        return sorted((str(row.get("contract_id")), str(row.get("signed_size")), str(row.get("average_price")),
                       str(row.get("id", row.get("position_id")))) for row in rows)
    if marks is not None:
        marks["loss_scope"] = perf_counter()
    before = position_signature(client.search_open_positions(account_id=account_id))
    if marks is not None:
        marks["positions_before"] = perf_counter()
    realized_at = now if injected_clock else datetime.now(timezone.utc)
    fills = []
    realized, _, _ = service._fetch_account_daily_pnl(client, account_id=account_id, observed_at=realized_at,
                                                      fills=fills if loss_scope else None)
    if marks is not None:
        marks["trade_history"] = perf_counter()
    positions = client.search_open_positions(account_id=account_id)
    if marks is not None:
        marks["positions_after"] = perf_counter()
    if before != position_signature(positions):
        # Do not mistake a just-closed position's not-yet-read realized profit
        # for a return to zero, or double count a position changing into a fill.
        raise ValueError("Account positions changed during the daily P&L observation")
    quote = feed.snapshot(owner, contract_id, now=now if injected_clock else None)
    if marks is not None:
        marks["pnl_book"] = perf_counter()
    checked_at = now if injected_clock else datetime.now(timezone.utc)
    if monotonic() - started > 15 or trading_day_key(checked_at) != trading_day_key(now):
        raise ValueError("Daily P&L observation expired during provider reads")
    quote_at = quote.get("observed_at")
    quote_fresh = bool(quote.get("ready") and quote_at and
                      0 <= (checked_at - as_utc(datetime.fromisoformat(quote_at))).total_seconds() <= 2)
    total = realized
    marked = []
    has_open_position = False
    if not isinstance(positions, list):
        raise ValueError("Open positions are unavailable")
    for position in positions:
        if not isinstance(position, dict) or position.get("account_id") != account_id:
            raise ValueError("Daily P&L position account mismatch")
        size = service._finite_optional_float(position.get("signed_size"))
        if size is None or not position.get("contract_id"):
            raise ValueError("Daily P&L position metadata is incomplete")
        if size == 0:
            continue
        has_open_position = True
        unrealized = service._finite_optional_float(position.get("unrealized_pnl"))
        if unrealized is None and position["contract_id"] == contract_id and contract_id.startswith("CON.F.US.MNQ.") and quote_fresh:
            average = service._finite_optional_float(position.get("average_price"))
            mark = service._finite_optional_float(quote.get("bid" if size > 0 else "ask"))
            if average is not None and mark is not None and average > 0 and mark > 0:
                unrealized = (mark - average) * size * 2
        if unrealized is None:
            raise ValueError("Complete account unrealized P&L is unavailable")
        total += unrealized
        marked.append((position, unrealized))
    loss_pnl = loss_scope.pnl(fills, marked, checked_at) if loss_scope else None
    if marks is not None:
        marks["pnl_calculation"] = perf_counter()
    return observe(owner, account_id, total, limit=limit, now=checked_at, has_open_position=has_open_position,
                   loss_pnl=loss_pnl, loss_config_id=loss_scope.config_id if loss_scope else None,
                   verify_flat=verify_flat, marks=marks)


def _trigger_details(state):
    if state.get("trigger") == "daily_loss_limit_reached" and state.get("loss_config_id") is not None:
        return dict(trigger_pnl=state["loss_pnl"], trigger_loss_config_id=state["loss_config_id"])
    return dict(trigger_pnl=state["pnl"])


def public_status(owner, account_id, *, limit=TARGET, now=None):
    try:
        state = read(owner, account_id, now=now, limit=limit)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return {"available": False, "message": "Daily profit protection state is unavailable; new entries are blocked."}
    if state.get("triggered_at") and state["observed_at"] == state["triggered_at"]:
        state.update(_trigger_details(state))
    elif state.get("triggered_at"):
        # Later observations and settings edits can change the live state. The
        # transition event, including for existing stops, keeps the original P&L.
        try:
            with connection(owner) as db:
                event = db.execute(
                    "SELECT payload FROM events WHERE account=? AND kind='daily_profit_stop' AND at=? ORDER BY seq DESC LIMIT 1",
                    (int(account_id), state["triggered_at"]),
                ).fetchone()
            state.update(_trigger_details(json.loads(event[0])) if event else dict(trigger_pnl=None))
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            state["trigger_pnl"] = None
    return {**state, "available": True}


def stopped_account_snapshot(client, *, account_id, contract_id, state, pending_exit):
    """Display-only broker reads. A failed read cannot affect the latched stop."""
    from . import bot_service as service
    from .projectx_client import ProjectXClientError
    as_of = datetime.now(timezone.utc)
    try:
        realized, _, _ = service._fetch_account_daily_pnl(client, account_id=account_id, observed_at=as_of)
    except (ProjectXClientError, ValueError):
        realized = None
    position = "unknown"
    try:
        rows = client.search_open_positions(account_id=account_id)
        qty = service._provider_contract_position_qty(rows, account_id=account_id, contract_id=contract_id)
        position = "open" if rows else "flat"
        if qty and pending_exit:
            position = "exit_pending"
    except (ProjectXClientError, ValueError):
        pass
    if trading_day_key(datetime.now(timezone.utc)) != state["trading_day"] or trading_day_key(as_of) != state["trading_day"]:
        raise ValueError("Trading session changed")
    return dict(account_id=account_id, triggered_at=state["triggered_at"], as_of=as_of,
                position=position, realized_pnl=realized)
