"""Descriptive same-minute comparisons on verified independent book totals."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from statistics import median
from threading import BoundedSemaphore
from time import monotonic

from tools.depth_features import FEATURE_VERSION

from . import mnq_coverage as coverage
from .probabilistic_shadow import cache_root, scope_hash
from .trading_day import TRADING_TZ, futures_session_is_open, trading_day_date

_reader = BoundedSemaphore(1)
METRICS = ("spread", "depth", "volume")
SEALED = ("2027-01-04", "2027-02-12")


def sealed(day):
    return SEALED[0] <= day.isoformat() <= SEALED[1]


def observed_window(owner, contract, start, stop, deadline, *, quotes=None):
    """Keep the last receipt per second, rejecting any bad observation in the window."""
    rows = {}
    source = None
    last = None
    reason = None
    def accept(key, manifest, events):
        nonlocal last, source, reason
        if monotonic() > deadline:
            raise TimeoutError
        for event in events:
            at = coverage.timestamp(event["received_at"]).timestamp()
            if not start <= at < stop or event["contract_id"] != contract:
                continue
            p = event["payload"]
            stream = (manifest["capture_id"], p["source_capture_id"], p["generation"])
            if (source and stream != source) or (last and (at < last[0] or event["index"] != last[1]+1)):
                reason = "boundary"
            last, source = (at, event["index"]), stream
            quality = coverage.quality(p)
            if quality != coverage.GOOD:
                reason = quality
            nearest = p["nearest"]["10"]
            features = p["features"]
            volume = features["activity"]["5"]["traded_volume"]
            depth = nearest["bid_contracts"]+nearest["ask_contracts"]
            if (features["feature_version"] != FEATURE_VERSION or features["tick_size"] != .25
                    or min(nearest["bid_levels"],nearest["ask_levels"]) != 10
                    or not all(map(coverage.number,[volume,depth,p["spread"]]))
                    or volume < 0 or depth <= 0 or p["spread"] <= 0):
                reason = "incomplete_features"
                continue
            best = p["nearest"]["1"]
            if not all(coverage.number(best[k]) and best[k]>0 for k in ("bid_contracts","ask_contracts")):
                reason = "incomplete_features"
                continue
            point = dict(at=at, index=p["source_index"], capture=p["source_capture_id"],
                         bid=p["best_bid"], ask=p["best_ask"], bid_size=best["bid_contracts"],
                         ask_size=best["ask_contracts"], spread=p["spread"]*4, depth=depth, volume=volume)
            rows[int(at)] = point
            if quotes is not None:
                quotes.append(point)

    try:
        spans, errors, _ = coverage.market_facts(cache_root(), scope_hash(str(owner)), start, stop,
                                                observe=accept, persist=False)
    except coverage.ERRORS:
        return [], "unreadable"
    if monotonic() > deadline:
        raise TimeoutError
    if reason or errors or any(r[3] == "hole" for r in spans):
        return [], reason or "unreadable"
    if len(rows) != stop-start:
        return [], "missing_seconds"
    ordered = [rows[t] for t in range(start,stop)]
    if any(a["index"] >= b["index"] for a,b in zip(ordered,ordered[1:])):
        return [], "source_order"
    return ordered, None


def summarize(rows):
    return {k:median(r[k] for r in rows) for k in METRICS}


def compare(rows, baseline):
    current = summarize(rows)
    normal = summarize(baseline)
    metrics = {}
    for key,value in current.items():
        rank = sum((b[key] < value) + .5*(b[key] == value) for b in baseline)
        metrics[key] = dict(value=value, median=normal[key], percentile=round(100*rank/len(baseline),1))
    shocks = []
    since = None
    restored = 0
    for row in rows:
        if since is None and (row["depth"] < .5*normal["depth"] or row["spread"] >= 2*normal["spread"]):
            since = row["at"]
        if since is not None:
            good = row["depth"] >= .8*normal["depth"] and row["spread"] <= normal["spread"]
            restored = restored+1 if good else 0
            if restored == 2:
                shocks.append(dict(start=since,recovery=round(row["at"]-since,2)))
                since, restored = None, 0
    if since is not None:
        shocks.append(dict(start=since,recovery=None))
    return dict(metrics=metrics,shocks=shocks)


def conditions(owner, contract, *, now=None):
    now = now or datetime.now(timezone.utc)
    # The independent writer seals on rotation. Show an explicit historical
    # minute, never label a partially recorded minute as current liquidity.
    local = (now-timedelta(seconds=130)).astimezone(TRADING_TZ).replace(second=0,microsecond=0)
    result = dict(contract=contract, at=local.timestamp(), version=FEATURE_VERSION, sessions=[],
                  excluded={}, metrics=None, shocks=[])
    if sealed(trading_day_date(local)) or not futures_session_is_open(local, symbol=contract):
        return dict(result,reason="closed_or_reserved")
    deadline = monotonic()+15
    if not _reader.acquire(blocking=False):
        return dict(result,reason="busy")
    try:
        def read(t):
            at = int(t.timestamp())
            return observed_window(owner,contract,at,at+60,deadline)
        rows, reason = read(local)
        if reason:
            return dict(result,reason=reason)
        result["observed"] = summarize(rows)
        baseline = []
        excluded = Counter()
        for days in range(1,22):
            previous = local-timedelta(days=days)
            session = trading_day_date(previous)
            if (sealed(session) or session >= trading_day_date(local)
                    or not futures_session_is_open(previous, symbol=contract)):
                continue
            sample, reason = read(previous)
            if reason:
                excluded[reason] += 1
            else:
                baseline.append(summarize(sample))
                result["sessions"].append(session.isoformat())
            if len(baseline)+sum(excluded.values()) == 10:
                break
        result["excluded"] = dict(excluded)
        return dict(result, **compare(rows,baseline)) if len(baseline)>=3 else dict(result,reason="short_baseline")
    except TimeoutError:
        return dict(result, reason="read_limit")
    finally:
        _reader.release()
