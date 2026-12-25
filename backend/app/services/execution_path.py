"""Read-only flat-to-flat broker reconciliation and exact-delivery print replay."""
from collections import deque
from datetime import timedelta
from decimal import Decimal
import json
import re
import sqlite3
from threading import BoundedSemaphore
import zlib

from ..models import ProjectXTradeEvent as Trade
from . import trade_progress_store as store
from .instruments import build_point_value_lookup, load_instrument_specs
from .market_recording import BOUNDARIES, recorded_events
from .projectx_trades import _non_voided_trade_event_expr
from .trade_capture import recording_point_value
from .trade_progress import number, paired_quote, timestamp

_reader = BoundedSemaphore(1)
DELIVERY = re.compile(r"CON\.F\.US\.[A-Z0-9]+\.[FGHJKMNQUVXZ]\d{2}")


def _legs(db, owner, account, trade_id):
    scoped = db.query(Trade).filter(Trade.user_id == owner, Trade.account_id == account,
                                    _non_voided_trade_event_expr())
    close = scoped.filter(Trade.id == trade_id, Trade.pnl.isnot(None)).first()
    if close is None:
        return []
    # Walk forward so that a partial closing fill equal in size to the last
    # scale-in cannot be mistaken for a complete round trip.
    rows = scoped.filter(Trade.contract_id == close.contract_id,
                         Trade.trade_timestamp.between(close.trade_timestamp-timedelta(days=1),
                                                       close.trade_timestamp)).order_by(
        Trade.trade_timestamp.desc(), Trade.id.desc()).limit(1001).all()
    if len(rows) > 1000 or rows[0].id != trade_id:
        return [close]
    legs = []
    balance = 0
    for row in reversed(rows):
        if balance == 0:
            legs = []
        legs.append(row)
        balance += row.size if row.side == "BUY" else -row.size
        if row.pnl is not None and len(legs) == 1:
            # No opening lot in the bounded history. Never inherit its size.
            balance = 0
    return legs


def _fill(row):
    # Search history retains the provider commission in raw_payload even
    # when the normalized column was never populated. Count it once.
    raw = row.raw_payload if isinstance(row.raw_payload,dict) else {}
    commission = row.commissions if row.commissions is not None else raw.get("commissions")
    fee = row.fees if not raw or "fees" in raw else None
    return dict(id=str(row.source_trade_id or ""), order=str(row.order_id), side=row.side,
                ts=timestamp(row.trade_timestamp), quantity=float(row.size), price=float(row.price),
                fees=number(fee), commissions=number(commission), gross=number(row.pnl))


def _check_archive(owner, account, contract, fills, issues):
    start, end = fills[0]["ts"], fills[-1]["ts"]
    if not store.location().exists():
        issues.add("missing_recorded_fills")
        return
    with store.connect() as db:
        rows = db.execute("SELECT trade,payload FROM trade_progress_fills WHERE owner=? AND account=? "
                          "AND contract=? AND ts BETWEEN ? AND ? LIMIT 1001",
                          (owner, account, contract, start, end))
        observed = {key: json.loads(payload) for key, payload in rows}
    expected = {f["id"] for f in fills}
    if observed.keys() - expected:
        issues.add("additional_recorded_fills")
    for f in fills:
        r = observed.get(f["id"])
        if not r:
            issues.add("missing_recorded_fills")
        elif (r.get("revision_conflict") or r.get("voided") or r.get("contract") != contract
              or str(r.get("order_id")) != f["order"] or r.get("realized_dollars") != f["gross"]
              or any(r.get(k) != f[k] for k in ("quantity", "price", "ts", "fees", "commissions"))):
            issues.add("recorded_fill_conflict")
    positions = store.candidates(owner, account, contract, start, end)
    overlapping = [p for p in positions if p["opened"] < end and (p["ended"] is None or p["ended"] > start)]
    if len(overlapping) > 1 or any(p["opened"] < start-1 or p["ended"] is None or
                                 p["ended"] > end+16 or p["ended"] < end-1 for p in overlapping):
        issues.add("ambiguous_position")


def _book(fill, quotes):
    q = max((q for q in quotes if 0 <= fill["ts"]-q["timestamp"] <= 2 and q["received"] <= fill["ts"]),
            key=lambda q: (q["timestamp"], q["received"]), default=None)
    if q is None:
        return
    bid, ask, price = q["bid"], q["ask"], fill["price"]
    location = ("bid" if price == bid else "ask" if price == ask else
                "above ask" if price > ask else "below bid" if price < bid else "inside")
    fill.update(bid=bid, ask=ask, spread=round(ask-bid, 8), location=location,
                quote_age_ms=round((fill["ts"]-q["timestamp"])*1000))


