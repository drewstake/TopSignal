"""Bounded point-in-time estimates from sampled Webull options. No trading callbacks.

The observer owns one instance and supplies already authorized, standard 100x series.
Clocks are epoch seconds outside Webull's millisecond messages. See docs/context-options.md.
"""
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from functools import lru_cache
from math import floor, sqrt
import re
from statistics import median

from .qqq_levels import (
    CONTRACT, EQUITY_CLOSE_LEAD, MULTIPLIER, TRADING_TZ, Option, Quote, flip_level,
    number, optional, session, size,
)
from .wall_reaction import reaction


SYMBOLS = ("NDX", "SPX", "SPY", "VIX", "QQQ")
OSI = re.compile(r"(NDXP?|SPXW?|VIXW?|SPY|QQQ)([0-9]{6})([CP])([0-9]{8})")
AGE = 30
FLOW_SECONDS = 60
LARGE_PREMIUM = 100_000
MAX_PRINT_KEYS = 32_768


@lru_cache(maxsize=4096)
def parse_code(code):
    match = OSI.fullmatch(code) if isinstance(code, str) else None
    if not match or not int(match[4]):
        raise ValueError("Invalid standard option symbol")
    return match[1], datetime.strptime(match[2], "%y%m%d").date(), match[3], int(match[4])/1000


def option_window(symbol, now):
    """Conservative exchange windows. Holiday overrides may omit special GTH hours."""
    local = datetime.fromtimestamp(now, TRADING_TZ)
    day = local.date()
    if symbol in ("SPX", "VIX"):
        if local.time() >= time(20, 15):
            day += timedelta(days=1)
        hours = session(day)
        if hours and now < hours[0]-300:
            start = datetime.combine(day-timedelta(days=1), time(20, 15), TRADING_TZ).timestamp()
            return day, start, hours[0]-300
        if hours and datetime.fromtimestamp(hours[1], TRADING_TZ).hour == 16:
            hours = hours[0], hours[1]+45*60
    else:
        hours = session(day)
    if hours and hours[0] <= now < hours[1]:
        return day, *hours


def _active(root, expiry, day, at):
    if expiry != day:
        return expiry > day
    # Standard index roots settle AM. They no longer trade on expiration day.
    if root in ("NDX", "SPX", "VIX", "VIXW"):
        return False
    return at < session(day)[1]-EQUITY_CLOSE_LEAD


def _snapshot(symbol, code, raw, received):
    root, day, side, strike = parse_code(code)
    if root[:3] != symbol:
        raise ValueError("Wrong underlying")
    if isinstance(raw, Option):
        if (raw.day, raw.side, raw.strike, raw.source) != (day, side, strike, "webull"):
            raise ValueError("Unmatched option")
        return raw
    if (str(raw.get("delay_minutes")) != "0" or number(raw["strike_price"], 1e5) != strike
            or number(raw.get("multiplier", MULTIPLIER), 1e4) != MULTIPLIER):
        raise ValueError("Unverified option")
    quoted = number(raw["quote_time"], 1e14)/1000
    bid, ask = (optional(raw.get(k), 1e5, zero=True) for k in ("bid", "ask"))
    if quoted > received or not ask or bid is None or bid > ask:
        raise ValueError("Unusable quote")
    return Option(side, day, strike, size(raw.get("open_interest")), optional(raw.get("gamma"), 10, zero=True),
                  optional(raw.get("imp_vol"), 6), quoted, volume=size(raw.get("volume")),
                  bid=bid, ask=ask, source="webull")


def _fresh(q, now, age=4):
    return (q and optional(q.price, 1e6) and 0 <= now-q.at < age
            and (q.received is None or q.at <= q.received <= now)
            and (q.published is None or (q.received or q.at) <= q.published <= now))


