"""Paired fixed-bracket MNQ shorts anchored to a verified broker fill."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import math
import re
import sqlite3
import zlib

from .recorded_signals import Bracket, CoverageEnd, LATENCY, ROUND_TURN, seed_before, simulated_fill, sweep_price
from .topbot_depth import DepthState, utc
from .topbot_replay_index import Capture

MODEL = "mnq-short-breakeven-25-v1"
MAX_GAP = timedelta(seconds=2)


def save_pair(owner, account, entry_id, result):
    from .topbot_study_store import connection
    payload = json.dumps(result, sort_keys=True, allow_nan=False)
    with connection(owner, write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS short_exit_pairs(account INTEGER, entry INTEGER,
                      model TEXT, hash TEXT, payload TEXT, PRIMARY KEY(account,entry,model))""")
        db.execute("INSERT OR IGNORE INTO short_exit_pairs VALUES(?,?,?,?,?)",
                   (account, entry_id, MODEL, sha256(payload.encode()).hexdigest(), payload))


def eligible(entry):
    return bool(entry.get("side") == "SELL" and entry.get("strategy_class") == "fixed"
            and entry.get("entry_at") and entry.get("entry_order_id")
            and (entry.get("entry_fill_ids") or entry.get("entry_fill_id"))
            and (entry.get("attempt_status") == "submitted" or
                 (entry.get("attempt_status") == "cancelled" and entry.get("terminal_partial_fill") is True))
            and re.fullmatch(r"CON\.F\.US\.MNQ\.[A-Z]\d{2}", entry.get("contract_id") or ""))


def fill_books(cap, contract, start, cutoff, quantity, progress=None):
    """Seek like recorded-signal replay. Require coverage across the broker fill itself."""
    book = DepthState(contract)
    anchor = seed_before(cap, contract, start.timestamp())
    index = anchor[2]
    previous = None
    preceding_quote = None
    seeded = False
    for batch, _, rows in cap.batches(*anchor):
        for row in rows:
            now = utc(row["received_at"])
            if now > cutoff:
                return
            event = row["event"]
            kind, data = event["event"], event["data"]
            market = kind in ("snapshot", "update") and data.get("contract_id") == contract
            seq, old_seq, old_time = data.get("sequence"), book.sequence, book.last_at
            broken = (row["event_index"] != index+1 or kind == "observation_gap"
                      or (kind == "state" and data.get("state") != "connected")
                      or (market and (data.get("reset") or (old_seq is not None and seq != old_seq+1))))
            index = row["event_index"]
            if broken:
                seeded = False
                if now >= start:
                    raise CoverageEnd("interrupted_quote_sequence")
            if market and previous and not timedelta(0) <= now-previous <= MAX_GAP:
                seeded = False
                if now >= start:
                    raise CoverageEnd("quote_gap")
            book.apply(event, now)
            if not market:
                continue
            valid = (book.connected and book.last_at is not None and book.sequence == seq and
                     timedelta(0) <= now-book.last_at <= MAX_GAP and book.asks and book.bids
                     and min(book.asks) > max(book.bids))
            if now >= start and (not seeded or previous is None or
                    (old_time is None or book.last_at is None or not timedelta(0) <= book.last_at-old_time <= MAX_GAP)):
                raise CoverageEnd("missing_or_interrupted_fill_book")
            seeded = bool(valid and (seeded or kind == "snapshot"))
            crossed_fill = previous is not None and previous < start < now
            previous = now
            quote = None
            if seeded:
                ask = min(book.asks)
                sweep = sweep_price(book.asks, ask, quantity, True)
                if sweep is not None:
                    quote = (ask, book.asks[ask], sweep)
            if now < start:
                preceding_quote = quote
                continue
            if crossed_fill:
                if preceding_quote is None:
                    raise CoverageEnd("executable_ask_unavailable_at_fill")
                yield start, *preceding_quote
            if not seeded:
                raise CoverageEnd("executable_ask_unavailable")
            if quote is None:
                raise CoverageEnd("insufficient_displayed_size")
            yield now, *quote
        if progress:
            progress(dict(phase="paired_short", batch_id=batch, received_at=rows[-1]["received_at"]))


