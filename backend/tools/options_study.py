"""Read-only, pre-specified QQQ wall / DOM study. No effect on trading."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta
import json
from pathlib import Path
from statistics import mean, median
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

from app.services.qqq_history import context, location, readonly
from app.services.qqq_levels import TRADING_TZ, session
from app.services.nasdaq_gex_store import DailyWalls, store_path
from app.services.recorded_signals import POINT_VALUE, ROUND_TURN, TICK

START = datetime(2026, 12, 16, tzinfo=TRADING_TZ).timestamp()
PILOT = datetime(2026, 12, 16, 11, 25, tzinfo=TRADING_TZ).timestamp()
PILOT_END = datetime(2026, 12, 16, 16, 15, tzinfo=TRADING_TZ).timestamp()
TEST = datetime(2027, 1, 4, tzinfo=TRADING_TZ).timestamp()
END = datetime(2027, 2, 13, tzinfo=TRADING_TZ).timestamp()


def day(at):
    return datetime.fromtimestamp(at, TRADING_TZ).date().isoformat()


def interval(values):
    """Resample whole ET sessions with replacement, retaining zero changes."""
    groups = defaultdict(list)
    for session, change in values:
        groups[session].append(change)
    if len(groups) < 10:
        return None
    totals = np.asarray([(sum(v), len(v)) for v in groups.values()])
    sample = np.random.default_rng(161226).integers(len(groups), size=(4000, len(groups)))
    sums = totals[sample].sum(axis=1)
    return np.quantile(sums[:, 0]/sums[:, 1], [.025, .975]).round(3).tolist()


def report(rows, counts, holdout):
    sessions = len({r[0] for r in rows})
    affected = sum(r[1] for r in rows)
    adequate = sessions >= 20 and len(rows) >= 100 and min(affected, len(rows)-affected) >= 20
    result = dict(exclusions=dict(counts), sessions=sessions, matched=len(rows), near_ahead=affected,
                  evidence="insufficient" if not adequate else "holdout" if holdout else "exploratory")
    if not rows:
        return result
    for name, idx in (("skip_near_wall", 3), ("early_exit_near_wall", 4)):
        changes = [(r[0], r[idx]-r[2]) for r in rows]
        result[name] = dict(mean_usd=round(mean(r[idx] for r in rows), 3),
                            incremental_usd=round(mean(d for _, d in changes), 3),
                            session_bootstrap_95=interval(changes))
    result["dom_mean_usd"] = round(mean(r[2] for r in rows), 3)
    result["wall_reactions"] = dict(Counter(r[5] for r in rows if r[1]))
    result["by_regime"] = {
        key: dict(n=len(group), mean_usd=round(mean(group), 3))
        for key in sorted({r[6] for r in rows})
        if (group := [r[2] for r in rows if r[6] == key])
    }
    return result


@dataclass(frozen=True)
class Decision:
    ident: int
    at: float
    contract: str
    sign: int
    price: float
    walls: tuple[float, ...]
    regime: str
    mark_age: float | None

    def ahead(self, price):
        candidates = [self.sign*(w-price) for w in self.walls]
        return min((d for d in candidates if 0 <= d <= 10), default=None)

    @property
    def near(self):
        return self.ahead(self.price) is not None

    def score(self, entry, early_exit, final_exit):
        # Classification and the wall are fixed before observing any simulated fill.
        ahead = self.ahead(self.price)
        baseline = self.sign*(final_exit-entry)*POINT_VALUE-ROUND_TURN
        early = self.sign*(early_exit-entry)*POINT_VALUE-ROUND_TURN
        reaction = None
        if ahead is not None:
            beyond = self.sign*(final_exit-self.price)-ahead
            reaction = "breakout" if beyond >= 5 else "retreat" if beyond <= -5 else "near"
        near = ahead is not None
        return (day(self.at), near, baseline, 0 if near else baseline,
                early if near else baseline, reaction, self.regime)


def decisions(db, study, source, start, end, counts, native=None):
    """Reserve a common cohort without reading any outcomes."""
    next_at = start
    for ident, at, contract, side, bid, ask in study.execute("""
            SELECT id,at,contract,side,bid,ask FROM anchors
            WHERE source=? AND rule='0.1/30' AND side IN (-1,1) AND at>=? AND at<?
            AND contract LIKE 'CON.F.US.MNQ.%' ORDER BY at,id""", (source, start, end)).fetchall():
        deadline = end
        if native is not None:
            hours = session(datetime.fromtimestamp(at, TRADING_TZ).date())
            if not hours or not hours[0] <= at < hours[1]-900:
                counts["outside_session"] += 1
                continue
            deadline = min(end, hours[1]-900)
        if at+122 > deadline:
            counts["immature"] += 1
            continue
        if at < next_at:
            counts["overlap"] += 1
            continue
        view = native.at(contract, at) if native is not None else context(db, contract, at)
        if not view or not (bid and ask and ask > bid):
            counts["missing_context_or_book"] += 1
            continue
        # Reserve the entire horizon before reading outcomes, including censored windows.
        next_at = at+122
        yield Decision(ident, at, contract, -side, ask if side == -1 else bid,
                       tuple(w["price"] for w in view["walls"]), view.get("regime") or "legacy",
                       view["mark_age"] if native is not None else None)


def original_outcome(study, decision):
    observed = {seconds: (b, a, reason) for seconds, b, a, reason in study.execute(
        "SELECT seconds,bid,ask,reason FROM marks WHERE anchor=?", (decision.ident,)).fetchall()}
    prices = []
    for horizon in (30, 120):
        bid, ask, reason = observed.get(horizon, (None, None, "unrecorded"))
        if reason or not (bid and ask and ask > bid):
            return None, (horizon, reason or "invalid book")
        prices.append(bid if decision.sign == 1 else ask)
    return decision.score(decision.price, *prices), None


def dom(db, study, source, start, end, *, native=None):
    """Follow the heavy side on the existing 10%/30s rule. Spread plus existing replay fee."""
    rows, counts = [], Counter()
    groups = {key: dict(eligible=0, scored=0, missing_30s=Counter(), missing_120s=Counter())
              for key in ("near", "other")}
    mark_ages = []
    for decision in decisions(db, study, source, start, end, counts, native):
        group = groups["near" if decision.near else "other"]
        group["eligible"] += 1
        if native is not None:
            mark_ages.append(decision.mark_age)
        outcome, missing = original_outcome(study, decision)
        if missing:
            counts["missing_outcome"] += 1
            h, reason = missing
            group[f"missing_{h}s"][reason] += 1
            continue
        group["scored"] += 1
        rows.append(outcome)
    result = report(rows, counts, native is None and start == TEST)
    result["coverage_by_distance"] = groups
    if rows:
        # One extra adverse tick at each end. Only the skipped trade avoids this cost.
        result["skip_incremental_with_slippage_usd"] = round(mean(
            r[3]-r[2]+(2*TICK*POINT_VALUE if r[1] else 0.) for r in rows), 3)
    if native is not None:
        result.pop("by_regime", None)
        result["by_session"] = dict(Counter(r[0] for r in rows))
        result["affected_by_session"] = dict(Counter(r[0] for r in rows if r[1]))
        result["mark_age_median_seconds"] = median(mark_ages) if mark_ages else None
        result["mark_age_max_seconds"] = max(mark_ages, default=None)
    return result


def native_check(root, owner_hash, account, first, last, now):
    """Exploratory transfer test on completed ET dates, separate from the sealed QQQ study."""
    if last >= datetime.fromtimestamp(now, TRADING_TZ).date() or first > last:
        raise ValueError("Select completed dates in chronological order")
    start = datetime.combine(first, wall_time.min, TRADING_TZ).timestamp()
    end = datetime.combine(last+timedelta(days=1), wall_time.min, TRADING_TZ).timestamp()
    if start < END and end > TEST and now < END:
        raise ValueError("The reserved test period remains sealed until 2027-02-13 ET")
    evidence = root/"imbalance-study-v1"/owner_hash/str(account)/"study.sqlite3"
    path = store_path(owner_hash, root)
    result = dict(protocol="daily-nq-dom-v1", observation_only=True, first=first.isoformat(),
                  last=last.isoformat(), inputs="Daily NQ options repriced with recorded MNQ marks")
    if not path.is_file() or not evidence.is_file():
        return dict(result, status="Native options history or DOM study unavailable")
    native = DailyWalls(path)
    with closing(readonly(evidence)) as study:
        for source in ("Independent", "Worker"):
            result[source] = dom(None, study, source, start, end, native=native)
    return result


def wall_study(db, start, end):
    """First approach from outside to within five points. Freeze the wall before scoring."""
    import zlib
    counts = Counter()
    prior = pending = None
    # Bounded keyset reads avoid holding a SQLite reader lock through the analysis.
    cursor = np.nextafter(start, -np.inf)
    while True:
        batch = db.execute("SELECT available,payload FROM levels WHERE available>? AND available<? "
                           "ORDER BY available LIMIT 128", (cursor, end)).fetchall()
        if not batch:
            break
        for cursor, blob in batch:
            data = json.loads(zlib.decompress(blob))
            contract, price, at = data["contract"], data["future"], data["future_at"]
            if (not prior or prior[0] != contract or not 0 < at-prior[1] <= 20
                    or day(at) != day(prior[1])):
                if pending:
                    counts["gap"] += 1
                pending = None
                prior = (contract, at, price, cursor)
                continue
            if pending:
                level, direction, deadline, touched = pending
                distance = direction*(price-level)
                touched |= distance >= 0
                if at >= deadline:
                    result = ("no_touch" if not touched else "breakout" if distance >= 5
                              else "rejection" if distance <= -5 else "near")
                    counts[result] += 1
                    pending = None
                else:
                    pending = (level, direction, deadline, touched)
            else:
                # The wall must already have been published before price approached it.
                # Using the new snapshot here could select a wall that moved to price.
                view = context(db, contract, prior[3]) if prior[3] < at else None
                if view:
                    candidates = []
                    for wall in view["walls"]:
                        level = wall["price"]
                        sign = 1 if prior[2] < level else -1
                        if abs(prior[2]-level) > 5 and abs(price-level) <= 5:
                            candidates.append((abs(level-price), level, sign))
                    if candidates:
                        _, level, direction = min(candidates)
                        pending = (level, direction, cursor+120, direction*(price-level) >= 0)
            prior = (contract, at, price, cursor)
    if pending:
        counts["immature"] += 1
    return dict(counts)


def outcomes(db, account, start, end):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='observations'").fetchone():
        return {}
    result = {}
    for kind, n, covered in db.execute("""SELECT kind,count(*),count(available) FROM observations
            WHERE account=? AND at>=? AND at<? GROUP BY kind""", (account, start, end)):
        result[kind] = dict(events=n, linked=covered)
    realized = defaultdict(list)
    for at, contract, pnl, available in db.execute("""SELECT e.at,e.contract,x.pnl,e.available FROM observations e
            JOIN observations x ON e.entry_id=x.entry_id AND e.account=x.account AND e.contract=x.contract
            WHERE e.account=? AND e.kind='entry' AND x.kind='exit' AND e.at>=? AND x.at>=e.at AND x.at<?
            AND x.pnl IS NOT NULL""", (account, start, end)).fetchall():
        view = context(db, contract, at) if available is not None else None
        if view and view["available"] == available:
            realized[view["regime"] or "legacy"].append(pnl)
    result["realized_by_entry_regime"] = {k: dict(n=len(v), net_usd=round(sum(v), 2))
                                           for k, v in realized.items()}
    return result


def run(root, owner_hash, account, now):
    path = location(root, owner_hash)
    evidence = root/"imbalance-study-v1"/owner_hash/str(account)/"study.sqlite3"
    result = dict(protocol="qqq-dom-v1", holdout="sealed until 2027-02-13 ET", observation_only=True)
    if not path.is_file():
        return dict(result, status="Options history unavailable")
    with closing(readonly(path)) as db:
        phases = [("exploratory", START, min(now, TEST))]
        if now > PILOT:
            phases.append(("same_day_forward_check", PILOT, min(now, PILOT_END)))
        if now >= END:
            result["holdout"] = "closed"
            phases.append(("out_of_sample", TEST, END))
        for name, start, end in phases:
            sample = result[name] = dict(walls=wall_study(db, start, end), observations=outcomes(db, account, start, end))
            if evidence.is_file():
                with closing(readonly(evidence)) as study:
                    for source in ("Worker", "Independent"):
                        sample[source] = dom(db, study, source, start, end)
            else:
                sample["status"] = "DOM study unavailable"
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--account", type=int, required=True)
    parser.add_argument("--native-window", type=date.fromisoformat, nargs=2, metavar=("FIRST", "LAST"),
                        help="Check native daily NQ options on completed ET dates, inclusive")
    args = parser.parse_args()
    if not args.root.is_absolute() or args.account <= 0:
        parser.error("Absolute cache path and positive account required")
    owner = json.loads((args.root/"depth-recordings-v1/recording-health.json").read_bytes())["owner_hash"]
    if args.native_window:
        try:
            result = native_check(args.root, owner, args.account, *args.native_window, time.time())
        except ValueError as exc:
            parser.error(str(exc))
    else:
        result = run(args.root, owner, args.account, time.time())
    print(json.dumps(result, indent=2, allow_nan=False))