def _parity(symbol, rows, day, now):
    """Same-day European K+C-P, zero carry. Require simultaneous, tight and agreeing pairs."""
    pairs = defaultdict(dict)
    for code, r in rows.items():
        if (r.day == day and code.startswith(("NDXP", "SPXW")) and now-r.quoted < 4
                and r.bid and r.ask and r.ask > r.bid):
            pairs[r.strike][r.side] = r
    estimates = []
    tolerance = 2.5 if symbol == "NDX" else .75
    for strike, pair in pairs.items():
        if len(pair) < 2:
            continue
        c, p = pair["C"], pair["P"]
        low, high = strike+c.bid-p.ask, strike+c.ask-p.bid
        price = (low+high)/2
        if (abs(c.quoted-p.quoted) <= 1 and high-low <= 2*tolerance
                and abs(price-strike) <= .005*strike):
            estimates.append((price, min(c.quoted, p.quoted), max(c.quoted, p.quoted)))
    if estimates:
        newest = max(x[2] for x in estimates)
        aligned = [(price, at) for price, at, _ in estimates if newest-at <= 1.5]
        values = [price for price, _ in aligned]
        if len(values) >= 3 and max(values)-min(values) <= tolerance:
            return Quote(median(values), min(at for _, at in aligned), now), newest


class _Basis:
    def __init__(self):
        self.key = self.source = self.verified = None
        self.pairs = deque(maxlen=7)

    def update(self, contract, future, index, newest, source, day, now):
        key = (contract, day)
        if key != self.key or (source and self.source != source):
            self.key, self.source, self.verified = key, source, None
            self.pairs.clear()
        opened, close = session(day)
        close -= EQUITY_CLOSE_LEAD
        if (not future or not opened <= future.at <= now < close
                or (self.pairs and future.at < self.pairs[-1][1])):
            return None
        # Recorder marks arrive about every five seconds. Never recalculate on
        # an asynchronous pair or advance its expiry without a new validation.
        if not index or max(newest, future.at)-min(index.at, future.at) > 1.5:
            if self.verified and 0 <= now-self.verified[1] < 12:
                return self.verified
            return None
        self.verified = None
        raw = future.price-index.price
        if abs(raw) > .05*index.price:
            self.pairs.clear()
            return None
        while self.pairs and now-min(self.pairs[0][:2]) > 60:
            self.pairs.popleft()
        if self.pairs and now-self.pairs[-1][0] > 30:
            self.pairs.clear()
        if not self.pairs or (index.at > self.pairs[-1][0] and future.at > self.pairs[-1][1]):
            self.pairs.append((index.at, future.at, raw))
        if len(self.pairs) >= 3:
            values = [p[2] for p in self.pairs]
            estimate = median(values)
            if max(values)-min(values) <= 5 and abs(raw-estimate) <= 2.5:
                self.verified = estimate, min(self.pairs[-1][:2])
                return self.verified


def _project(strike, basis, comparisons):
    price = None if basis is None else floor((strike+basis)*4+.5)/4
    overlap = [name for name, prices in comparisons.items()
               if price is not None and any(abs(price-p) <= 5 for p in prices)]
    return dict(strike=strike, price=price, overlap=overlap)


def _eligible(rows):
    """Only pair within one root, expiry and strike, never across AM/PM settlement."""
    return {code: r for code, r in rows.items()
            if r.oi is not None and r.gamma is not None
            and (other := rows.get(code[:-9]+("C" if r.side == "P" else "P")+code[-8:]))
            and other.oi is not None and other.gamma is not None}


def _rank(rows):
    totals = {s: Counter() for s in "CP"}
    for r in rows.values():
        totals[r.side][r.strike] += r.gamma*r.oi*MULTIPLIER
    if all(sum(x.values()) > 0 for x in totals.values()) and len(totals["C"]) >= 3:
        return totals


