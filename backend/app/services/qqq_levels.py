"""Personal QQQ display model. All clocks are UTC epoch seconds unless noted."""
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from math import floor, isfinite
import re
from statistics import median

import numpy as np

from .nasdaq_gex_import import timestamp
from .nasdaq_gex_model import SQRT_2PI, _crossings
from .trading_day import TRADING_TZ, futures_holiday_schedule

LEGACY_MODEL = "qqq-public-gamma-ratio-v1"
MODEL = "qqq-webull-primary-gamma-ratio-v3"
READABLE_MODELS = (MODEL, LEGACY_MODEL, "qqq-public-gamma-ratio-v2")
YEAR = 365.25 * 86400
MULTIPLIER = 100
# QQQ options close 15 minutes after the equity benchmark, including early closes.
EQUITY_CLOSE_LEAD = 15 * 60
PREMARKET_LEAD = 2 * 3600
OPENING_BREAK = 5 * 60
CONTRACT = re.compile(r"CON\.F\.US\.[EM]?NQ\.([HMUZ]\d{2})")
OSI = re.compile(r"QQQ(\d{6})([CP])(\d{8})")
SPY_OSI = re.compile(r"SPY(\d{6})([CP])(\d{8})")
MAX_WALLS = 5


@lru_cache(maxsize=512)
def session(day: date):
    """ETF calendar. CME shortened sessions on US equity holidays are closed here."""
    holiday = futures_holiday_schedule(day, symbol="NQ")
    if day.weekday() >= 5 or (holiday and holiday.name not in {
        "Christmas Eve", "Independence Day Eve", "Day After Thanksgiving"
    }):
        return None
    early = holiday is not None or (day.month, day.day) == (7, 3)
    return (datetime.combine(day, time(9, 30), TRADING_TZ).timestamp(),
            datetime.combine(day, time(13 if early else 16, 15), TRADING_TZ).timestamp())


def wall_window(at, *, equity_close=False):
    """Active ETF data interval. Keep session() anchored to the regular open."""
    hours = session(datetime.fromtimestamp(at, TRADING_TZ).date())
    if not hours:
        return None
    start, end = hours
    if start-PREMARKET_LEAD <= at < start-OPENING_BREAK:
        return start-PREMARKET_LEAD, start-OPENING_BREAK
    if equity_close:
        end -= EQUITY_CLOSE_LEAD
    if start <= at < end:
        return start, end


def trading(at):
    """QQQ options collection, including the separate morning session."""
    return wall_window(at) is not None


def opening_delay(at, maximum, *, directory=False):
    """Bound an idle poll by the next ETF start. Only listings may run two minutes early."""
    hours = session(datetime.fromtimestamp(at, TRADING_TZ).date())
    if not hours:
        return maximum
    start = hours[0]
    if at < start-OPENING_BREAK:
        start -= PREMARKET_LEAD
    return min(maximum, max(0., start-(120 if directory else 0)-at))


def expirations(dates, at):
    day = datetime.fromtimestamp(at, TRADING_TZ).date()
    active = sorted({d for d in dates if d >= day and session(d) and session(d)[1] > at})
    return dict(today=[d for d in active if d == day], nearest=active[:1],
                week=[d for d in active if d <= day + timedelta(days=7)], all=active)


