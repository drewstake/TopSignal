"""Ephemeral chain state. Only bounded, derived metrics leave this module."""
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from datetime import datetime

import numpy as np
from scipy.special import ndtr

from .qqq_levels import EQUITY_CLOSE_LEAD, MULTIPLIER, SQRT_2PI, TRADING_TZ, YEAR, mapped, session, wall_window


def series(row):
    return row.day, row.side, row.strike


def greeks(spot, strikes, iv, seconds, calls):
    """Zero carry. Vanna per IV point, charm per elapsed calendar day."""
    years = np.maximum(seconds/YEAR, .000002)
    width = iv*np.sqrt(years)
    d1 = np.log(spot/strikes)/width + width/2
    d2 = d1-width
    density = np.exp(-.5*d1*d1)/SQRT_2PI
    delta = ndtr(d1) - np.logical_not(calls)
    gamma = density/(spot*width)
    vanna = -density*d2/iv*.01
    charm = density*d2/(2*years*365.25)
    return delta, gamma, vanna, charm


def model(rows, spot, gross, at, nearest):
    eligible = [r for r in rows if r.iv and session(r.day)[1]-EQUITY_CLOSE_LEAD > at]
    if not eligible:
        return dict(checked=0, coverage=0.)
    k, iv, seconds, calls, oi, gamma, delta = np.array([
        (r.strike, r.iv, session(r.day)[1]-EQUITY_CLOSE_LEAD-at, r.side == "C", r.oi, r.gamma,
         r.delta if r.delta is not None else np.nan) for r in eligible
    ]).T
    d, g, vanna, charm = greeks(spot, k, iv, seconds, calls)
    weights = oi*MULTIPLIER*np.where(calls, 1, -1)
    covered = (gamma*oi).sum()*spot**2
    good = np.isfinite(delta)

    def agreement(estimated_delta, estimated_gamma):
        return dict(gamma_error=float((abs(estimated_gamma-gamma)*oi).sum()*spot**2/covered) if covered else None,
                    delta_mae=float(abs(estimated_delta[good]-delta[good]).mean()) if good.any() else None)

    # Change only time to expiry for this diagnostic. Never choose the better fit for the model.
    late_delta, late_gamma, _, _ = greeks(spot, k, iv, seconds+EQUITY_CLOSE_LEAD, calls)
    result = dict(checked=len(k), delta_checked=int(good.sum()), coverage=float(covered/gross),
                  **agreement(d, g), options_close=agreement(late_delta, late_gamma),
                  delta_shares=float((d*weights).sum()), vanna_shares=float((vanna*weights).sum()),
                  charm_shares=float((charm*weights).sum()))
    # Require a matched near-ATM pair and comparable OTM 25-delta wings.
    front = [i for i, r in enumerate(eligible) if r.day == nearest and abs(k[i]-spot) <= .01*spot]
    atm = defaultdict(list)
    for i in front:
        atm[k[i]].append(i)
    pairs = [indices for indices in atm.values() if len(indices) == 2]
    if pairs:
        indices = min(pairs, key=lambda pair: abs(k[pair[0]]-spot))
        atm_iv = float(iv[indices].mean())
        result.update(atm_iv=atm_iv, move=float(spot*atm_iv*np.sqrt(seconds[indices[0]]/YEAR)))
    wings = {}
    for i, r in enumerate(eligible):
        if r.day != nearest or (k[i]-spot)*(1 if calls[i] else -1) <= 0:
            continue
        error = abs(abs(d[i])-.25)
        if error <= .08 and (r.side not in wings or error < wings[r.side][0]):
            wings[r.side] = (error, iv[i])
    if len(wings) == 2:
        result["skew"] = float(wings["P"][1]-wings["C"][1])
    return result