def _flip_inputs(rows, at):
    """Express AM time-to-settlement as an equivalent width in the existing PM solver."""
    for code, row in rows.items():
        if code[:-15] in ("SPX", "NDX") and row.iv:
            opened, close = session(row.day)
            # The zero-carry kernel uses only IV * sqrt(years). Leave observed IV unchanged.
            yield replace(row, iv=row.iv*sqrt((opened-at)/(close-EQUITY_CLOSE_LEAD-at)))
        else:
            yield row


def _positions(symbol, current, prior, today, basis, comparisons):
    rows = current.rows
    spot = current.spot
    scale = spot.price**2*.01 if spot else None
    ivs = [r.iv for r in rows.values() if r.iv]
    unusual = sorted((dict(code=k, volume=r.volume, oi=r.oi) for k, r in rows.items()
                      if r.oi and r.volume and r.volume >= max(100, 2*r.oi)),
                     key=lambda item: -item["volume"])[:3]
    info = dict(iv=median(ivs) if ivs else None, iv_change=None, unusual=unusual,
                oi_peaks=[], expirations=[], walls=[], concentrations=[], flip=None,
                net=None, net_change=None, migration=None, paired=0,
                net_gamma_oi=None, gamma_oi_change=None)
    if prior:
        shifts = [r.iv-prior.rows[k].iv for k, r in rows.items()
                  if r.iv and k in prior.rows and prior.rows[k].iv]
        if len(shifts) >= 2:
            info["iv_change"] = median(shifts)
    oi = {s: Counter() for s in "CP"}
    days = defaultdict(lambda: defaultdict(int))
    for r in rows.values():
        daily = days[r.day]
        if r.oi is not None:
            oi[r.side][r.strike] += r.oi
            daily[r.side] += r.oi
    for side, counts in oi.items():
        if counts and max(counts.values()):
            k, count = counts.most_common(1)[0]
            info["oi_peaks"].append(dict(side=side, strike=k, oi=count))
    valid = {} if symbol == "VIX" else _eligible(rows)
    info["paired"] = len(valid)
    for r in valid.values():
        days[r.day]["signed"] += (1 if r.side == "C" else -1)*r.gamma*r.oi*MULTIPLIER
    for day, counts in sorted(days.items()):
        net = counts["signed"]*scale if scale and "signed" in counts else None
        info["expirations"].append(dict(day=day.isoformat(), dte=(day-today).days,
                                        calls=counts.get("C"), puts=counts.get("P"), net=net,
                                        gamma_oi=counts.get("signed")))
    totals = _rank(valid)
    if not totals:
        return info
    for side, group in totals.items():
        strike, gamma = group.most_common(1)[0]
        info["walls"].append(dict(**_project(strike, basis, comparisons), side=side,
                                  gamma_oi=gamma, exposure=gamma*scale if scale else None,
                                  oi=oi[side][strike]))
    signed = {k: totals["C"][k]-totals["P"][k] for k in totals["C"]}
    info["net_gamma_oi"] = sum(signed.values())
    for sign in (1, -1):
        peaks = sorted((k for k in signed if sign*signed[k] > 0), key=lambda k: -sign*signed[k])
        for strike in peaks[:3]:
            gamma = signed[strike]
            info["concentrations"].append(dict(strike=strike, gamma_oi=gamma,
                                                exposure=gamma*scale if scale else None))
    if scale:
        net = info["net"] = info["net_gamma_oi"]*scale
        if symbol in ("NDX", "SPX"):
            gross = sum(sum(g.values()) for g in totals.values())*scale
            strike = flip_level(_flip_inputs(valid, current.at), spot.price, current.at, gross, net)
            if strike is not None and min(signed) <= strike <= max(signed):
                info["flip"] = _project(strike, basis, comparisons)
    if prior:
        keys = sorted(valid.keys() & _eligible(prior.rows).keys())
        latest, previous = (_rank({k: sample.rows[k] for k in keys}) for sample in (current, prior))
        if latest and previous:
            info["migration"] = {s: latest[s].most_common(1)[0][0]-previous[s].most_common(1)[0][0]
                                 for s in "CP"}
            now_g, old_g = (sum(g["C"].values())-sum(g["P"].values()) for g in (latest, previous))
            info["gamma_oi_change"] = now_g-old_g
            if scale and prior.spot and current.source == prior.source:
                info["net_change"] = now_g*scale-old_g*prior.spot.price**2*.01
    return info


