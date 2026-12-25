"""Exploratory, receipt-time opening range study. No broker or strategy inputs."""
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
import math
import random
import re
from time import monotonic

from .market_recording import BOUNDARIES, recorded_events
from .trade_progress import timestamp
from .trading_conditions import FEATURE_VERSION, observed_window, sealed
from .trading_day import TRADING_TZ, futures_session_is_open, trading_day_bounds_utc

VERSION = "opening-range-receipts-v1"
GROUPS = ("low_response", "failed_auction", "replenishment")
HOLD = 60
TICK = .25
ROUND_TRIP = 1.22


def classify(level, toward, before, window, trades):
    """Direction +1 approaches the frozen high, -1 the low."""
    volume = sum(t["size"] for t in trades)
    delta = sum(t["sign"]*t["size"] for t in trades)
    beyond = [t for t in trades if toward*(t["price"]-level) > 0]
    side = "ask" if toward == 1 else "bid"
    mid = lambda q: (q["bid"]+q["ask"])/2
    response = toward*(mid(window[-1])-mid(before[-1]))/TICK
    # Do not follow a moving best or infer an individual order. Replenishment
    # requires a same-price depletion after a corresponding print.
    previous = before[-1]
    peak = None
    restored = False
    reduction = 0
    for q in window:
        if previous[side] == q[side] == level:
            old, new = previous[side+"_size"], q[side+"_size"]
            traded = sum(t["size"] for t in trades if previous["at"] < t["at"] <= q["at"]
                         and t["price"] == level and t["sign"] == toward)
            reduction += max(0, old-new-traded)
            if traded and new < old and peak is None:
                peak = old
            if peak is not None and new >= peak:
                restored = True
        else:
            peak = None
        previous = q
    failed = bool(beyond and toward*(trades[-1]["price"]-level)<0)
    prior = [mid(q) for q in before]
    # Coarsened matching bins are fixed, using only data available by eligibility.
    match = (toward, before[-1]["spread"], math.floor((prior[-1]-prior[0])/2),
             math.floor((max(prior)-min(prior))/3), int(math.log2(volume)),
             int(math.log2(before[-1]["depth"])))
    return dict(match=match, name="Opening high" if toward == 1 else "Opening low",
                price=level, toward=toward, volume=volume, inferred_delta=delta, response_ticks=response,
                beyond_volume=sum(t["size"] for t in beyond),
                excursion_ticks=max((toward*(t["price"]-level)/TICK for t in beyond),default=0),
                low_response=toward*delta >= volume/2 and response <= 1,
                failed_auction=failed, replenishment=restored, estimated_cancellations=reduction)


def outcome(quotes, stamps, eligible, direction, delay):
    def next_quote(at):
        i = bisect_left(stamps, at)
        return quotes[i] if i < len(quotes) and stamps[i]-at < 1 else None
    entry = next_quote(eligible+delay)
    exit_quote = next_quote(entry["at"]+HOLD) if entry else None
    if not exit_quote:
        return None
    points = (exit_quote["bid"]-entry["ask"] if direction > 0 else entry["bid"]-exit_quote["ask"])
    return round(2*(points-2*TICK*delay)-ROUND_TRIP, 2)


def opportunities(day, contract, quotes, trades, *, executions=None):
    """Inputs cover 09:30–10:00 ET, with no missing seconds or repeated streams."""
    start = int(datetime.combine(day,time(9,30),TRADING_TZ).timestamp())
    if len(quotes) != 1800 or any(int(q["at"]) != start+i for i,q in enumerate(quotes)):
        raise ValueError("incomplete_quotes")
    if not trades or any(a["at"]>b["at"] for a,b in zip(trades,trades[1:])):
        raise ValueError("incomplete_tape")
    times = [t["at"] for t in trades]
    executable = quotes if executions is None else executions
    stamps = [q["at"] for q in executable]
    opening = [t["price"] for t in trades[:bisect_left(times,start+300)]]
    if not opening or min(opening) == max(opening):
        raise ValueError("opening_range_unavailable")
    levels = [(max(opening),1),(min(opening),-1)]
    result = []
    free = start
    for i in range(300,1800-15-HOLD-4,15):
        begin = start+i
        if begin-60 < free:
            continue
        eligible = begin+15
        prints = trades[bisect_left(times,begin):bisect_left(times,eligible)]
        touched = [(level,d) for level,d in levels if any(t["price"]==level for t in prints)]
        if len(touched) != 1:
            continue
        level, toward = touched[0]
        before, window = quotes[i-60:i], quotes[i:i+15]
        if toward*((before[-1]["bid"]+before[-1]["ask"])/2-level) > 0:
            continue
        event = classify(level,toward,before,window,prints)
        free = eligible+HOLD+4
        event.update(day=day.isoformat(), contract=contract, at=eligible,
                     week=(day-timedelta(days=day.weekday())).isoformat(),
                     net=outcome(executable,stamps,eligible,-toward,1),
                     stress=outcome(executable,stamps,eligible,-toward,2))
        result.append(event)
    return result