def explain(previous, rows, spot, at, net):
    """Sequential counterfactuals on the intersection. Leave unexplained change explicit."""
    old_at, old_spot, old_net, old = previous
    inputs = []
    for r in rows:
        p = old.get(series(r))
        expiry = session(r.day)[1]-EQUITY_CLOSE_LEAD
        if p and p.source == r.source and p.iv and r.iv and expiry > at and (p.oi or r.oi):
            inputs.append((r.strike, expiry, p.iv, r.iv, p.oi, r.oi, 1 if r.side == "C" else -1))
    if not inputs:
        return None
    k, expiry, prior_iv, iv, prior_oi, oi, sign = np.array(inputs).T

    def value(s, sigma, clock, positions):
        width = sigma*np.sqrt(np.maximum((expiry-clock)/YEAR, .000002))
        d = np.log(s/k)/width+width/2
        return float((sign*positions*s*np.exp(-.5*d*d)/(width*SQRT_2PI)).sum())

    base = value(old_spot, prior_iv, old_at, prior_oi)
    price = value(spot, prior_iv, old_at, prior_oi)
    vol = value(spot, iv, old_at, prior_oi)
    decay = value(spot, iv, at, prior_oi)
    inventory = value(spot, iv, at, oi)
    return dict(seconds=round(at-old_at, 2), matched=len(inputs), price=price-base, volatility=vol-price,
                time=decay-vol, reported_oi=inventory-decay, residual=net-old_net-(inventory-base))


def flow(rows, old, spot, at, since):
    # A volume delta is not a print. Apply the latest trade only as a proxy
    # when its timestamp advances, and never sign it against a later quote.
    totals = dict(contracts=0, buys=0, sells=0, priced=0, signed=0, premium=0., gamma=0.,
                  signed_gamma=0., compared=0, resets=0)
    leaders = []
    for r in rows:
        if r.volume is None:
            continue
        p = old.get(series(r))
        change = None
        if p and p.source == r.source and p.volume is not None:
            if r.volume >= p.volume:
                change = r.volume-p.volume
                totals["contracts"] += change
                totals["compared"] += 1
            else:
                totals["resets"] += 1
        if not r.volume:
            continue
        ratio = r.volume/r.oi if r.oi else None
        unusual = r.volume >= 100 and ratio is not None and ratio >= 2
        premium = pressure = gamma = None
        if change:
            gamma = r.gamma*change*spot**2
            totals["gamma"] += gamma
            if (r.last and r.traded and since < r.traded <= at
                    and (p.traded is None or r.traded > p.traded)):
                premium = change*r.last*MULTIPLIER
                totals["premium"] += premium
                totals["priced"] += change
                if (r.bid and r.ask and r.ask > r.bid and r.bid_at and r.ask_at
                        and 0 <= r.traded-r.bid_at <= 2 and 0 <= r.traded-r.ask_at <= 2
                        and r.bid <= r.last <= r.ask):
                    if r.last == r.ask or r.last == r.bid:
                        sign = 1 if r.last == r.ask else -1
                        pressure = "buy" if sign == 1 else "sell"
                        totals[pressure+"s"] += change
                        totals["signed"] += change
                        totals["signed_gamma"] += sign*gamma
        leaders.append(dict(side=r.side, strike=r.strike, expiry=r.day.isoformat(), volume=r.volume,
                            oi=r.oi, ratio=ratio, change=change, unusual=unusual, pressure=pressure,
                            premium=premium, gamma=gamma))
    if not totals["compared"]:
        for key in ("contracts", "gamma"):
            totals[key] = None
    if not totals["signed"]:
        for key in ("buys", "sells", "signed_gamma"):
            totals[key] = None
    if not totals["priced"]:
        totals["premium"] = None
    leaders.sort(key=lambda item: (item["change"] or 0, item["volume"]), reverse=True)
    unusual = [item for item in leaders if item["unusual"]]
    top = leaders[:4]
    top.extend(item for item in unusual[:2] if item not in top)
    return dict(**totals, unusual=len(unusual), leaders=top, seconds=round(at-since, 2) if old else None)


def clusters(groups, ratio, gross):
    # Non-overlapping $2 strike windows centred at listed concentrations.
    by_strike = defaultdict(float)
    for (_, strike), group in groups.items():
        if group["exposure"]:
            by_strike[strike] += group["exposure"]
    strikes = sorted(by_strike)
    result = []
    for center in sorted(by_strike, key=lambda k: (-by_strike[k], k)):
        if any(abs(center-c["strike"]) <= 2 for c in result):
            continue
        window = strikes[bisect_left(strikes, center-1):bisect_right(strikes, center+1)]
        if len(window) >= 2:
            exposure = sum(by_strike[k] for k in window)
            result.append(dict(strike=center, price=mapped(center, ratio), exposure=exposure,
                               share=exposure/gross, low=min(window), high=max(window)))
        if len(result) == 3:
            break
    return sorted(result, key=lambda item: -item["share"])