@dataclass
class _Sample:
    at: float
    rows: dict
    spot: Quote | None
    source: str | None
    future: Quote | None
    contract: str | None
    window: tuple
    walls: tuple = ()


def _comparison(current, previous, iv=None):
    if (not previous or not current.future or not previous.future or not current.rows
            or not previous.rows or current.contract != previous.contract):
        return None
    futures_move = current.future.price-previous.future.price
    if iv is not None:
        # Compare inversely with matched VIX option IV. No VIX index/future proxy.
        move = -iv
    elif current.spot and previous.spot and current.source == previous.source:
        move = current.spot.price-previous.spot.price
    else:
        return None
    if move and futures_move:
        return "confirms" if move*futures_move > 0 else "diverges"


def _index_reaction(samples, now):
    # Global hours have sparse spot estimates. Test three actual observations,
    # never interpolating a touch or counting a repeated parity estimate twice.
    observed = []
    for s in samples:
        if not s.spot or now-s.at > 30:
            continue
        if observed and s.spot.at == observed[-1].spot.at:
            continue
        if observed and (s.source != observed[-1].source or
                         not 0 < s.spot.at-observed[-1].spot.at <= 15):
            observed.clear()
        observed.append(s)
    for i in range(len(observed)-1, 1, -1):
        before, touch, after = observed[i-2:i+1]
        if now-after.at > 10:
            break
        for side, strike in after.walls:
            if (side, strike) not in before.walls or (side, strike) not in touch.walls:
                continue
            for sign in (1, -1):
                if (sign*(before.spot.price-strike) > 0 and sign*(touch.spot.price-strike) <= 0
                        and sign*(after.spot.price-strike) >= .05):
                    return dict(side=side, strike=strike, at=after.at,
                                direction="reclaim" if sign == 1 else "reject")


def _reaction(samples, now):
    # Resolve a known level across the touch and recovery, as in the existing SPY study.
    rows = [(s.at, s.spot.at, s.spot.price, s.walls, s.source) for s in samples
            if s.spot and now-30 <= s.at <= now]
    if not rows or rows[-1][0] != now:
        return None
    hits = [(hit["seconds_before"], sign, hit) for sign in (1, -1) if (hit := reaction(rows, now, sign))]
    if hits:
        age, sign, hit = min(hits)
        return dict(side=hit["option"], strike=hit["strike"], at=now-age,
                    direction="reclaim" if sign == 1 else "reject")


def _classify(quote, at, price):
    if (quote and quote.bid and quote.ask and quote.bid < quote.ask
            and 0 < at-quote.quoted <= 2):
        if price == quote.ask:
            return "buy"
        if price == quote.bid:
            return "sell"
    return "unknown"