def simulate_pair(entry, quotes):
    start = utc(entry["entry_at"])
    price, quantity = entry["entry_price"], entry["quantity"]
    stop, target = entry["initial_stop_points"], entry["take_profit_points"]
    baseline, alternative = Bracket(stop, target), Bracket(stop, target)
    result = dict(model=MODEL, entry_id=entry["entry_id"], entry_at=entry["entry_at"],
                  entry_price=price, quantity=quantity, initial_stop_points=stop, target_points=target,
                  strategy_version=entry["strategy_version_id"], round_turn_per_contract=ROUND_TURN,
                  activation_at=None, stop_effective_at=None, baseline=None, breakeven=None,
                  status="unresolved", reason="recording_ended_or_cutoff", net_difference=None)
    effective = None
    previous = start
    try:
        for now, ask, displayed, sweep in quotes:
            if (not timedelta(0) <= now-previous <= MAX_GAP or not all(math.isfinite(v) and v > 0
                    for v in (ask, displayed, sweep)) or sweep < ask):
                raise CoverageEnd("ambiguous_or_missing_quote_path")
            previous = now
            if effective is not None and now >= effective and not alternative.triggered:
                alternative.stop = 0
            for name, bracket in (("baseline", baseline), ("breakeven", alternative)):
                if result[name] is not None:
                    continue
                fill = bracket.exit(now, start, -1, price, ask, displayed, sweep, quantity)
                if fill:
                    reason, exit_price = fill
                    if reason == "Stop" and bracket.stop == 0:
                        reason = "Breakeven stop"
                    result[name] = simulated_fill(reason, exit_price, now, -1, quantity, price)
            if result["baseline"] and result["breakeven"]:
                result.update(status="paired", reason=None,
                              net_difference=round(result["breakeven"]["net"]-result["baseline"]["net"], 2))
                break
            if effective is None and not alternative.triggered and result["breakeven"] is None and price-sweep >= 25:
                effective = now+LATENCY
                result.update(activation_at=now.isoformat(), stop_effective_at=effective.isoformat())
    except CoverageEnd as exc:
        result["reason"] = str(exc)
    return result


def replay_pair(path, capture, owner, entry, *, progress=None):
    """No candles or sampled extrema can establish which exit filled first."""
    from .topbot_session import flat_deadline
    try:
        start = utc(entry["entry_at"])
        cutoff = min(start+timedelta(hours=2), flat_deadline(start))
        if entry.get("through") is not None:
            cutoff = min(cutoff, datetime.fromtimestamp(entry["through"], UTC))
        saved = entry.get("strategy_snapshot") or {}
        if saved.get("research_cutoff"):
            cutoff = min(cutoff, utc(saved["research_cutoff"]))
        if len(entry.get("entry_fill_ids") or []) > 1 and not entry.get("verified_common_fill_anchor"):
            # The runner projection has no clock for each individual leg. The
            # weekly broker export can establish whether they shared one anchor.
            raise CoverageEnd("split_fill_requires_verified_leg_times")
        if not capture or not re.fullmatch("[a-f0-9]{32}", capture) or not path.is_file():
            raise CoverageEnd("worker_capture_unavailable")
        if (entry["quantity"] not in (1, 2) or any(not isinstance(v, (float, int)) or not math.isfinite(v)
                or v <= 0 for v in (entry["initial_stop_points"], entry["take_profit_points"], entry["entry_price"]))):
            raise CoverageEnd("incomplete_saved_fill_or_brackets")
        with closing(Capture(path)) as cap:
            cap.check_scope(owner, entry["contract_id"])
            if cap.meta["capture_id"] != capture:
                raise CoverageEnd("capture_identity_mismatch")
            result = simulate_pair(entry, fill_books(cap, entry["contract_id"], start, cutoff,
                                                    entry["quantity"], progress))
    except (ValueError, KeyError, TypeError, IndexError, OverflowError, OSError, sqlite3.Error, zlib.error, CoverageEnd) as exc:
        result = dict(model=MODEL, status="unresolved", baseline=None, breakeven=None, net_difference=None,
                      reason=str(exc) if isinstance(exc, CoverageEnd) else "unverified_worker_evidence")
    return dict(result, capture=capture, contract=entry.get("contract_id"),
                entry_fill_ids=[str(i) for i in (entry.get("entry_fill_ids") or [entry.get("entry_fill_id")]) if i])
