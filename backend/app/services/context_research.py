"""Offline, timestamp-ordered event studies on committed context frames only."""
from collections import Counter, defaultdict
from math import isfinite

from .context_participation import MAX_AGE, MAX_GAP, STOCKS, _valid
from .qqq_levels import CONTRACT

HORIZON = 60
FEE = 1.22
SLIP = .25


def _live(model, at):
    return (model.get("status") == "live" and model.get("quoted", at+1) <= at < model.get("expires", 0))


def _flags(frame, event, direction):
    """Only observations known on the event frame. Missing data is a separate cohort."""
    data = frame["participation"]
    options = frame.get("options") or {}
    at = frame["at"]
    qqq = data.get("qqq") or {}
    reversal = event["kind"] == "reclaim"
    complete = event["observed"] == len(STOCKS)
    held = event["held"]
    flags = dict(
        stocks_held=event["divergent"],
        stock_support=((held if reversal else len(STOCKS)-held) > len(STOCKS)/2 if complete else None),
        qqq_support=(event["qqq_held"] == reversal if event["qqq_held"] is not None else None),
        breadth=((data["up"] if direction == 1 else data["down"]) > len(STOCKS)/2
                 if data["covered"] == len(STOCKS) else None),
        momentum=(direction*data["momentum"] > 0 if data["covered"] == len(STOCKS) else None),
        qqq_volume_spike=qqq["volume_ratio"] > 2 if qqq.get("volume_ratio") is not None else None,
    )
    if reversal:
        flags["absorption_proxy"] = event.get("absorption")
    vwap = [s["vwap_move"] for s in data.get("stocks", []) if s.get("vwap_move") is not None]
    flags["vwap_breadth"] = (sum(direction*m > 0 for m in vwap) > len(STOCKS)/2
                             if len(vwap) == len(STOCKS) else None)
    for name, held_stock in event.get("held_by_symbol", {}).items():
        flags[name.lower()+"_support"] = held_stock == reversal if held_stock is not None else None
    if qqq.get("buy") is not None and qqq.get("sell") is not None and qqq["buy"]+qqq["sell"] > 0:
        flags["qqq_pressure"] = direction*(qqq["buy"]-qqq["sell"]) > 0
    else:
        flags["qqq_pressure"] = None
    comparison = options.get("comparison") or {}
    for name in ("SPX", "SPY", "VIX"):
        symbol = options.get(name) or {}
        compare = comparison.get(name.lower())
        move = data.get("mnq_momentum")
        flag = None
        if move and _live(symbol, at) and compare in ("confirms", "diverges"):
            flag = (compare == "confirms") == (direction*move > 0)
        flags[name.lower()+"_support"] = flag
        if name == "SPX":
            for source in ("cash", "parity"):
                flags["spx_"+source] = flag if symbol.get("spot_source") == source else None
        if name in ("SPX", "SPY"):
            reaction = symbol.get("reaction")
            flags[name.lower()+"_reaction"] = (
                reaction["direction"] == ("reclaim" if direction == 1 else "reject")
                if _live(symbol, at) and reaction and 0 <= at-reaction["at"] <= 60 else None
            )
    ndx = options.get("NDX") or {}
    mapped = _live(ndx, at) and ndx.get("basis") is not None and (ndx.get("basis_expires") or 0) > at
    walls = [w for w in ndx.get("walls", []) if w.get("price") is not None] if mapped else []
    if {w["side"] for w in walls} != {"C", "P"}:
        walls = []
    low, high = sorted((event["level"], event["extreme"]))
    touched = [w for w in walls if low <= w["price"] <= high]
    flags["ndx_wall"] = bool(touched) if walls else None
    flags["ndx_overlap"] = any(w.get("overlap") for w in touched) if walls and ndx.get("overlap_sources") else None
    for symbol in ("QQQ", "NDX", "SPX", "SPY", "VIX"):
        model = options.get(symbol) or {}
        flow = model.get("flow")
        recent = flow and 0 <= at-flow["at"] <= 60
        flags[symbol.lower()+"_large_print"] = bool(flow["large"]) if recent else None
        change = model.get("iv_change")
        flags[symbol.lower()+"_iv_up"] = change > 0 if change is not None and _live(model, at) else None
    for key, tests in (("stocks_qqq", ("stock_support", "qqq_support")),
                       ("stocks_qqq_spx", ("stock_support", "qqq_support", "spx_support"))):
        values = [flags[k] for k in tests]
        flags[key] = all(values) if None not in values else None
    return flags


def _book(frame):
    mark = frame.get("future")
    if not _valid(mark, frame["at"], MAX_AGE):
        return None
    contract = mark.get("contract")
    bid, ask = mark.get("bid"), mark.get("ask")
    receipt = mark.get("received", mark["at"])
    published = mark.get("published", receipt)
    if (isinstance(contract, str) and CONTRACT.fullmatch(contract) and ".MNQ." in contract
            and mark["at"] <= receipt <= published <= frame["at"]
            and contract == frame.get("contract") and type(bid) in (float, int) and type(ask) in (float, int)
            and 0 < bid < ask <= bid+2 and (bid+ask)/2 == mark["price"]):
        return mark


def eligibility(frame):
    """Context commits before publication. A measured delivery can delay it further."""
    clock = frame.get("availability") or {}
    eligible = frame["at"]
    for k in ("calculated", "committed", "published", "delivered"):
        if k == "delivered" and k not in clock:
            break
        t = clock.get(k)
        if not isinstance(t, (float, int)) or not isfinite(t) or t < eligible:
            return None
        eligible = t
    return eligible


