"""Versioned zero-rate futures option gamma, in USD delta-notional per 1% move."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from math import exp, log, pi, sqrt

import numpy as np
from scipy.optimize import brentq
from scipy.special import ndtr

from .trading_day import trading_day_date

MODEL = "nq-black76-r0-sticky-strike-v1"
ASSUMPTION = "Estimated dealer positions assume dealers are long calls and short puts."
UNIT = "USD delta-notional change per 1% futures move"
YEAR = 365 * 86400
MAX_AGE = 5 * 86400
QUOTE_MAX_AGE = 90
SQRT_2PI = sqrt(2 * pi)


def premium(future, strike, years, iv, right):
    width = iv * sqrt(years)
    d1 = log(future / strike) / width + width / 2
    side = 1 if right == "C" else -1
    return side * (future * ndtr(side * d1) - strike * ndtr(side * (d1 - width)))


def implied_vol(future, strike, years, price, right):
    intrinsic = max(0, future - strike if right == "C" else strike - future)
    if years <= 0 or not intrinsic < price < (future if right == "C" else strike):
        return None
    try:
        return brentq(lambda vol: premium(future, strike, years, vol, right) - price, 1e-6, 6.0)
    except ValueError:
        return None


@dataclass
class Series:
    name: str
    delivery: str
    expiry: float | None
    expiry_day: str
    style: str
    strike: float
    right: str
    multiplier: float
    oi: int | None
    oi_at: float | None
    iv: float | None
    vol_at: float | None
    vol_source: str
    issue: str | None


def _crossings(price, strikes, basis, widths, weights):
    """Sign-changing roots on a bounded grid with extra near-expiry strike probes."""
    lo, hi = .95 * price, 1.05 * price
    if not len(weights) or not (np.any(weights > 0) and np.any(weights < 0)):
        return [], [lo, hi]
    # Combine identical kernels first, including exact call/put cancellations.
    kernels, inverse = np.unique(np.column_stack([strikes, basis, widths]), axis=0, return_inverse=True)
    net = np.bincount(inverse, weights=weights)
    keep = net != 0
    if not np.any(keep):
        return [], [lo, hi]
    k, offsets, width = kernels[keep].T
    weights = net[keep]
    def net_sign_value(x):
        f = x - offsets
        valid = f > 0
        if not valid.any():
            return 0.
        f, v = f[valid], width[valid]
        d = np.log(f / k[valid]) / v + v / 2
        # Common positive scaling avoids spurious crossings in empty tails.
        logs = np.log(np.abs(weights[valid]) * f / v) - .5 * d * d
        return float(np.dot(np.sign(weights[valid]), np.exp(logs - logs.max())))
    nodes = np.linspace(lo, hi, 321)
    # Sample narrow kernels around their strike even in the final seconds.
    narrow = (width * k < (hi - lo) / 160) & (k + offsets >= lo) & (k + offsets <= hi)
    centers = k[narrow] + offsets[narrow]
    if centers.size:
        extra = np.unique(np.round(np.concatenate([centers, centers - width[narrow] * k[narrow],
                                                   centers + width[narrow] * k[narrow]]), 4))
        extra = extra[(extra > lo) & (extra < hi)]
        if len(extra) > 1200:
            extra = extra[np.linspace(0, len(extra) - 1, 1200, dtype=int)]
        nodes = np.unique(np.concatenate([nodes, extra]))
    roots, prev_x, prev_sign = [], None, None
    for x in nodes:
        value = net_sign_value(x)
        if value == 0:
            continue
        if prev_sign is not None and (value > 0) != prev_sign:
            roots.append(round(brentq(net_sign_value, prev_x, x, xtol=.0001), 4))
        prev_x, prev_sign = x, value > 0
    return roots, [lo, hi]


def levels(chain, delivery, cutoff, scope, mark=None, inspect_price=None, *, primary_only=False, terminal=False, detail=True):
    """Rank gross concentrations using only one selected revision and one recorded mark."""
    if chain["model"] != MODEL:
        raise ValueError("Unsupported archived model version")
    micro = chain.get("micro_forwards", {}).get(delivery)
    reference = micro or chain["forwards"].get(delivery)
    session = trading_day_date(datetime.fromtimestamp(cutoff, timezone.utc)).isoformat()
    extra = {}
    if terminal:
        dates = sorted({r["expiry_day"] for r in chain["rows"] if r["expiry"] and r["expiry"] > cutoff})
        if scope == "next":
            scope = next((d for d in dates if d > session), "none")
        if scope == "auto":
            scope = "all"
        end = (date.fromisoformat(session) + timedelta(days=7)).isoformat()
        extra = dict(dates=dates, scope=scope)
        extra["series" if detail else "overlay"] = []
    exclusions = Counter()
    groups = defaultdict(lambda: dict(call=0., put=0., expirations=defaultdict(float), strikes=set()))
    expiry_totals = defaultdict(lambda: [0., 0.])
    kernels = []
    oi_times, vol_times, vol_sources = [], [], Counter()
    included = unknown_oi = in_scope = 0
    price = mark["price"] if mark else reference[0] if reference else None
    # Daily input rows carry dated marks. The display clock can move past an expiry.
    for raw in chain["rows"]:
        if scope == "today" and raw["expiry_day"] != session:
            continue
        if terminal and scope not in {"all", "today"}:
            if scope == "week":
                if not raw["expiry_day"] or not session <= raw["expiry_day"] <= end:
                    continue
            elif raw["expiry_day"] != scope:
                continue
        row = Series(**raw)
        in_scope += 1
        forward = chain["forwards"].get(row.delivery)
        issue = row.issue
        if row.expiry is not None and row.expiry <= cutoff:
            issue = "expired"
        elif not reference or not forward or abs(forward[1] - reference[1]) > 60:
            issue = "missing synchronized delivery basis"
        elif cutoff - forward[1] > MAX_AGE:
            issue = "stale delivery basis"
        elif row.oi_at is not None and cutoff - row.oi_at > MAX_AGE:
            issue = "stale open interest"
        elif row.vol_at is not None and cutoff - row.vol_at > MAX_AGE:
            issue = "stale volatility"
        elif chain["kind"] == "quotes" and (not row.vol_at or cutoff-row.vol_at > QUOTE_MAX_AGE
                                              or cutoff-forward[1] > QUOTE_MAX_AGE):
            issue = "stale options quote or underlying"
        if issue:
            exclusions[issue] += 1
            continue
        basis = reference[0] - forward[0]
        f = price - basis
        clock = mark["received"] if mark else forward[1]
        if f <= 0 or row.expiry <= clock:
            exclusions["invalid pricing interval"] += 1
            continue
        included += 1
        if row.oi_at is None:
            unknown_oi += 1
        else:
            oi_times.append(row.oi_at)
        vol_times.append(row.vol_at)
        vol_sources[row.vol_source] += 1
        if not row.oi and not terminal:
            continue
        width = row.iv * sqrt((row.expiry - clock) / YEAR)
        d1 = log(f / row.strike) / width + width / 2
        weight = row.oi * row.multiplier * .01
        dollars = exp(-.5 * d1 * d1) / SQRT_2PI * f / width * weight
        if terminal:
            if detail:
                extra["series"].append(dict(side=row.right, price=round(row.strike + basis, 6),
                                            strike=row.strike, expiry=row.expiry_day, delivery=row.delivery,
                                            oi=row.oi, iv=row.iv, exposure=dollars))
            else:
                extra["overlay"].append((row.right, round(row.strike+basis, 6), row.strike,
                                         row.expiry_day, row.oi, dollars, row.delivery))
            if not row.oi:
                continue
        kernels.append((row.strike, basis, width, weight if row.right == "C" else -weight))
        if dollars > 0:
            mapped = round(row.strike + basis, 6)
            group = groups[mapped]
            group["call" if row.right == "C" else "put"] += dollars
            group["expirations"][row.expiry] += dollars
            expiry_totals[row.expiry][0 if row.right=="C" else 1] += dollars
            group["strikes"].add((row.delivery, row.strike))
    if primary_only:
        # Side peaks can lie outside the chart's top ten gross concentrations.
        # Use the entire included universe and avoid a flip scan per replay fill.
        walls = []
        for side, field in (("C", "call"), ("P", "put")):
            candidates = [strike for strike, g in groups.items() if g[field] > 0]
            if not candidates:
                return None
            strike = min(candidates, key=lambda k: (-groups[k][field], abs(k-price), k))
            walls.append(dict(side=side, price=strike, exposure=groups[strike][field]))
        return dict(expiration=session, walls=walls, included=included, unknown_oi_age=unknown_oi)
    ranked = []
    for mapped, group in groups.items():
        c, p = group["call"], group["put"]
        expiry = sorted(group["expirations"].items(), key=lambda item: (-item[1], item[0]))
        ranked.append(dict(price=mapped, distance=mapped-price, gross=c+p, signed=c-p, call=c, put=p,
                           expirations=expiry, strikes=sorted(group["strikes"])))
    ranked.sort(key=lambda level: (-level["gross"], abs(level["distance"]), level["price"]))
    for rank, level in enumerate(ranked, 1):
        level["rank"] = rank
    major = []
    for side in (-1, 0, 1):
        strongest = [r for r in ranked if np.sign(r["distance"]) == side][:3 if side else 1]
        if strongest:
            major.append(min(strongest, key=lambda r: (abs(r["distance"]), r["rank"])))
    roots, bounds = [], None
    if price and kernels:
        roots, bounds = _crossings(price, *np.asarray(kernels).T)
    return dict(**extra, model=MODEL, unit=UNIT, assumption=ASSUMPTION, session=session, reference=price,
                daily_reference=reference, basis_method=("synchronized MNQ quote" if micro else "same-delivery NQ/MNQ point parity"),
                major=major, ranked_above=[r for r in ranked if r["distance"]>0][:10],
                ranked_below=[r for r in ranked if r["distance"]<0][:10], flips=roots, flip_range=bounds,
                inspected=next((r for r in ranked if r["price"]==inspect_price), None),
                expiry_totals=[dict(expiry=e, call=v[0], put=v[1], gross=sum(v), signed=v[0]-v[1])
                               for e,v in sorted(expiry_totals.items(), key=lambda i:-sum(i[1]))],
                coverage=dict(total=len(chain["rows"]), in_scope=in_scope, included=included, excluded=dict(exclusions),
                              unknown_oi_age=unknown_oi, vol_sources=dict(vol_sources)),
                oi_oldest=min(oi_times, default=None), vol_oldest=min(vol_times, default=None))
