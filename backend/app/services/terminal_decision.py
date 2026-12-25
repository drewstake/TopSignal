"""Passive Terminal reads. No broker calls or changes to the account guard."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

from . import topbot_audit, trade_progress_store as store
from .trade_progress import number, timestamp
from .trading_day import trading_day_key

MAX_AGE = 5
UNAVAILABLE = (KeyError, TypeError, ValueError, OSError, sqlite3.Error, AttributeError)


def fresh(stamp, now):
    at = timestamp(stamp)
    return at is not None and 0 <= now-at < MAX_AGE


def _room(owner, account, now):
    path, token = topbot_audit._journal(owner)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.2)) as db:
        if token is not None:
            topbot_audit.check_identity(db, token)
        row = db.execute("SELECT state FROM daily_profit_guard WHERE account=?", (account,)).fetchone()
    if not row:
        return None
    state = json.loads(row[0])
    limit, loss = number(state.get("loss_limit")), number(state.get("loss_pnl"))
    if (state.get("error") or limit is None or limit <= 0 or loss is None
            or state["trading_day"] != trading_day_key(datetime.fromtimestamp(now, timezone.utc))
            or not fresh(state["observed_at"], now)):
        return None
    return dict(scope="TopBot" if state.get("loss_config_id") is not None else "Account",
                limit=limit, remaining=round(limit+loss, 2), stopped=bool(state.get("triggered_at")),
                at=timestamp(state["observed_at"]))


def _position(owner, account, contract, now):
    with store.connect() as db:
        db.execute("BEGIN")
        row = db.execute("SELECT heartbeat,enabled,error FROM trade_progress_scopes WHERE owner=? AND account=?",
                         (owner, account)).fetchone()
        meta = db.execute("SELECT value FROM trade_progress_meta WHERE key=?",
                          (store.diagnostics_key(owner, account),)).fetchone()
        if not row or not row["enabled"] or row["error"] or not fresh(row["heartbeat"], now) or not meta:
            return None
        diag = json.loads(meta[0])
        active = db.execute("SELECT id,contract,state FROM trade_progress_positions "
                            "WHERE owner=? AND account=? AND ended IS NULL LIMIT 101", (owner, account)).fetchall()
        if (not diag["coverage_ready"] or not fresh(diag["observed_at"], now) or len(active) > 100
                or diag["active_positions"] != len(active) or diag["oldest_queued_seconds"] > 1):
            return None
        at = min(row["heartbeat"], diag["observed_at"])
        matches = [p for p in active if p["contract"] == contract]
        if not matches:
            return dict(at=at, quantity=0, average=None, pnl=0, other=len(active))
        if len(matches) != 1:
            return None
        state = json.loads(matches[0]["state"])
        latest = db.execute("SELECT payload FROM trade_progress_samples WHERE position=? ORDER BY id DESC LIMIT 1",
                            (matches[0]["id"],)).fetchone()
        if not latest:
            return None
        sample = json.loads(latest[0])
        qty = number(state["quantity"])
        if (not qty or not state.get("identity") or sample["issue"] or sample["contract"] != contract
                or str(sample["owner"]) != str(owner) or sample["account"] != account
                or sample["position_id"] != matches[0]["id"] or sample["quantity"] != abs(qty)
                or sample["direction"] != ("long" if qty > 0 else "short")
                or sample["average_entry"] != state["average_entry"] or not number(sample["average_entry"])
                or number(sample["unrealized_dollars"]) is None
                or not fresh(sample["ts"], now) or not fresh(sample["mark_timestamp"], now)):
            return None
        return dict(at=min(at, sample["ts"], sample["mark_timestamp"]), quantity=qty,
                    average=state["average_entry"], pnl=round(sample["unrealized_dollars"], 2),
                    other=len(active)-1, basis=sample.get("mark_basis"))


def decision(owner, account, contract):
    now = store.now()
    try:
        position = _position(owner, account, contract, now)
    except UNAVAILABLE:
        position = None
    try:
        room = _room(owner, account, now) if position else None
    except UNAVAILABLE:
        room = None
    return dict(account=account, contract=contract, server_time=now, position=position, room=room)


def scheduled(calendar):
    """A partial source can verify one event but cannot verify a quiet day."""
    from .market_event_providers import SOURCES
    now = calendar["as_of"]
    sources = {s["source"]: s for s in calendar["sources"] if s["status"] == "connected"}
    timed = []
    dates = []
    for event in calendar["events"]:
        source = sources.get(event["source"])
        at = event["scheduled_at"]
        if (not source or event["kind"] != "calendar" or event["state"] not in {"scheduled","awaiting_release"}
                or not at or event["available_at"] > now or not source["coverage_start"]
                or not source["coverage_end"] or not source["coverage_start"] <= at < source["coverage_end"]):
            continue
        expires = source["last_success_at"].timestamp() + SOURCES[event["source"]]["ttl_seconds"]
        info = dict(title=event["title"], source=source["label"], expires=expires)
        if event["time_precision"] == "date":
            if event["scheduled_date"] and (at >= now or (event["scheduled_end_at"] or at) > now):
                dates.append(dict(info, date=event["scheduled_date"]))
        elif event["time_precision"] == "exact" and at > now:
            timed.append(dict(info, at=at.timestamp()))
    return dict(as_of=now.timestamp(), timed=timed[:10], dates=dates[:10])