class _Trial:
    def __init__(self, frame, book, event, segment, eligible):
        self.event = event
        self.segment = segment
        self.last = frame["at"]
        self.at = eligible
        self.provider = book["at"]
        self.contract = book["contract"]
        self.sign = 1 if event["side"] == "high" else -1
        self.direction = self.sign if event["kind"] == "break" else -self.sign
        self.flags = _flags(frame, event, self.direction)
        self.entry = None
        self.mae = self.mfe = 0
        self.reclaimed = False

    def advance(self, frame, book):
        now = frame["at"]
        if now-self.last > MAX_GAP or not book or book["contract"] != self.contract:
            return "book_gap"
        if not 0 <= book["at"]-self.provider <= MAX_GAP:
            return "provider_gap"
        if book["at"] == self.provider:
            return None
        self.provider, self.last = book["at"], now
        distance = self.sign*(book["price"]-self.event["level"])
        if book["at"] < self.at:
            return None
        if now-self.at <= 30 and distance <= -.25:
            self.reclaimed = True
        if self.entry is None:
            # Cross on a new exchange observation, never on the triggering book.
            if book["at"] < self.at+1:
                return None
            self.entry = (book["ask"] if self.direction == 1 else book["bid"]) + self.direction*SLIP
            self.opened = book["at"]
        excursion = self.direction*(book["price"]-self.entry)
        self.mae, self.mfe = max(self.mae, -excursion), max(self.mfe, excursion)
        if book["at"] < self.opened+HORIZON:
            return None
        exit_price = (book["bid"] if self.direction == 1 else book["ask"]) - self.direction*SLIP
        net = round(2*self.direction*(exit_price-self.entry)-FEE, 2)
        return dict(net=net, mae=self.mae, mfe=self.mfe, reversal=distance <= -.25,
                    continuation=distance >= .25, reclaimed=self.reclaimed)


def _tally(counts, row):
    counts.update(row)
    counts["n"] += 1
    counts["wins"] += row["net"] > 0
    counts["gross"] += max(0, row["net"])
    counts["loss"] += max(0, -row["net"])


def _stats(counts, kind):
    n = counts["n"]
    result = dict(n=n)
    if not n:
        return result
    for name, field in (("expectancy_usd", "net"), ("mean_mae_points", "mae"), ("mean_mfe_points", "mfe"),
                        ("reversal_rate", "reversal"), ("continuation_rate", "continuation")):
        result[name] = round(counts[field]/n, 4)
    result["profit_factor"] = round(counts["gross"]/counts["loss"], 4) if counts["loss"] else None
    result["win_rate"] = round(counts["wins"]/n, 4)
    if kind == "break":
        result["reclaimed_30s_rate"] = round(counts["reclaimed"]/n, 4)
    else:
        result["sweep_success_rate"] = result["win_rate"]
    return result


class _Group:
    """Keep running totals, independent of the number of observed events."""
    def __init__(self):
        self.all = Counter()
        self.tests = defaultdict(lambda: defaultdict(Counter))

    def record(self, flags, row):
        _tally(self.all, row)
        for name, value in flags.items():
            _tally(self.tests[name][value], row)

    def report(self, kind):
        tests = {name: dict(yes=_stats(bins[True], kind), no=_stats(bins[False], kind),
                            unknown=bins[None]["n"]) for name, bins in self.tests.items()}
        return dict(all=_stats(self.all, kind), tests=tests)


def evaluate(frames, split):
    """Purge split/session crossings. One non-overlapping trial per kind at a time."""
    pending = {}
    samples = defaultdict(_Group)
    excluded = Counter()
    count = 0
    previous = None
    for frame in frames:
        at = frame["at"]
        if not isfinite(at) or (previous is not None and previous >= at):
            raise ValueError("Out-of-order context frame")
        previous = at
        count += 1
        data = frame["participation"]
        segment = ("development" if at < split else "out_of_sample", data["session"],
                   data.get("alignment", "legacy"))
        book = _book(frame)
        for kind, trial in tuple(pending.items()):
            outcome = trial.advance(frame, book) if segment == trial.segment else "boundary"
            if outcome is not None:
                if isinstance(outcome, str):
                    excluded[outcome] += 1
                else:
                    samples[(*segment, kind)].record(trial.flags, outcome)
                del pending[kind]
        event = data.get("event")
        if not event or event["at"] != data["at"]:
            continue
        kind = event["kind"]
        eligible = eligibility(frame)
        if eligible is None or eligible-at > MAX_AGE:
            excluded["availability"] += 1
        elif at < split <= eligible:
            excluded["boundary"] += 1
        elif kind in pending:
            excluded["overlap"] += 1
        elif not book or not 0 <= at-data["at"] <= MAX_AGE:
            excluded["signal_book"] += 1
        else:
            pending[kind] = _Trial(frame, book, event, segment, eligible)
    excluded["incomplete"] += len(pending)
    rows = [dict(split=phase, session=period, alignment=alignment, kind=kind, **items.report(kind))
            for (phase, period, alignment, kind), items in sorted(samples.items())]
    return dict(frames=count, split_at=split, excluded=dict(excluded), groups=rows,
                simulation=dict(clock="availability-v2", contracts=1, hold_seconds=HORIZON, slip_points_per_side=SLIP,
                                fee_usd=FEE, min_entry_delay_seconds=1))