class _Series:
    """One underlying's point-in-time inputs. Drop old rows in memory only."""
    def __init__(self):
        self.quotes = defaultdict(lambda: deque(maxlen=32))
        self.executions = {}
        self.overflow_until = 0
        self.samples = deque(maxlen=160)

    def add_prints(self, code, rows, received):
        root, expiry, _, strike = parse_code(code)
        window = option_window(root[:3], received)
        if not window or not _active(root, expiry, window[0], received):
            return []
        counts = Counter()
        for raw in rows:
            stamp = int(raw["time"])
            if not max(received-FLOW_SECONDS, window[1]) <= stamp/1000 <= received:
                continue
            price, volume = number(raw["price"], 1e5), size(raw["volume"])
            side = raw.get("side") or ""
            if not volume or side not in {"", "B", "S", "G", "L", "N", "NB", "NS"}:
                raise ValueError("Invalid option print")
            counts[code, stamp, price, volume, side] += 1
        added = []
        for key, count in counts.items():
            _, stamp, price, volume, _ = key
            existing = self.executions.get(key)
            if existing and existing[0] >= count:
                continue
            at = stamp/1000
            if not existing and len(self.executions) >= MAX_PRINT_KEYS:
                self.overflow_until = max(self.overflow_until, at+FLOW_SECONDS)
                continue
            # Both the quote and the prior wall must have been seen before execution.
            quote = next((r for seen, r in reversed(self.quotes.get(code, ())) if seen < at), None)
            sample = next((s for s in reversed(self.samples) if 0 < at-s.at <= 4 and s.window == window), None)
            near = None
            if sample and sample.walls:
                near = any(abs(strike-k) <= .001*k for _, k in sample.walls)
            direction = _classify(quote, at, price)
            self.executions[key] = count, received, direction, near
            for i in range(existing[0] if existing else 0, count):
                added.append((*key, i+1))
        return added

    def flow(self, now, window):
        self.executions = {k: v for k, v in self.executions.items()
                           if now-FLOW_SECONDS < k[1]/1000 and window and k[1]/1000 >= window[1]}
        if not self.executions or now < self.overflow_until:
            return None
        legs = {}
        for (code, stamp, *_), (_, received, _, _) in self.executions.items():
            if received <= now and legs.setdefault(stamp, code) != code:
                legs[stamp] = None
        if not legs:
            return None
        tally, repeated, strikes, days = Counter(), Counter(), Counter(), Counter()
        for (code, stamp, price, volume, _), (count, received, direction, near) in self.executions.items():
            if received > now:
                continue
            _, expiry, side, strike = parse_code(code)
            single = volume*price*MULTIPLIER
            premium = single*count
            tally["contracts"] += volume*count
            tally["calls" if side == "C" else "puts"] += premium
            # Same-millisecond prints on several contracts may be legs of a spread.
            tally[direction if legs[stamp] else "unknown"] += premium
            if near is not None:
                tally["near_wall"] += premium if near else 0
            if single >= LARGE_PREMIUM:
                tally["large"] += count
                repeated[code] += count
            strikes[strike] += premium
            days[expiry] += premium
        return dict(at=max(legs)/1000, contracts=tally["contracts"], calls=tally["calls"], puts=tally["puts"],
                    buy=tally["buy"], sell=tally["sell"], unknown=tally["unknown"], near_wall=tally.get("near_wall"),
                    large=tally["large"], repeated=sum(n >= 2 for n in repeated.values()),
                    by_strike=[dict(strike=k, premium=v) for k, v in strikes.most_common()],
                    by_expiry=[dict(day=d.isoformat(), premium=v) for d, v in days.most_common()])

    def current(self, now, window):
        rows = {}
        for code, history in list(self.quotes.items()):
            if now-history[-1][0] > 90:
                del self.quotes[code]
                continue
            r = next((r for at, r in reversed(history) if at <= now), None)
            if (r and window and window[1] <= r.quoted <= now and now-r.quoted < AGE
                    and _active(code[:-15], r.day, window[0], now)):
                rows[code] = r
        return rows