def changes(history, result, at):
    trends = []
    for minutes in (1, 5, 15):
        prior = next((v for v in reversed(history) if v[0] <= at-minutes*60), None)
        if not prior or at-prior[0] > minutes*60+20:
            continue
        clock, net, peaks, exposures, flip, _ = prior
        item = dict(minutes=minutes, seconds=round(at-clock, 1), net=result["net"]-net,
                    flip_shift=result["flip"]["strike"]-flip if flip and result["flip"] else None)
        flows = [v[5] for v in history if v[0] > clock] + [result["flow"]]
        if all(f["contracts"] is not None for f in flows) and any(f["signed"] for f in flows):
            item["signed_contracts"] = sum((f["buys"] or 0)-(f["sells"] or 0) for f in flows)
            item["classified"] = sum(f["signed"] for f in flows)
            item["signed_gamma"] = sum(f["signed_gamma"] or 0 for f in flows)
        for wall in result["walls"]:
            side, strike = wall["side"], wall["strike"]
            before = exposures.get((side, strike))
            pct = wall["exposure"]/before-1 if before else None
            wall.setdefault("changes", {})[str(minutes)] = pct
            if wall["rank"] == 1:
                item[side] = dict(shift=strike-peaks[side], change=pct)
        trends.append(item)
    return trends


class Intelligence:
    """At most one prior chain per scope and 100 short strike summaries."""

    def __init__(self):
        self.session = None
        self.prior = {}
        self.history = {}
        self.leaders = {}

    def begin(self, contract, at, scopes):
        # Never compute regular-session flow or wall changes against premarket.
        key = (contract, wall_window(at))
        if key != self.session:
            self.prior.clear()
            self.history.clear()
            self.leaders.clear()
            self.session = key
        keep = {tuple(days) for days in scopes.values()}
        for dates in list(self.history):
            if dates not in keep:
                self.history.pop(dates)
                self.prior.pop(dates, None)
                self.leaders.pop(dates, None)

    def analyze(self, result, rows, days, spot, ratio, at, groups, incomplete):
        key = tuple(days)
        gross = sum(result["totals"].values())
        net = result["net"]
        stats = model(rows, spot, gross, at, days[0])
        c = result["coverage"]
        used = len(rows)/(c["C"]+c["P"])
        error = stats.get("gamma_error")
        confidence = "low"
        if error is not None and stats["coverage"] >= .8 and error <= .25 and used >= .75:
            confidence = "medium"
            if (not incomplete and not c.get("invalid") and stats["coverage"] >= .98
                    and error <= .10 and used >= .95):
                confidence = "high"
        today = datetime.fromtimestamp(at, TRADING_TZ).date()
        zero = None
        if today in days:
            values = [r.gamma*r.oi*spot**2*(1 if r.side == "C" else -1) for r in rows if r.day == today]
            zero = dict(net=sum(values), share=sum(map(abs, values))/gross)
        peaks = {}
        for w in result["walls"]:
            w["strength"] = w["exposure"]/result["totals"][w["side"]]
            if w["rank"] == 1:
                peaks[w["side"]] = w["strike"]
        zone = clusters(groups, ratio, gross)
        close = any(abs(w["strike"]-spot) <= .001*spot and w["strength"] >= .15 for w in result["walls"])
        regime = "uncertain"
        if confidence != "low":
            regime = "balanced"
            if net/gross >= .10:
                regime = "pinning" if close and zero and zero["share"] >= .5 else "mean reversion"
            elif net/gross <= -.10:
                regime = "breakout" if close else "acceleration"
        previous = self.prior.get(key)
        history = self.history.setdefault(key, deque(maxlen=100))
        if previous and not 0 < at-previous[0] <= 25:
            previous = None
        flow_stats = flow(rows, previous[3] if previous else {}, spot, at, previous[0] if previous else at)
        # Contract-level volume and OI are shown only in the live panel.
        self.leaders[key] = (at, flow_stats.pop("leaders"))
        result.update(confidence=confidence, regime=regime, clusters=zone, zero=zero, model_check=stats,
                      flow=flow_stats, attribution=explain(previous, rows, spot, at, net) if previous else None)
        result["trends"] = changes(history, result, at)
        self.prior[key] = (at, spot, net, {series(r): r for r in rows})
        history.append((at, net, peaks, {k: g["exposure"] for k, g in groups.items() if g["exposure"]},
                        result["flip"]["strike"] if result["flip"] else None, flow_stats))
