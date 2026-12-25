"""Read-only options checks against verified TopBot MNQ fills, one completed session."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing, ExitStack
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
from statistics import mean, median
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import mnq_coverage as coverage
from app.services.mnq_research_dataset import best_sizes
from app.services.nasdaq_gex_import import timestamp
from app.services.nasdaq_gex_store import DailyWalls, store_path
from app.services.qqq_history import audit_event, audit_start, context, location, readonly
from app.services.qqq_levels import CONTRACT, session
from app.services.recorded_signals import POINT_VALUE, TICK
from app.services.topbot_storage import journal
from tools.options_recorder_check import book_at
from tools.options_study import END, TEST


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    at: float
    receipt: float
    contract: str
    side: str | None
    price: float
    data: dict


@dataclass(frozen=True)
class Trade:
    signal: Event
    entry: Event
    exit: Event
    quantity: int
    net: float

    @property
    def sign(self):
        return 1 if self.signal.side == "BUY" else -1


def amount(x):
    if isinstance(x, bool) or x is None or not math.isfinite(float(x)):
        raise ValueError("Invalid receipt amount")
    return float(x)


def events(db, account, start, end, until, counts):
    """Seek by audit receipt. Selection and quote timing use the earlier market event clock."""
    first, last = audit_start(db, start), audit_start(db, until)+2
    for offset in range(first, last, 512):
        batch = db.execute("""SELECT seq,kind,at,payload FROM events WHERE seq>? AND seq<=?
            AND account=? AND kind IN ('evaluation_result','entry_fill_verified','exit_fill_verified')
            ORDER BY seq""", (offset, min(offset+512, last), account)).fetchall()
        for seq, kind, at, payload in batch:
            record = audit_event(kind, payload)
            if not record:
                continue
            label, contract, clock, side, price, key, _ = record
            if not contract.startswith("CON.F.US.MNQ.") or not CONTRACT.fullmatch(contract):
                continue
            receipt = timestamp(at)
            if not start <= receipt < until:
                continue
            try:
                stamp = timestamp(clock)
                observed = amount(price)
            except (TypeError, ValueError, OverflowError):
                counts["invalid_receipt"] += 1
                continue
            if start <= stamp < end:
                yield key, Event(seq, label, stamp, receipt, contract, side, observed, json.loads(payload))


def matches_fill(db, owner, account, event, side, quantity, gross):
    """Require one immutable broker revision for the entire leg. Reject ambiguous split fills."""
    fill = event.data.get("fill_id")
    order = event.data.get("order_id")
    if not fill or not order:
        return False
    rows = db.execute("""SELECT digest,payload FROM revisions
        WHERE owner=? AND account=? AND trade=? LIMIT 2""", (owner, account, str(fill))).fetchall()
    if len(rows) != 1:
        return False
    digest, data = rows[0]
    if sha256(data.encode()).hexdigest() != digest:
        return False
    v = json.loads(data)
    pnl = v.get("pnl")
    return (str(v["source_trade_id"]) == str(fill) and str(v["account_id"]) == str(account)
            and str(v["order_id"]) == str(order) and v["contract_id"] == event.contract
            and not v["voided"] and str(v.get("status")).lower() != "voided"
            and v["side"] == side and amount(v["size"]) == quantity
            and timestamp(v["timestamp"]) == event.at and amount(v["price"]) == event.price
            and (pnl is None if gross is None else abs(amount(pnl)-gross) < .005))


def reconcile(signal, entry, exit_, ledger, owner, account):
    s, e, x = signal.data, entry.data, exit_.data
    if any(not s.get(key) or not s[key] == e.get(key) == x.get(key)
           for key in ("config_id", "decision_id", "contract_id", "correlation_id", "run_id")):
        return None
    if (not signal.at <= entry.at < exit_.at or signal.side != entry.side
            or signal.side not in ("BUY", "SELL")
            or any(r.at > r.receipt or r.price <= 0 for r in (signal, entry, exit_))):
        return None
    depth = s.get("depth") or {}
    opposite = "SELL" if entry.side == "BUY" else "BUY"
    if (not depth.get("checked_at") or not depth.get("ready")
            or amount(depth["ask" if entry.side == "BUY" else "bid"]) != signal.price
            or not 0 < amount(depth["bid"]) < amount(depth["ask"])):
        return None
    quantity = amount(e["quantity"])
    if quantity not in (1, 2) or quantity != amount(x["quantity"]):
        return None
    gross = (exit_.price-entry.price)*POINT_VALUE*quantity*(1 if entry.side == "BUY" else -1)
    fees, net = amount(x["fees_usd"]), amount(x["net_pnl_usd"])
    if fees < 0 or abs(amount(x["gross_pnl_usd"])-gross) >= .005 or abs(net+fees-gross) >= .005:
        return None
    if not (matches_fill(ledger, owner, account, entry, entry.side, quantity, None)
            and matches_fill(ledger, owner, account, exit_, opposite, quantity, gross)):
        return None
    return Trade(signal, entry, exit_, int(quantity), net)


def matched_trades(records, ledger, owner, account, counts):
    grouped = defaultdict(lambda: defaultdict(list))
    fill_counts = Counter()
    for key, event in records:
        counts[event.kind] += 1
        if event.kind in ("entry", "exit") and event.data.get("fill_id"):
            fill_counts[str(event.data["fill_id"])] += 1
        if key:
            grouped[key][event.kind].append(event)
        else:
            counts["missing_attempt_or_entry_id"] += 1
    for group in grouped.values():
        if any(len(group[name]) != 1 for name in ("signal", "entry", "exit")):
            counts["incomplete_or_ambiguous_groups"] += 1
            continue
        if any(fill_counts[str(group[name][0].data.get("fill_id"))] > 1 for name in ("entry", "exit")):
            counts["reused_fill"] += 1
            continue
        try:
            trade = reconcile(group["signal"][0], group["entry"][0], group["exit"][0], ledger, owner, account)
        except (ValueError, KeyError, TypeError, OverflowError):
            trade = None
        if trade:
            counts["verified"] += 1
            yield trade
        else:
            counts["failed_reconciliation"] += 1


def publication(db, account, event):
    """A late observer cannot turn a missing event link into a different publication."""
    row = db.execute("""SELECT available FROM observations WHERE source='audit' AND seq=? AND account=?
                        AND kind=? AND contract=? AND at=?""",
                     (event.seq, account, event.kind, event.contract, event.at)).fetchone()
    if not row or row[0] is None:
        return None
    view = context(db, event.contract, event.at, consumer="committed")
    return view if view and view["calculated"] == row[0] else None


def near(view, price, sign):
    return any(0 <= sign*(w["price"]-price) <= 10 for w in view["walls"])


def delayed_quote(root, owner, event, seconds, side, quantity):
    """First observed executable side after 250 ms. Never shop later quotes for a better fill."""
    due = event.at + seconds
    observations = []

    def collect(_key, _manifest, rows):
        for row in rows:
            book = book_at(row)
            if event.at <= book.at <= due+2:
                observations.append((book, best_sizes(row["payload"])))

    _, errors, _ = coverage.market_facts(root, owner, event.at, due+3, observe=collect, persist=False)
    if errors:
        return None, "unverified_recording"
    last_at = event.at
    previous = None
    for book, sizes in sorted(observations, key=lambda item: item[0].at):
        if book.contract != event.contract or book.issue:
            return None, book.issue or "wrong_delivery"
        if previous and (book.stream != previous.stream or book.index != previous.index+1):
            return None, "stream_boundary"
        if book.at-last_at > 2 or int(book.at) > int(last_at)+1:
            return None, "gap"
        if book.at >= due+.25:
            if sizes[1 if side == "BUY" else 0] < quantity:
                return None, "insufficient_size"
            return (book.at, book.ask if side == "BUY" else book.bid), None
        previous = book
        last_at = book.at
    return None, "no_timely_quote"


def dollars(values):
    return dict(n=len(values), total_usd=round(sum(values), 2) if values else None,
                mean_usd=round(mean(values), 3) if values else None)


def compare(trades, lookup, quote):
    """Score each alternative separately. Later views never define the decision cohort."""
    counts, late_missing, exit_missing = Counter(), Counter(), Counter()
    base, skipped, affected, other, slip, delays = [], [], [], [], [], []
    entry_change, exit_change, exit_base, early = [], [], [], []
    exit_stress, entry_stress = [], []
    for trade in trades:
        signal, entry, final = trade.signal, trade.entry, trade.exit
        side, sign, net = entry.side, trade.sign, trade.net
        scale = sign*POINT_VALUE*trade.quantity
        tick_cost = TICK*POINT_VALUE*trade.quantity
        decision = lookup(signal)
        filled = lookup(entry)
        if lookup(final):
            counts["exit_context"] += 1
        if decision:
            ahead = near(decision, signal.price, sign)
            base.append(net)
            skipped.append(0. if ahead else net)
            (affected if ahead else other).append(net)
            slip.append(sign*(entry.price-signal.price))
            delays.append(entry.at-signal.at)
            if filled:
                counts["both_contexts"] += 1
                counts["changed_classification"] += int(near(filled, entry.price, sign) != ahead)
            if ahead:
                if signal.receipt > signal.at+5:
                    late_missing["late_signal_receipt"] += 1
                else:
                    mark, why = quote(signal, 5, side, trade.quantity)
                    if not mark:
                        late_missing[why] += 1
                    else:
                        improvement = scale*(entry.price-mark[1])
                        entry_change.append(improvement)
                        entry_stress.append(improvement-tick_cost)
        if not filled:
            continue
        counts["entry_context"] += 1
        if not near(filled, entry.price, sign):
            continue
        counts["near_at_entry"] += 1
        if final.at <= entry.at+30.25:
            counts["exited_first"] += 1
            continue
        if entry.receipt > entry.at+30:
            exit_missing["late_entry_receipt"] += 1
            continue
        mark, why = quote(entry, 30, "SELL" if side == "BUY" else "BUY", trade.quantity)
        if not mark:
            exit_missing[why] += 1
        elif final.at <= mark[0]:
            counts["exited_first"] += 1
        else:
            change = scale*(mark[1]-final.price)
            exit_base.append(net)
            early.append(net+change)
            exit_change.append(change)
            exit_stress.append(change-tick_cost)

    return dict(contexts=dict(counts),
                selection=dict(recorded=dollars(base), near=dollars(affected), other=dollars(other),
                               skip_near=dollars(skipped), change=dollars([s-b for s,b in zip(skipped,base)])),
                entry=dict(median_fill_ms=round(1000*median(delays)) if delays else None,
                           mean_adverse_points=round(mean(slip), 4) if slip else None,
                           near_quote_improvement=dollars(entry_change), adverse_tick=dollars(entry_stress),
                           excluded=dict(late_missing)),
                exit=dict(recorded=dollars(exit_base), at_30s=dollars(early), change=dollars(exit_change),
                          adverse_tick=dollars(exit_stress), excluded=dict(exit_missing)))


def run(root, owner, account, day, now, *, native=False):
    hours = session(day)
    if not hours or hours[1] > now:
        raise ValueError("Choose an options session that has closed.")
    start, until = hours
    if TEST <= start < END and now < END:
        raise ValueError("The reserved test period remains sealed until 2027-02-13 ET")
    path = store_path(owner, root) if native else location(root, owner)
    result = dict(protocol="topbot-options-fills-v1", day=day.isoformat(), observation_only=True,
                  options="daily NQ" if native else "Public QQQ", evidence="exploratory")
    audit = journal(root, owner)[0]
    ledger = root/"trade-history-sync-v1"/"state.sqlite3"
    if not all(p.is_file() for p in (audit, ledger, path)):
        return dict(result, status="Missing audit, broker revisions or options history.")
    with ExitStack() as stack:
        db = stack.enter_context(closing(readonly(ledger)))
        candidates = [key for key, in db.execute("SELECT DISTINCT owner FROM windows WHERE account=?",
                                                (account,)).fetchall() if sha256(key.encode()).hexdigest() == owner]
        if len(candidates) != 1:
            return dict(result, status="No unique matching owner.")
        user = candidates[0]
        status = db.execute("SELECT state FROM windows WHERE account=? AND owner=? AND day=?",
                            (account, user, day.isoformat())).fetchone()
        result["broker_day"] = status[0] if status else "unconfirmed"
        source = stack.enter_context(closing(readonly(audit)))
        counts = Counter()
        records = events(source, account, start, until-900, until, counts)
        trades = list(matched_trades(records, db, user, account, counts))
        result["receipts"] = dict(counts)
    # Complete small lookups before reading the independent market segments.
    views = {}
    if native:
        daily = DailyWalls(path)
        for trade in trades:
            for event in (trade.signal, trade.entry, trade.exit):
                views[event.seq] = daily.at(event.contract, event.at)
    else:
        with closing(readonly(path)) as db:
            for trade in trades:
                for event in (trade.signal, trade.entry, trade.exit):
                    views[event.seq] = publication(db, account, event)
    result.update(compare(trades, lambda event: views[event.seq], lambda *args: delayed_quote(root, owner, *args)))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--account", type=int, required=True)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--native", action="store_true", help="Use eligible historical daily NQ revisions")
    args = parser.parse_args()
    if not args.root.is_absolute() or args.account <= 0:
        parser.error("Absolute cache path and positive account required")
    try:
        status = args.root/"depth-recordings-v1"/"recording-health.json"
        owner = json.loads(status.read_bytes())["owner_hash"]
        data = run(args.root, owner, args.account, args.day, time.time(), native=args.native)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError):
        parser.error("No report. Check session close, reserved dates and local evidence integrity.")
    print(json.dumps(data, indent=2, allow_nan=False))