def _tape(owner, contract, fills, issues):
    start, end = fills[0]["ts"], fills[-1]["ts"]
    last = None
    quotes = deque()
    pending = deque(fills)
    prints = []
    for received, row in recorded_events(owner, start-3, end+7):
        if row is not None and row["contract_id"] != contract:
            continue
        while pending and pending[0]["ts"] < received:
            _book(pending.popleft(), quotes)
        if last is None and received > start:
            issues.add("late_start")
        if last is not None and received-last > 5:
            issues.add("receipt_silence")
        last = received
        if row is None or row["kind"] in BOUNDARIES:
            issues.add("recording_gap")
            quotes.clear()
            continue
        payload = row["payload"]
        if payload.get("contractId", contract) != contract:
            issues.add("delivery_mismatch")
            continue
        ts = timestamp(row["provider_at"])
        timely = ts is not None and 0 <= received-ts <= 2
        if row["kind"] == "quote" and timely:
            quote = paired_quote(payload, ts, received)
            if quote and quote["ask"] > quote["bid"]:
                quotes.append(quote)
            else:
                quotes.clear()
            while quotes and received-quotes[0]["received"] > 2:
                quotes.popleft()
        if row["kind"] == "trade":
            price = number(payload.get("price"))
            if not timely or not price or price <= 0 or (number(payload.get("volume")) or 0) <= 0:
                issues.add("unreliable_print")
            elif start <= ts <= end:
                prints.append((ts, price))
        if received >= end+2:
            break
    if last is None or last < end+2:
        issues.add("missing_tail")
    if any("spread" not in f for f in fills):
        issues.add("quote_unavailable")
    if not prints:
        issues.add("no_recorded_prints")
    return sorted(prints, key=lambda p: p[0])


def _excursions(fills, prints, multiplier):
    # Mark all open lots plus realized cash. Fill prices are actual executions.
    # A print at exactly a transition has no provable ordering relative to it.
    cash = quantity = worst = best = 0
    ticks = deque(prints)
    for i, f in enumerate(fills):
        signed = f["quantity"] * (1 if f["side"] == "BUY" else -1)
        cash -= signed * f["price"]
        quantity += signed
        mark = cash + quantity * f["price"]
        worst, best = min(worst, mark), max(best, mark)
        if i+1 < len(fills):
            while ticks and ticks[0][0] < fills[i+1]["ts"]:
                at, px = ticks.popleft()
                if at > f["ts"]:
                    mark = cash + quantity * px
                    worst, best = min(worst, mark), max(best, mark)
    return round(worst*multiplier, 2), round(best*multiplier, 2)


def review(db, owner, account, trade_id):
    rows = _legs(db, owner, account, trade_id)
    if not rows:
        return None
    fills = [_fill(r) for r in rows]
    contract = rows[-1].contract_id
    issues = set()
    for r,f in zip(rows,fills):
        raw = r.raw_payload if isinstance(r.raw_payload,dict) else {}
        if (str(raw.get("accountId",account)) != str(account) or raw.get("contractId",contract) != contract
                or any(k in raw and number(raw[k]) != f[k] for k in ("fees","commissions"))):
            issues.add("broker_fields_conflict")
    result = dict(contract=contract, fills=fills, gross=None, net=None, fees=None, commissions=None,
                  mae=None, mfe=None, prints=0, eligible=False)
    def finish():
        return dict(result, issues=sorted(issues), eligible=not issues)

    close_side = rows[-1].side
    opened = sum(r.size for r in rows if r.pnl is None)
    closed = sum(r.size for r in rows if r.pnl is not None)
    result.update(opened=float(opened), closed=float(closed))
    if (rows[-1].id != trade_id or not DELIVERY.fullmatch(contract) or len(rows) > 1000
            or not opened or opened != closed or len({f["id"] for f in fills}) != len(rows)
            or any(not f["id"] or f["quantity"] <= 0 or f["price"] <= 0 or f["side"] not in {"BUY","SELL"}
                   or (f["side"] == close_side) != (f["gross"] is not None) for f in fills)
            or any(r.fee_scope != "per_side" for r in rows)
            or any(a["ts"] == b["ts"] and a["side"] != b["side"] for a,b in zip(fills,fills[1:]))):
        issues.add("ambiguous_or_partial_position")
        return finish()
    multiplier = recording_point_value(symbol=None, contract_id=contract,
                                        point_value_by_symbol=build_point_value_lookup(load_instrument_specs(db)))
    if not multiplier:
        issues.add("unknown_point_value")
        return finish()
    gross = sum(r.pnl for r in rows if r.pnl is not None)
    computed = sum(r.size*r.price*(1 if r.side == "SELL" else -1) for r in rows) * Decimal(str(multiplier))
    result.update(gross=float(gross), computed_gross=float(computed))
    if round(computed,2) != round(gross,2):
        issues.add("gross_mismatch")
    for component in ("fees", "commissions"):
        if any(f[component] is None for f in fills):
            issues.add("missing_"+component)
        else:
            result[component] = float(sum(Decimal(str(f[component])) for f in fills))
    if not issues:
        result["net"] = float(round(gross-Decimal(str(result["fees"]))-Decimal(str(result["commissions"])), 2))
    try:
        _check_archive(owner, account, contract, fills, issues)
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError):
        issues.add("recorder_unavailable")
    if not _reader.acquire(blocking=False):
        issues.add("reader_busy")
        return finish()
    try:
        prints = _tape(owner, contract, fills, issues)
        result["prints"] = len(prints)
        if prints:
            result["mae"], result["mfe"] = _excursions(fills, prints, multiplier)
    except TimeoutError:
        issues.add("review_limit")
    except (KeyError, ValueError, TypeError, AttributeError, OSError, EOFError, OverflowError, zlib.error):
        issues.add("invalid_recording")
    finally:
        _reader.release()
    return finish()
