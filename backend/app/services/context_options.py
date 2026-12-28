"""Bounded point-in-time estimates from Webull and Public options. No trading callbacks.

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
    number, optional, session, size, wall_window,
)
from .wall_reaction import reaction


SYMBOLS = ("NDX", "SPX", "SPY", "VIX", "QQQ")
INDEXES = ("NDX", "SPX", "VIX")
OSI = re.compile(r"(NDXP?|SPXW?|VIXW?|SPY|QQQ)([0-9]{6})([CP])([0-9]{8})")
AGE = 30
# A large rolling chain will almost always have a quote about to expire.
# Leave enough time for a frame to reach the UI without extending any quote.
INDEX_AGE = AGE-4
MAX_PUBLIC_CONTRACTS = 32_768
BASIS_HOLD_SECONDS = 12
FLOW_SECONDS = 60
LARGE_PREMIUM = 100_000
MAX_PRINT_KEYS = 32_768


@lru_cache(maxsize=65_536)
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
    elif symbol in ("SPY", "QQQ"):
        hours = wall_window(now)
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
        oldest = min(c.quoted, p.quoted)
        newest = max(c.bid_at or c.quoted, c.ask_at or c.quoted,
                     p.bid_at or p.quoted, p.ask_at or p.quoted)
        if (newest-oldest <= 1 and high-low <= 2*tolerance
                and abs(price-strike) <= .005*strike):
            estimates.append((price, oldest, newest))
    if estimates:
        newest = max(x[2] for x in estimates)
        aligned = [(price, at) for price, at, _ in estimates if newest-at <= 1.5]
        values = [price for price, _ in aligned]
        if len(values) >= 3 and max(values)-min(values) <= tolerance:
            return Quote(median(values), min(at for _, at in aligned), now), newest


class _Basis:
    def __init__(self):
        self.key = self.source = self.verified = self.cash_at = None
        self.pairs = deque(maxlen=7)

    def recent_cash(self, contract, day, now):
        # Don't discard a developing cash basis during a single missed poll.
        # A hold is still limited by the original synchronized observation.
        return (self.key == (contract, day) and self.cash_at is not None
                and 0 <= now-self.cash_at < BASIS_HOLD_SECONDS)

    def update(self, contract, future, index, newest, source, day, now):
        key = (contract, day)
        if key != self.key or (source and self.source != source):
            self.key, self.source, self.verified, self.cash_at = key, source, None, None
            self.pairs.clear()
        if source == "cash":
            self.cash_at = index.at
        opened, close = session(day)
        close -= EQUITY_CLOSE_LEAD
        if (not future or not opened <= future.at <= now < close
                or (self.pairs and future.at < self.pairs[-1][1])):
            return None
        # Recorder marks arrive about every five seconds. Never recalculate on
        # an asynchronous pair or advance its expiry without a new validation.
        if not index or max(newest, future.at)-min(index.at, future.at) > 1.5:
            if self.verified and 0 <= now-self.verified[1] < BASIS_HOLD_SECONDS:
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
    public = 0
    for r in rows.values():
        public += r.source == "public"
        daily = days[r.day]
        if r.oi is not None:
            oi[r.side][r.strike] += r.oi
            daily[r.side] += r.oi
    info["sources"] = dict(public=public, webull=len(rows)-public)
    for side, counts in oi.items():
        if counts and max(counts.values()):
            k, count = counts.most_common(1)[0]
            info["oi_peaks"].append(dict(side=side, strike=k, oi=count))
    valid = _eligible(rows)
    info["paired"] = len(valid)
    vix_strikes = defaultdict(set)
    for r in valid.values():
        weight = r.gamma*r.oi*MULTIPLIER
        days[r.day]["signed"] += weight if r.side == "C" else -weight
        if symbol == "VIX" and weight:
            vix_strikes[r.day].add(r.strike)
            days[r.day]["weight_"+r.side] += weight
    for day, counts in sorted(days.items()):
        if symbol == "VIX" and (len(vix_strikes[day]) < 3 or
                                not counts["weight_C"] or not counts["weight_P"]):
            counts.pop("signed", None)
        net = counts["signed"]*scale if scale and "signed" in counts else None
        info["expirations"].append(dict(day=day.isoformat(), dte=(day-today).days,
                                        calls=counts.get("C"), puts=counts.get("P"), net=net,
                                        gamma_oi=counts.get("signed")))
    if symbol == "VIX":
        # Different expirations reference different forwards. Never pool them,
        # scale by the cash index, or infer a futures level from these weights.
        return info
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
    if prior and (symbol != "NDX" or current.contract == prior.contract):
        keys = sorted(valid.keys() & _eligible(prior.rows).keys())
        latest, previous = (_rank({k: sample.rows[k] for k in keys}) for sample in (current, prior))
        if latest and previous:
            info["migration"] = {s: latest[s].most_common(1)[0][0]-previous[s].most_common(1)[0][0]
                                 for s in "CP"}
            now_g, old_g = (sum(g["C"].values())-sum(g["P"].values()) for g in (latest, previous))
            info["gamma_oi_change"] = now_g-old_g
            if symbol == "NDX":
                # Keep the rotating sample intact. Revalue the intersection at
                # one common spot so composition and a new scale cannot move it.
                info["matched"] = dict(
                    version=1, contracts=len(keys), prior_at=prior.at,
                    expirations=sorted({valid[k].day.isoformat() for k in keys}),
                    gamma_oi=now_g, previous_gamma_oi=old_g,
                    net=now_g*scale if scale else None,
                    change=(now_g-old_g)*scale if scale else None)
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
        # Only Webull quote history may classify Webull executions. The Public
        # chain needs one immutable observation per code; samples retain past
        # selections by reference for matched 60-second comparisons.
        self.public = {}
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

    def current(self, now, window, max_age):
        rows = {}
        for code, history in list(self.quotes.items()):
            if now-history[-1][0] > 90:
                del self.quotes[code]
                continue
            r = next((r for at, r in reversed(history) if at <= now), None)
            if (r and window and window[1] <= r.quoted <= now and now-r.quoted < max_age
                    and _active(code[:-15], r.day, window[0], now)):
                rows[code] = r
        expired = []
        for code, (seen, r) in self.public.items():
            if now-seen > 90:
                expired.append(code)
            if (not window or seen > now or r.quoted < window[1] or now-r.quoted >= max_age
                    or not _active(code[:-15], r.day, window[0], now)):
                continue
            # Public rows always contain both gamma and OI. Prefer a complete
            # row, then the newest quote, retaining Webull on an exact tie.
            w = rows.get(code)
            if not w or w.gamma is None or w.oi is None or w.quoted < r.quoted:
                rows[code] = r
        for code in expired:
            del self.public[code]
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

    def public_chain(self, symbol, rows, received_s):
        """Accept parsed index rows only, independently of the Webull tape."""
        if symbol not in INDEXES or not isinstance(rows, dict):
            return 0
        today = datetime.fromtimestamp(received_s, TRADING_TZ).date()
        hours = session(today)
        if not hours or not hours[0] <= received_s < hours[1]:
            return 0
        chain = self.series[symbol].public
        added = 0
        for code, row in rows.items():
            try:
                root, day, side, strike = parse_code(code)
                if (root[:3] != symbol or not isinstance(row, Option)
                        or (row.day, row.side, row.strike, row.source) != (day, side, strike, "public")
                        or not session(day) or not _active(root, day, today, received_s)
                        or not 0 < row.bid <= row.ask <= 1e5
                        or row.quoted != min(row.bid_at, row.ask_at) or row.quoted < hours[0]
                        or not row.quoted <= row.ask_at <= received_s
                        or not row.quoted <= row.bid_at <= received_s
                        or not 0 <= received_s-row.quoted < INDEX_AGE
                        or not 0 <= row.gamma <= 10 or isinstance(row.gamma, bool)
                        or row.oi is None or size(row.oi) != row.oi
                        or (row.iv is not None and optional(row.iv, 6) != row.iv)
                        or (row.volume is not None and size(row.volume) != row.volume)):
                    continue
                previous = chain.get(code)
                if previous:
                    if received_s < previous[0] or row.quoted < previous[1].quoted:
                        continue
                elif len(chain) >= MAX_PUBLIC_CONTRACTS:
                    continue
                chain[code] = (received_s, row)
                added += 1
            except (TypeError, ValueError, OverflowError):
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
            rows = series.current(now, window, INDEX_AGE if symbol in INDEXES else AGE)
            flow = series.flow(now, window)
            if not window:
                series.samples.clear()
                result[symbol] = dict(status="closed", flow=None)
                continue
            day, opened, closed = window
            spot = newest = source = basis = basis_expires = basis_at = None
            cash_open = opened if symbol in ("SPY", "QQQ") else session(day)[0]
            if symbol != "VIX" and cash_open <= now < session(day)[1]-EQUITY_CLOSE_LEAD:
                direct = spots.get(symbol)
                if _fresh(direct, now) and direct.at >= opened:
                    spot, newest, source = direct, direct.at, "cash"
            if (not spot and symbol in ("NDX", "SPX")
                    and not (symbol == "NDX" and self.basis.recent_cash(contract, day, now))
                    and (estimate := _parity(symbol, rows, day, now))):
                spot, newest = estimate
                source = "parity"
            if symbol == "NDX":
                validated = self.basis.update(contract, future, spot, newest, source, day, now)
                if validated:
                    basis, basis_at = validated
                    basis_expires = min(basis_at+BASIS_HOLD_SECONDS, future.at+7,
                                        session(day)[1]-EQUITY_CLOSE_LEAD)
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
                result[symbol] = dict(status="stale" if series.quotes or series.public else "unavailable", flow=flow,
                                      flow_overflow=overflow)
                continue
            quoted = max(r.quoted for r in rows.values())
            if any(r.day == day for r in rows.values()):
                closed = min(closed, session(day)[1]-EQUITY_CLOSE_LEAD)
            result[symbol] = dict(status="live", quoted=quoted, contracts=len(rows), **info,
                                  expires=min(closed, min(r.quoted for r in rows.values())+AGE),
                                  spot=spot.price if spot else None, spot_at=spot.at if spot else None,
                                  flow_overflow=overflow,
                                  spot_source=source, basis=basis, basis_at=basis_at, basis_expires=basis_expires,
                                  reaction=(_index_reaction(samples, now) if symbol == "SPX" else
                                            _reaction(samples, now) if spot else None), flow=flow)
        return result