def number(value, maximum, *, zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("Invalid number")
    n = float(value)
    if not isfinite(n) or n > maximum or n < 0 or (not zero and n == 0):
        raise ValueError("Out of range")
    return n


@dataclass(frozen=True)
class Quote:
    price: float
    at: float
    received: float | None = field(default=None, compare=False)
    published: float | None = field(default=None, compare=False)


def spot_quote(row, now):
    if row.get("outcome") != "SUCCESS" or row["instrument"] != {"symbol": "QQQ", "type": "EQUITY"}:
        raise ValueError("QQQ quote unavailable")
    bid, ask = number(row["bid"], 1e4), number(row["ask"], 1e4)
    times = [timestamp(row[k+"Timestamp"]) for k in ("bid", "ask")]
    if not 0 <= ask-bid <= .25 or not all(0 <= now-t <= 6 for t in times) or abs(times[0]-times[1]) > 2:
        raise ValueError("Unreliable QQQ midpoint")
    return Quote((bid+ask)/2, min(times), now)


class Basis:
    """Hold the median delivery ratio inside a one-futures-point dead band."""
    def __init__(self):
        self.key = self.ratio = None
        self.pairs = deque(maxlen=11)

    def update(self, contract, spot, future, now):
        window = wall_window(now)
        if not window or not CONTRACT.fullmatch(contract) or not all(
            window[0] <= q.at and 0 <= now-q.at <= 7 for q in (spot, future)
        ) or abs(spot.at-future.at) > 1.5:
            raise ValueError("Unsynchronized pair")
        key = (contract, window[0])
        raw = number(future.price, 1e7) / number(spot.price, 1e4)
        if not 20 < raw < 80:
            raise ValueError("Implausible scale")
        if key != self.key or (self.pairs and now-self.pairs[-1][0] > 35):
            self.key, self.ratio = key, None
            self.pairs.clear()
        while self.pairs and now-self.pairs[0][0] > 115:
            self.pairs.popleft()
        self.pairs.append((now, raw))
        value = median(r for _, r in self.pairs)
        if self.ratio is None or (len(self.pairs) >= 3 and abs(value-self.ratio)*spot.price >= 1):
            self.ratio = value
        if abs(raw-self.ratio)*spot.price > 20:
            raise ValueError("Unstable basis")
        return self.ratio


def mapped(strike, ratio):
    return floor(number(strike, 1e4)*number(ratio, 100)*4 + .5)/4


@dataclass(frozen=True, slots=True)
class Option:
    side: str
    day: date
    strike: float
    oi: int | None
    gamma: float | None
    iv: float | None
    quoted: float | None
    delta: float | None = None
    volume: int | None = None
    last: float | None = None
    traded: float | None = None
    bid: float | None = None
    ask: float | None = None
    bid_at: float | None = None
    ask_at: float | None = None
    source: str = "public"
    bid_size: int | None = None
    ask_size: int | None = None
    theta: float | None = None
    vega: float | None = None
    rho: float | None = None


def size(value):
    n = optional(value, 1e10, zero=True)
    return int(n) if n is not None and n.is_integer() else None


def greek(value):
    try:
        n = float(value)
        if not isinstance(value, bool) and abs(n) <= 1e6:
            return n
    except (TypeError, ValueError, OverflowError):
        pass


def optional(value, maximum, *, zero=False):
    try:
        return number(value, maximum, zero=zero)
    except (ValueError, OverflowError):
        return None


def observed(row, field):
    price = optional(row.get(field), 1e4)
    if price is not None:
        try:
            return price, timestamp(row[field+"Timestamp"])
        except (TypeError, ValueError, KeyError, OverflowError, AttributeError):
            pass
    return None, None


def signed_delta(value, side):
    try:
        if not isinstance(value, bool):
            delta = float(value)
            if 0 <= (delta if side == "C" else -delta) <= 1:
                return delta
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def parse_option(row, day, side, *, pattern=OSI):
    instrument = row["instrument"]
    symbol = pattern.fullmatch(instrument["symbol"])
    detail = row["optionDetails"]
    strike = number(detail["strikePrice"], 1e4)
    if (row.get("outcome") != "SUCCESS" or instrument["type"] != "OPTION" or not symbol
            or symbol[1] != day.strftime("%y%m%d") or symbol[2] != side
            or int(symbol[3])/1000 != strike):
        raise ValueError("Nonstandard series")
    for obj in (row, detail, instrument):
        for key in ("multiplier", "contractMultiplier", "contractSize"):
            if key in obj and number(obj[key], 1e4) != MULTIPLIER:
                raise ValueError("Adjusted contract")
    raw_oi = row.get("openInterest")
    oi = None if raw_oi in (None, "") else number(raw_oi, 1e9, zero=True)
    if oi is not None and not oi.is_integer():
        raise ValueError("Invalid open interest")
    greeks = detail.get("greeks") or {}
    bid, bt = observed(row, "bid")
    ask, at = observed(row, "ask")
    last, traded = observed(row, "last")
    if bid and ask and bid > ask:
        raise ValueError("Crossed option quote")
    volume = optional(row.get("volume"), 1e10, zero=True)
    iv = optional(greeks.get("impliedVolatility"), 6)
    return Option(side, day, strike, int(oi) if oi is not None else None, optional(greeks.get("gamma"), 10, zero=True),
                  iv if iv and iv >= 1e-6 else None, max(bt or 0, at or 0) or None,
                  signed_delta(greeks.get("delta"), side),
                  int(volume) if volume is not None and volume.is_integer() else None,
                  last, traded, bid, ask, bt, at, "public", size(row.get("bidSize")), size(row.get("askSize")),
                  *(greek(greeks.get(k)) for k in ("theta", "vega", "rho")))


def parse_chain(chain, day, *, underlying="QQQ", rejections=None):
    if underlying not in ("QQQ", "SPY") or chain["baseSymbol"] != underlying:
        raise ValueError("Unexpected underlying")
    rows, counts = {}, Counter()
    for side, key in (("C", "calls"), ("P", "puts")):
        if not isinstance(chain[key], list) or not 0 < len(chain[key]) <= 3000:
            raise ValueError("Incomplete chain")
        counts[side] = len(chain[key])
        for raw in chain[key]:
            try:
                row = parse_option(raw, day, side, pattern=OSI if underlying == "QQQ" else SPY_OSI)
            except (TypeError, ValueError, OverflowError, KeyError, AttributeError) as exc:
                counts["invalid"] += 1
                if rejections is not None:
                    reason = {"Nonstandard series": "nonstandard", "Adjusted contract": "adjusted",
                              "Crossed option quote": "crossed", "Invalid open interest": "invalid_oi",
                              "Invalid number": "number", "Out of range": "range"}.get(str(exc), "malformed")
                    rejections[reason] += 1
                continue
            identity = (side, row.strike)
            if identity in rows:
                raise ValueError("Duplicate contract")
            rows[identity] = row
    return list(rows.values()), counts


def flip_level(rows, spot, at, gross, net):
    """Require the fixed-IV approximation to reproduce the current chain before scanning."""
    kernels = [(r.strike, r.iv, session(r.day)[1]-EQUITY_CLOSE_LEAD-at, r.oi if r.side == "C" else -r.oi, r.gamma)
               for r in rows if r.oi and r.iv and r.gamma is not None]
    if not kernels or not gross:
        return None
    strike, iv, seconds, weights, actual = np.asarray(kernels).T
    if seconds.min() < 900:
        return None
    widths = iv*np.sqrt(seconds/YEAR)

    def gamma(price):
        d = np.log(price/strike)/widths + widths/2
        return np.exp(-.5*d*d)/(SQRT_2PI*price*widths)

    scale = MULTIPLIER*spot**2*.01
    modeled = gamma(spot)
    covered = float(np.sum(actual*np.abs(weights)))*scale
    error = float(np.sum(np.abs(modeled-actual)*np.abs(weights)))*scale
    estimate = float(np.sum(modeled*weights))*scale
    if covered < .98*gross or error > .15*gross or estimate*net <= 0 or abs(estimate-net) > .04*gross:
        return None
    roots, _ = _crossings(spot, strike, np.zeros_like(widths), widths, weights)
    for root in sorted(roots, key=lambda k: abs(k-spot)):
        # Reject negligible tail crossings and roots sensitive to current net model error.
        if (abs(root-spot) <= .03*spot
                and np.sum(gamma(root)*np.abs(weights))*scale >= .2*gross
                and np.prod([np.sum(gamma(root+s)*weights)*scale + net-estimate for s in (-.25, .25)]) < 0):
            return root
    return None


def calculate(chains, days, spot, ratio, at, intelligence=None):
    """Aggregate once per distinct expiration set. OI ranks don't depend on Greeks."""
    number(spot, 1e4)
    groups = defaultdict(lambda: {"exposure": 0., "oi": 0, "all_oi": 0, "days": set(), "quoted": at})
    coverage, valid = Counter(), []
    incomplete_near_spot = False
    opened = wall_window(at)
    if not opened:
        raise ValueError("Outside options trading")
    for day in days:
        if not session(day) or session(day)[1] <= at:
            raise ValueError("Expired chain")
        rows, counts = chains[day]
        coverage.update(counts)
        fresh_sides = set()
        for row in rows:
            if row.oi is None:
                coverage["missing_oi"] += 1
                if abs(row.strike-spot) <= .02*spot:
                    incomplete_near_spot = True
                continue
            group = groups[row.side, row.strike]
            group["all_oi"] += row.oi
            fresh = row.quoted is not None and opened[0] <= row.quoted and 0 <= at-row.quoted <= 15
            if row.gamma is None or not fresh:
                coverage["missing_gamma" if row.gamma is None else "stale"] += 1
                if row.oi and abs(row.strike-spot) <= .02*spot:
                    incomplete_near_spot = True
                continue
            fresh_sides.add(row.side)
            coverage["used_"+row.side] += 1
            coverage[row.source] += 1
            valid.append(row)
            if not row.iv:
                coverage["missing_iv"] += 1
            if not row.oi or not row.gamma:
                continue
            group["exposure"] += row.gamma * row.oi * MULTIPLIER * spot**2 * .01
            group["oi"] += row.oi
            group["days"].add(day.isoformat())
            group["quoted"] = min(group["quoted"], row.quoted)
        if fresh_sides != {"C", "P"}:
            raise ValueError("Incomplete expiration")

    walls, oi_peaks, totals = [], {}, {}
    for side in ("C", "P"):
        items = [(k, g) for (s, k), g in groups.items() if s == side]
        ranked = sorted(((k, g) for k, g in items if g["exposure"] > 0),
                        key=lambda x: (-x[1]["exposure"], abs(x[0]-spot), x[0]))
        if not ranked:
            raise ValueError("No usable two-sided gamma")
        totals[side] = sum(g["exposure"] for _, g in ranked)
        k, g = min(items, key=lambda x: (-x[1]["all_oi"], abs(x[0]-spot), x[0]))
        oi_peaks[side] = dict(strike=k, oi=g["all_oi"], price=mapped(k, ratio))
        for rank, (k, g) in enumerate(ranked[:MAX_WALLS], 1):
            walls.append(dict(side=side, rank=rank, strike=k, price=mapped(k, ratio),
                              exposure=g["exposure"], oi=g["oi"], expirations=sorted(g["days"]),
                              quoted=g["quoted"]))
    net = totals["C"]-totals["P"]
    flip = None if incomplete_near_spot or coverage["invalid"] else flip_level(valid, spot, at, sum(totals.values()), net)
    result = dict(walls=walls, oi_peaks=oi_peaks, totals=totals, net=net, coverage=dict(coverage),
                  expirations=[d.isoformat() for d in days], oldest=min(r.quoted for r in valid),
                  flip=dict(strike=flip, price=mapped(flip, ratio)) if flip else None)
    if intelligence is not None:
        # An unavailable optional diagnostic must not discard a usable base view.
        try:
            intelligence.analyze(result, valid, days, spot, ratio, at, groups, incomplete_near_spot)
        except (ArithmeticError, ValueError, TypeError, KeyError, IndexError):
            result["analysis_unavailable"] = True
    return result