def _summary(pairs, metric):
    blocks = defaultdict(list)
    for event, control in pairs:
        blocks[event["day"]].append(event[metric]-control[metric])
    n = len(blocks)
    sizes = [(len(values),sum(values)) for values in blocks.values()]
    effective = len(pairs)**2 / sum(size**2 for size,_ in sizes) if sizes else 0
    result = dict(pairs=len(pairs),sessions=n,effective_sessions=round(effective,2),
                  mean_difference_usd=None,interval_95_usd=None)
    if n >= 20:
        rng = random.Random(241226)
        draws = []
        for _ in range(2000):
            sample = rng.choices(sizes,k=n)
            draws.append(sum(x[1] for x in sample)/sum(x[0] for x in sample))
        draws.sort()
        result.update(mean_difference_usd=round(sum(x[1] for x in sizes)/len(pairs),2),
                      interval_95_usd=[round(draws[49],2),round(draws[1949],2)])
    return result


def walk_forward(events, weeks):
    """Each hypothesis has its own single-use control pool from earlier complete weeks."""
    ordered = sorted(events,key=lambda e:e["at"])
    reports = {}
    for group in GROUPS:
        pools = defaultdict(list)
        pairs, folds = [], []
        counts = Counter()
        for week in sorted(set(weeks)):
            batch = [e for e in ordered if e["week"]==week]
            matched = []
            for e in batch:
                if not e[group]:
                    continue
                key = (e["contract"],e["match"])
                if e["net"] is None or e["stress"] is None:
                    counts["incomplete"] += 1
                elif not pools[key]:
                    counts["unmatched"] += 1
                else:
                    matched.append((e,pools[key].pop()))
            pairs.extend(matched)
            folds.append(dict(week=week,events=len(batch),matched=len(matched),
                              baseline=_summary(matched,"net"),stress=_summary(matched,"stress")))
            for e in batch:
                if not any(e[k] for k in GROUPS) and e["net"] is not None and e["stress"] is not None:
                    pools[(e["contract"],e["match"])].append(e)
        reports[group] = dict(folds=folds,unmatched=counts["unmatched"],missing_outcomes=counts["incomplete"],
                              baseline=_summary(pairs,"net"),stress=_summary(pairs,"stress"))
    return reports


def read_session(owner, day, contract):
    start = int(datetime.combine(day,time(9,30),TRADING_TZ).timestamp())
    executions = []
    quotes, reason = observed_window(owner,contract,start,start+1800,monotonic()+60,quotes=executions)
    if reason:
        raise ValueError(reason)
    trades = []
    source = quotes[0]["capture"]
    first = last = None
    for at,row in recorded_events(owner,start,start+1800,seconds=180,max_bytes=1024**3):
        if not row or row["kind"] in BOUNDARIES or row["capture_id"] != source or row["contract_id"] != contract:
            raise ValueError("capture_boundary")
        first = first or row["index"]
        last = row["index"]
        if row["kind"] != "trade":
            continue
        p = row["payload"]
        price, size, kind = p["price"],p["volume"],p["type"]
        ts = timestamp(row["provider_at"])
        if (p.get("contractId",contract) != contract or type(kind) is not int or kind not in (0,1)
                or not all(type(v) in (int,float) and math.isfinite(v) and v>0 for v in (price,size))
                or not float(price*4).is_integer() or ts is None or not 0 <= at-ts <= 2):
            raise ValueError("unclassified_trade")
        trades.append(dict(at=at,price=price,size=size,sign=1 if kind==0 else -1))
    if not first or first>quotes[0]["index"] or last<quotes[-1]["index"]:
        raise ValueError("missing_trade_capture")
    digest = sha256(json.dumps([executions,trades],sort_keys=True,allow_nan=False).encode()).hexdigest()
    return opportunities(day,contract,quotes,trades,executions=executions), digest


def study(owner, contract, first, last, *, now=None):
    now = now or datetime.now(timezone.utc)
    if not re.fullmatch(r"CON\.F\.US\.MNQ\.[HMUZ]\d{2}",contract):
        raise ValueError("Explicit MNQ delivery required")
    if (first.weekday()!=0 or last.weekday()!=4 or not 4 <= (last-first).days < 112
            or trading_day_bounds_utc(last)[1] >= now):
        raise ValueError("Choose completed Monday–Friday weeks, at most 16")
    days = [first+timedelta(days=i) for i in range((last-first).days+1)]
    if any(sealed(day) for day in days):
        raise ValueError("Sealed interval")
    inputs, excluded, events = {}, {}, []
    for day in days:
        if not futures_session_is_open(datetime.combine(day,time(9,30),TRADING_TZ),symbol="MNQ"):
            continue
        try:
            rows,digest = read_session(owner,day,contract)
        except (ValueError,KeyError,TypeError,EOFError,OSError) as exc:
            reason = str(exc) if type(exc) is ValueError and re.fullmatch("[a-z_]+",str(exc)) else "unverified"
            excluded[day.isoformat()] = reason
            continue
        inputs[day.isoformat()] = digest
        events.extend(rows)
    return dict(version=VERSION,features=FEATURE_VERSION,contract=contract,inputs=inputs,excluded=excluded,
                status="Exploratory only. Group assignments are inferred. Cancellations are estimated from displayed reductions.",
                observations=events,comparisons=walk_forward(events,[d.isoformat() for d in days if d.weekday()==0]))