class ContextOptions:
    """Single-writer analysis on the observer thread. Feed requests never originate here."""
    def __init__(self):
        self.series = {symbol: _Series() for symbol in SYMBOLS}
        self.basis = _Basis()

    def snapshots(self, symbol, raw_rows, received_s):
        """Return accepted inputs for optional archiving. Ignore bad rows in isolation."""
        series = self.series[symbol]
        rows = raw_rows.items() if isinstance(raw_rows, dict) else (
            (raw.get("symbol"), raw) for raw in raw_rows if isinstance(raw, dict))
        added = []
        for code, raw in rows:
            try:
                row = _snapshot(symbol, code, raw, received_s)
                if not row.quoted or not 0 <= received_s-row.quoted < AGE or not session(row.day):
                    continue
                history = series.quotes[code]
                if history and (received_s < history[-1][0] or row.quoted < history[-1][1].quoted):
                    continue
                history.append((received_s, row))
                added.append((code, row.quoted, row.bid, row.ask, row.oi, row.gamma, row.iv, row.volume))
            except (TypeError, ValueError, KeyError, OverflowError):
                continue
        return added

    def prints(self, code, raw_rows, received_s):
        """Accept only zero-delay, exact-code tick result lists as verified by the caller."""
        root = parse_code(code)[0]
        return self.series[root[:3]].add_prints(code, raw_rows, received_s)

    def view(self, now, *, spots, contract, future, qqq_levels=(), nq_levels=()):
        comparisons = {name: [v for p in levels if (v := optional(p, 1e6))]
                       for name, levels in (("QQQ", qqq_levels), ("NQ", nq_levels))}
        result = dict(comparison=dict(spx=None, spy=None, vix=None))
        if not CONTRACT.fullmatch(contract or "") or not _fresh(future, now, 7):
            future = None
        for symbol, series in self.series.items():
            window = option_window(symbol, now)
            rows = series.current(now, window)
            flow = series.flow(now, window)
            if not window:
                series.samples.clear()
                result[symbol] = dict(status="closed", flow=None)
                continue
            day, opened, closed = window
            spot = newest = source = basis = basis_expires = basis_at = None
            if symbol != "VIX" and session(day)[0] <= now < session(day)[1]-EQUITY_CLOSE_LEAD:
                direct = spots.get(symbol)
                if _fresh(direct, now) and direct.at >= opened:
                    spot, newest, source = direct, direct.at, "cash"
            if not spot and symbol in ("NDX", "SPX") and (estimate := _parity(symbol, rows, day, now)):
                spot, newest = estimate
                source = "parity"
            if symbol == "NDX":
                validated = self.basis.update(contract, future, spot, newest, source, day, now)
                if validated:
                    basis, basis_at = validated
                    basis_expires = min(basis_at+12, future.at+7, session(day)[1]-EQUITY_CLOSE_LEAD)
                    source = self.basis.source
            samples = series.samples
            while samples and (samples[0].at < now-65 or samples[0].window != window):
                samples.popleft()
            prior = next((s for s in reversed(samples) if s.at <= now-60 and (not spot or s.spot)), None)
            current = _Sample(now, rows, spot, source, future, contract, window)
            info = _positions(symbol, current, prior, day, basis, comparisons)
            if symbol == "NDX":
                info["overlap_sources"] = [k for k, v in comparisons.items() if v and basis is not None]
            current.walls = tuple((w["side"], w["strike"]) for w in info["walls"])
            if samples and samples[-1].at == now:
                samples.pop()
            if not samples or samples[-1].at < now:
                samples.append(current)
            if symbol.lower() in result["comparison"]:
                iv = info["iv_change"] if symbol == "VIX" else None
                result["comparison"][symbol.lower()] = _comparison(current, prior, iv)
            overflow = now < series.overflow_until
            if not rows:
                result[symbol] = dict(status="stale" if series.quotes else "unavailable", flow=flow,
                                      flow_overflow=overflow)
                continue
            quoted = max(r.quoted for r in rows.values())
            if any(r.day == day for r in rows.values()):
                closed = min(closed, session(day)[1]-EQUITY_CLOSE_LEAD)
            result[symbol] = dict(status="live", quoted=quoted, contracts=len(rows), **info,
                                  expires=min(closed, min(r.quoted for r in rows.values())+AGE),
                                  spot=spot.price if spot else None, flow_overflow=overflow,
                                  spot_source=source, basis=basis, basis_at=basis_at, basis_expires=basis_expires,
                                  reaction=(_index_reaction(samples, now) if symbol == "SPX" else
                                            _reaction(samples, now) if spot else None), flow=flow)
        return result
