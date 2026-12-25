"""Read-only participation and sampled range breaks, on the recorder's receipt clock."""
from collections import deque
from datetime import datetime
from math import isfinite
from statistics import fmean

from .qqq_levels import CONTRACT, EQUITY_CLOSE_LEAD, TRADING_TZ, session
from .trading_day import futures_session_is_open

STOCKS = ("NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "AVGO", "TSLA")
SYMBOLS = (*STOCKS, "QQQ")
LOOKBACK = 300
MAX_AGE = 7
MAX_GAP = 10
EQUITY_AGE = 3
ALIGNMENT = "mnq-provider-v2"


def equity_session(now):
    local = datetime.fromtimestamp(now, TRADING_TZ)
    hours = session(local.date())
    if hours and 4 <= local.hour < 20:
        start, close = hours[0], hours[1] - EQUITY_CLOSE_LEAD
        if now < start:
            return "premarket"
        if now < close:
            return "regular"
        if now < close + 4 * 3600:
            return "evening"
    return "closed"


def _number(value, *, zero=False):
    return type(value) in (int, float) and isfinite(value) and (value >= 0 if zero else value > 0)


def _valid(mark, now, age):
    return (isinstance(mark, dict) and _number(mark.get("at")) and 0 <= now-mark["at"] <= age
            and _number(mark.get("price")) and mark["price"] < 1e7)


def _ago(rows, now, seconds):
    return next((row for row in reversed(rows) if row[0] <= now-seconds), None)


class _History:
    """Distinct provider marks. Never fill a missing interval with the last price or volume."""
    def __init__(self):
        self.rows = deque(maxlen=640)
        self.trades = deque(maxlen=160)
        self.missing_at = 0

    def sample(self, now, mark):
        rows = self.rows
        if rows and mark["at"] < rows[-1][1]["at"]:
            return None
        new = not rows or mark["at"] > rows[-1][1]["at"]
        if rows and (now-rows[-1][0] > MAX_GAP or mark["at"]-rows[-1][1]["at"] > MAX_GAP):
            rows.clear()
            self.trades.clear()
        while rows and now-rows[0][0] > LOOKBACK + MAX_GAP:
            rows.popleft()
        price = mark["price"]
        minute = _ago(rows, now, 60)
        momentum = round(1e4*(price/minute[1]["price"]-1), 4) if minute else None
        high = low = ceiling = floor = None
        start = mark["at"]-LOOKBACK
        if rows and rows[0][1]["at"] <= start:
            prices = [row["price"] for _, row in rows if row["at"] >= start]
            ceiling, floor = max(prices), min(prices)
            if new:
                high, low = price > ceiling, price < floor
        if new:
            rows.append((now, mark.copy()))
        elif price != rows[-1][1]["price"]:
            return None
        return dict(at=mark["at"], price=price, momentum=momentum, high=high, low=low,
                    ceiling=ceiling, floor=floor)

    def boundary(self, start, cutoff, sign):
        """End the equity range at the previous distinct MNQ provider mark."""
        if not self.rows or self.rows[0][1]["at"] > start or self.missing_at >= cutoff:
            return None
        prior = [m for _, m in self.rows if start <= m["at"] <= cutoff]
        if not prior or cutoff-prior[-1]["at"] > EQUITY_AGE:
            return None
        return max(m["price"]*sign for m in prior)*sign

    def crossed(self, cutoff, end, level, sign):
        # Include excursions that ended before the delayed MNQ update arrived.
        # A hold requires a fresh observation bracketing the endpoint. Never use
        # the rest of the receipt-time path to decide a provider-time event.
        observed = False
        for _, mark in self.rows:
            if mark["at"] <= cutoff:
                continue
            if mark["at"] > end+EQUITY_AGE:
                break
            observed |= (mark["price"]-level)*sign > 0
            if mark["at"] >= end:
                return observed, mark["at"]
        return None, None

    def equity(self, now, symbol, mark, benchmark):
        sample = self.sample(now, mark)
        if sample is None:
            return None
        momentum = sample["momentum"]
        relative = divergent = None
        if momentum is not None and benchmark is not None:
            relative = round(momentum-benchmark, 4)
            divergent = momentum*benchmark < 0
        # A snapshot can show the latest execution before its trade batch arrives.
        # Count each newly received batch once, starting on this observation only.
        window = self.trades
        while window and window[0][0] <= now-75:
            window.popleft()
        receipt = mark.get("trade_received", mark["at"])
        if (_number(mark.get("volume"), zero=True) and _number(receipt) and 0 <= now-receipt <= 3
                and (not window or receipt > window[-1][1]["receipt"])
                and equity_session(receipt) == equity_session(now)):
            window.append((now, dict(receipt=receipt, volume=mark["volume"], turnover=mark.get("turnover"),
                                     buy=mark.get("buy"), sell=mark.get("sell"))))
        recent = [row for t, row in window if t > now-15]
        volume, buy, sell = (_total(recent, k) for k in ("volume", "buy", "sell"))
        ratio = None
        if volume is not None and _ago(self.rows, now, 75):
            baseline = _total([row for t, row in window if t <= now-15], "volume")
            if baseline:
                ratio = round(4*volume/baseline, 3)
        vwap = mark.get("vwap")
        source = "provider" if _number(vwap) else None
        if not source and momentum is not None:
            trades = [row for t, row in window if t > now-60 and _number(row.get("volume"))]
            total = _total(trades, "volume")
            if total and all(_number(row.get("turnover")) for row in trades):
                vwap = sum(row["turnover"] for row in trades)/total
                source = "sampled_60s"
        return dict(sample, symbol=symbol, relative=relative, divergent=divergent,
                    vwap_move=round(1e4*(mark["price"]/vwap-1), 4) if source else None,
                    vwap_source=source, above_vwap=mark["price"] > vwap if source else None,
                    volume=volume, buy=buy, sell=sell, volume_ratio=ratio)


def _total(rows, key):
    values = [r[key] for r in rows if _number(r.get(key), zero=True)]
    return sum(values) if values else None


def _summary(now, participation, options):
    comparison = options.get("comparison") or {}
    premiums = []
    for symbol in ("QQQ", "NDX", "SPY", "SPX", "VIX"):
        flow = (options.get(symbol) or {}).get("flow")
        if flow and _number(flow.get("at")) and 0 <= now-flow["at"] <= 60:
            premiums.extend(flow[k] for k in ("calls", "puts") if _number(flow.get(k), zero=True))
    return dict(at=now, up=participation["up"], down=participation["down"], covered=participation["covered"],
                qqq=(participation["qqq"] or {}).get("momentum"), spx=comparison.get("spx"),
                vix=comparison.get("vix"), flow=sum(premiums) if premiums else None)


class _Break:
    """Freeze all prior ranges at the break. Do not backfill missing stocks on a reclaim."""
    def __init__(self, now, side, future, cutoff, equities, history):
        self.at = now
        self.side = side
        self.sign = 1 if side == "high" else -1
        key = "ceiling" if side == "high" else "floor"
        self.level = future[key]
        self.extreme = future["price"]
        self.cutoff = self.through = cutoff
        self.levels = {s: level for s, h in equities.items()
                       if (level := h.boundary(future["at"]-LOOKBACK, cutoff, self.sign)) is not None}
        self.held = {}
        self.samples = {}
        prior = _ago(history, now, 15)
        self.before = prior[1] if prior and now-prior[0] <= 18 else None

    def observe(self, future, marks, equities):
        price = future["price"]
        if (price-self.extreme)*self.sign > 0:
            self.extreme = price
        for symbol, level in self.levels.items():
            if symbol not in marks:
                self.held[symbol] = None
            elif future["at"] > self.through and self.held.get(symbol, True) is not None:
                crossed, stamp = equities[symbol].crossed(self.through, future["at"], level, self.sign)
                self.held[symbol] = None if crossed is None else self.held.get(symbol, True) and not crossed
                self.samples[symbol] = stamp
        self.through = future["at"]

    def event(self, now, kind, qqq, summary):
        tested = [self.held[s] for s in STOCKS if self.held.get(s) is not None]
        held = sum(tested)
        absorption = None
        if kind == "reclaim" and qqq and qqq["volume_ratio"] is not None:
            buy, sell = qqq["buy"], qqq["sell"]
            if buy is not None and sell is not None and 0 < buy+sell <= qqq["volume"]:
                absorption = qqq["volume_ratio"] > 2 and (buy-sell)*self.sign > 0
        return dict(kind=kind, at=now, side=self.side, break_at=self.at, level=self.level,
                    alignment=ALIGNMENT, range_end=self.cutoff, mnq_at=self.through, mnq_age=now-self.through,
                    samples={s: self.samples[s] for s in SYMBOLS if self.held.get(s) is not None},
                    extreme=self.extreme, held=held, observed=len(tested), qqq_held=self.held.get("QQQ"),
                    held_by_symbol={s: self.held.get(s) for s in STOCKS},
                    divergent=held > len(STOCKS)/2 if len(tested) == len(STOCKS) else None,
                    absorption=absorption, before=self.before, during=summary, after=None)


class Participation:
    def __init__(self):
        self.key = self.last = self.contract = None
        self.equities = {s: _History() for s in SYMBOLS}
        self.future = _History()
        self.summaries = deque(maxlen=64)
        self.pending = self.event = None

    def update(self, now, future, equities, options=None):
        period = equity_session(now)
        key = datetime.fromtimestamp(now, TRADING_TZ).date(), period
        if self.key != key or (self.last is not None and not 0 < now-self.last <= MAX_GAP):
            self.__init__()
        self.key, self.last = key, now
        mnq = None
        if (_valid(future, now, MAX_AGE) and isinstance(future.get("contract"), str)
                and CONTRACT.fullmatch(future["contract"]) and ".MNQ." in future["contract"]
                and futures_session_is_open(datetime.fromtimestamp(now, TRADING_TZ), symbol="MNQ")):
            if future["contract"] != self.contract:
                self.contract = future["contract"]
                self.pending = self.event = None
                self.future = _History()
                self.summaries.clear()
            mnq = self.future.sample(now, future)
        if not mnq:
            self.pending = self.event = None
        benchmark = mnq and mnq["momentum"]
        marks = {}
        for symbol in SYMBOLS:
            mark = equities.get(symbol)
            if period != "closed" and _valid(mark, now, EQUITY_AGE) and equity_session(mark["at"]) == period:
                sample = self.equities[symbol].equity(now, symbol, mark, benchmark)
                if sample:
                    marks[symbol] = sample
            if symbol not in marks:
                self.equities[symbol].missing_at = now
        stocks = [marks[s] for s in STOCKS if s in marks]
        movement = [s["momentum"] for s in stocks if s["momentum"] is not None]
        result = dict(at=now, session=period, up=sum(m > 0 for m in movement), down=sum(m < 0 for m in movement),
                      alignment=ALIGNMENT, market=self.contract if mnq else None,
                      mnq_age=now-mnq["at"] if mnq else None,
                      flat=movement.count(0), covered=len(movement), total=len(STOCKS),
                      momentum=round(fmean(movement), 4) if movement else None,
                      above_vwap=sum(s["above_vwap"] is True for s in stocks),
                      vwap_count=sum(s["above_vwap"] is not None for s in stocks),
                      divergent=sum(s["divergent"] is True for s in stocks), mnq_momentum=benchmark,
                      stocks=stocks, qqq=marks.get("QQQ"))
        summary = _summary(now, result, options or {})
        if mnq:
            self._detect(now, mnq, marks, summary)
        self.summaries.append((now, summary))
        return dict(result, event=self.event)

    def _detect(self, now, mnq, marks, summary):
        if self.event:
            age = now-self.event["at"]
            if age > 60:
                self.event = None
            elif 15 <= age <= 18 and self.event["after"] is None:
                self.event = dict(self.event, after=summary)
        if self.pending and now-self.pending.at > 30:
            self.pending = None
        if self.pending:
            pending = self.pending
            pending.observe(mnq, marks, self.equities)
            if (mnq["price"]-pending.level)*pending.sign <= -.25:
                self.event = pending.event(now, "reclaim", marks.get("QQQ"), summary)
                self.pending = None
            return
        if mnq["high"] and mnq["price"]-mnq["ceiling"] >= .25:
            side = "high"
        elif mnq["low"] and mnq["floor"]-mnq["price"] >= .25:
            side = "low"
        else:
            return
        cutoff = self.future.rows[-2][1]["at"]
        self.pending = _Break(now, side, mnq, cutoff, self.equities, self.summaries)
        self.pending.observe(mnq, marks, self.equities)
        self.event = self.pending.event(now, "break", marks.get("QQQ"), summary)
