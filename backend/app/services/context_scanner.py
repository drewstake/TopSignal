"""Read-only Webull study. Reserve endpoint capacity independently of QQQ."""
from collections import Counter
from datetime import date, timedelta
import os
from statistics import median
import time

import requests

from . import context_feed, qqq_health
from .context_options import option_window, parse_code
from .context_participation import STOCKS, equity_session
from .qqq_levels import number, optional, session
from .webull_chain import LIST, PATH, get
from .webull_options import TICKS
from .webull_tape import FeedFailure, SUBSCRIBE, load_config, owner_hash, request

STOCKS_PATH = "/market-data/stocks/snapshots/list"
ORDER = ("NDX", "SPX", "NDX", "SPY", "VIX", "NDX", "SPX", "NDX", "SPY", "NDX", "SPX", "VIX")
SYMBOLS = tuple(dict.fromkeys(ORDER))
ROOTS = dict(NDX=("NDXP", "NDX"), SPX=("SPXW", "SPX"), VIX=("VIXW", "VIX"), SPY=("SPY",))


def reserve(primary, variable):
    # Enable extra starts only with explicit host confirmation for this exact route.
    # A plan name, subscription acknowledgment or aggregate RPM is insufficient.
    limit = os.getenv(variable, "")
    confirmed = int(limit) if limit.isascii() and limit.isdigit() and len(limit) <= 4 else 0
    if not primary.limit <= confirmed <= 1500:
        confirmed = primary.limit
    return primary.reserve(min(120, 24+(confirmed-primary.limit)//2), confirmed=confirmed)


def listed(item, symbol, start, end):
    code = item["symbol"]
    root, expiry, side, strike = parse_code(code)
    if (root in ROOTS[symbol] and root == item["root_symbol"] and item["underlying_symbol"] == symbol
            and start <= expiry <= end and expiry == date.fromisoformat(item["expiration_date"])
            and item["option_type"] == ("CALL" if side == "C" else "PUT")
            and number(item["multiplier"], 1e4) == 100 and number(item["strike_price"], 1e5) == strike):
        return code


def pairs(codes, day):
    result = {}
    for code in sorted(codes):
        root, expiry, side, strike = parse_code(code)
        put = code[:-9]+"P"+code[-8:]
        if side != "C" or put not in codes or not session(expiry):
            continue
        if expiry == day and root in ("NDX", "SPX", "VIX", "VIXW"):
            continue
        result.setdefault(expiry, []).append((strike, code, put))
    return result


def center(rows):
    """Use option prices only to center a search. Never sent to the basis model."""
    by_code = {r["symbol"]: r for r in rows}
    candidates = []
    for code, row in by_code.items():
        _, _, side, strike = parse_code(code)
        put = by_code.get(code[:-9]+"P"+code[-8:])
        if side == "C" and put:
            def mid(r):
                b, a = [optional(r.get(key), 1e5, zero=True) for key in ("bid", "ask")]
                return (a+b)/2 if b is not None and a and a >= b else None
            c, p = mid(row), mid(put)
            if c and p:
                candidates.append((abs(c-p), strike+c-p))
    if candidates:
        return median(x[1] for x in sorted(candidates)[:3])
    delta = [(abs(abs(float(r["delta"]))-.5), parse_code(r["symbol"])[3]) for r in rows
             if optional(str(r.get("delta", "")).lstrip("-"), 1)]
    if delta:
        return min(delta)[1]


class Rotation:
    """Hold paired central strikes, rotate wings, secondary expiry and monthly series."""
    def __init__(self):
        self.inventory = {}
        self.anchors = {}
        self.turns = Counter()
        self.wings = Counter()
        self.activity = {}
        self.last = {}
        self.ticks = Counter()
        self.cuts = self.missing = 0

    def batch(self, symbol, day, now):
        dates = sorted((k, v) for k, v in self.inventory.items() if k[:2] == (symbol, day)
                       and (k[2] != day or now < session(day)[1]-900))
        if not dates:
            return []
        key = symbol, day
        n = self.turns[key]
        self.turns[key] += 1
        index = 0
        if len(dates) > 1 and n % 4 == 3:
            index = 1+(n//4) % (len(dates)-1)
        bucket, rows = dates[index]
        anchor = self.anchors.get(bucket, self.anchors.get(key))
        if not anchor:
            chosen = [rows[(n+int((i+.5)*len(rows)/10)) % len(rows)] for i in range(10)]
        else:
            ranked = sorted(rows, key=lambda x: abs(x[0]-anchor))
            wings = ranked[7:]
            chosen = ranked[:7]+[wings[(self.wings[bucket]+i) % len(wings)] for i in range(min(3, len(wings)))]
            self.wings[bucket] += 3
        return list(dict.fromkeys(code for _, c, p in chosen for code in (c, p)))

    def observe(self, symbol, day, codes, raw, at):
        if not isinstance(raw, list) or len(raw) > len(codes):
            raise ValueError("Oversize batch")
        rows = [r for r in raw if r["symbol"] in codes and str(r.get("delay_minutes")) == "0"]
        if len({r["symbol"] for r in rows}) != len(rows):
            raise ValueError("Duplicate contracts")
        self.missing += len(codes)-len(rows)
        expiry = parse_code(codes[0])[1]
        anchor = center(rows)
        if anchor and anchor > 0:
            self.anchors[symbol, day, expiry] = anchor
            if expiry == day:
                self.anchors[symbol, day] = anchor
        for r in rows:
            code = r["symbol"]
            prior = self.activity.get(code)
            volume = optional(r.get("volume"), 1e10, zero=True) or 0
            traded = (optional(r.get("last_trade_time"), 1e14) or 0)/1000
            change = max(0, volume-prior[1]) if prior else 0
            self.activity[code] = (at, volume, traded, change)
        return rows

    def trade(self, symbol, day, now):
        self.activity = {k: v for k, v in self.activity.items() if now-v[0] <= 90}
        self.last = {k: v for k, v in self.last.items() if now-v < 300}
        self.ticks[symbol] += 1
        def priority(code):
            seen, volume, traded, delta = self.activity[code]
            last = self.last.get(code, 0)
            if self.ticks[symbol] % 4 == 0:
                return -last, volume
            return (last < traded, delta if last < seen else 0, traded, -last)
        first = day+timedelta(days=int(now >= session(day)[1]-900))
        return max((code for code in self.activity if code[:3] == symbol
                    and parse_code(code)[1] >= first and now-self.last.get(code, 0) >= 3),
                   key=priority, default=None)


def dates(symbol, day):
    if symbol == "VIX":
        yield day+timedelta(days=1), day+timedelta(days=16)
        return
    yield day, day
    later = [day+timedelta(days=i) for i in range(1, 36) if session(day+timedelta(days=i))]
    yield later[0], later[0]
    if symbol in ("NDX", "SPX"):
        monthly = next((d for d in later if d.weekday() == 4 and 15 <= d.day <= 21), None)
        if monthly and monthly != later[0]:
            yield monthly, monthly


class Scanner:
    def __init__(self, stop, root, path, inbox):
        self.stop, self.root, self.path, self.inbox = stop, root, path, inbox
        self.directory = qqq_health.directory.reserve(8)
        self.snapshots = reserve(qqq_health.snapshots, "TOPSIGNAL_WEBULL_CONFIRMED_OPTION_SNAPSHOT_RPM")
        self.trades = reserve(qqq_health.ticks, "TOPSIGNAL_WEBULL_CONFIRMED_OPTION_TICK_RPM")
        self.rotation = Rotation()
        self.errors = Counter()
        self.states = {}
        self.connected = None
        self.last_equity = 0.
        self.due = {}
        self.cursors = Counter()
        self._attempt = None

    def endpoints(self):
        gates = dict(qqq_health.webull, context_directory=self.directory,
                     context_snapshots=self.snapshots, context_trades=self.trades,
                     stock_depth=qqq_health.stock_depth, stocks=qqq_health.stock_snapshots)
        return {k: gate.snapshot(gate.clock()) for k, gate in gates.items()}

    def guard(self):
        if self.stop.is_set() or owner_hash(self.root) != self.inbox.owner:
            raise FeedFailure("stopped")

    def run(self, role):
        """Each role owns a session. Retry a failed route without blocking the observer."""
        streak = 0
        with requests.Session() as http:
            http.trust_env = False
            while not self.stop.is_set():
                try:
                    self.guard()
                    cfg = load_config(self.path, self.inbox.owner)
                    revision = self.path.stat().st_mtime_ns
                    for delay in getattr(self, role)(http, cfg):
                        if self.stop.wait(delay):
                            return
                        self.guard()
                        if self.path.stat().st_mtime_ns != revision:
                            break
                        streak = 0
                        self.states[role] = "ok"
                except Exception as exc:
                    self.errors[role] += 1
                    self.states[role] = str(exc) if isinstance(exc, FeedFailure) else "unavailable"
                    streak = min(streak+1, 6)
                    # Market GET has already fenced a throttled endpoint. Give
                    # the other options route a chance on the next iteration.
                    retry = 0 if role == "options" else getattr(exc, "retry", 0)
                    self.stop.wait(max(2**streak, retry))

    def listings(self, http, cfg):
        due = self.due
        while True:
            now = time.time()
            pending = []
            for symbol in SYMBOLS:
                window = option_window(symbol, now)
                if not window:
                    continue
                day = window[0]
                for slot, (start, end) in enumerate(dates(symbol, day)):
                    key = symbol, day, start
                    if due.get(key, 0) <= now:
                        pending.append((slot, SYMBOLS.index(symbol), key, end))
            if not pending:
                yield 5
                continue
            _, _, key, end = min(pending)
            symbol, day, start = key
            for old in [k for k, t in due.items() if t <= now]:
                del due[old]
            due[key] = now+180
            codes = set()
            query = dict(category="US_OPTION", underlying_symbols=symbol,
                         start_date=start.isoformat(), end_date=end.isoformat())
            for _ in range(24):
                self.guard()
                data, _, _ = get(http, self.stop, self.directory, cfg, LIST, query)
                for item in data["data"]:
                    try:
                        code = listed(item, symbol, start, end)
                    except (ValueError, KeyError, TypeError):
                        continue
                    if code:
                        codes.add(code)
                page = data.get("pagination_key")
                if not page:
                    break
                if not isinstance(page, str) or len(page) > 2048 or page == query.get("pagination_key"):
                    raise FeedFailure("pagination")
                query["pagination_key"] = page
            else:
                raise FeedFailure("incomplete_directory")
            inventory = {k: v for k, v in self.rotation.inventory.items() if k[1] >= day-timedelta(days=1)}
            for bucket in list(inventory):
                if bucket[:2] == (symbol, day) and start <= bucket[2] <= end:
                    del inventory[bucket]
            for expiry, strikes in pairs(codes, day).items():
                inventory[symbol, day, expiry] = strikes
            self.rotation.inventory = inventory
            due[key] = time.time()+(1800 if codes else 300)
            yield .05

    def options(self, http, cfg):
        cursors = self.cursors
        cleanup = 0
        while True:
            if time.time() >= cleanup:
                for cache in (self.rotation.turns, self.rotation.anchors, self.rotation.wings):
                    for key in list(cache):
                        if session(key[1])[1] < time.time()-86400:
                            del cache[key]
                cleanup = time.time()+3600
            work = False
            for route, gate in (("snapshots", self.snapshots), ("prints", self.trades)):
                if max(gate.next, gate.paused_until) > gate.clock():
                    continue
                for _ in ORDER:
                    symbol = ORDER[cursors[route] % len(ORDER)]
                    cursors[route] += 1
                    now = time.time()
                    window = option_window(symbol, now)
                    if not window:
                        continue
                    day = window[0]
                    if route == "snapshots":
                        codes = self.rotation.batch(symbol, day, now)
                        if not codes:
                            continue
                        raw, ns, _ = get(http, self.stop, gate, cfg, PATH,
                                         dict(category="US_OPTION", symbols=",".join(codes)))
                        rows = self.rotation.observe(symbol, day, codes, raw, ns/1e9)
                        name = symbol
                    else:
                        name = self.rotation.trade(symbol, day, now)
                        if not name:
                            continue
                        data, ns, _ = get(http, self.stop, gate, cfg, TICKS,
                                          dict(category="US_OPTION", symbol=name, count="200"))
                        rows = data["result"]
                        if (data.get("symbol") != name or str(data.get("delay_minutes")) != "0"
                                or not isinstance(rows, list) or len(rows) > 200):
                            raise FeedFailure("unverified_ticks")
                        if len(rows) == 200 and int(rows[-1]["time"])/1000 >= self.rotation.last.get(name, now-60):
                            self.rotation.cuts += 1
                        self.rotation.last[name] = ns/1e9
                    self.inbox.push((route, name, ns/1e9, rows))
                    work = True
                    break
            yield .05 if work else .25

    def equities(self, http, cfg):
        # Subscribe after the core acknowledgment on its existing socket. The
        # MQTT loop never waits here. No reconnect initiated by ancillary data.
        retry = attempts = 0
        while True:
            now = time.time()
            conn = context_feed.connection
            if not conn or conn[0] != self.inbox.owner:
                self.connected = None
            elif conn != self.connected or (now-self.last_equity > 45 and equity_session(now) == "regular"):
                if now >= retry or conn != self._attempt:
                    self._attempt = conn
                    try:
                        for symbols, category in ((STOCKS, "US_STOCK"), (("SPY",), "US_ETF")):
                            gate = qqq_health.subscribe
                            if not gate.admit(self.stop):
                                return
                            started = gate.clock()
                            try:
                                if context_feed.connection != conn:
                                    raise FeedFailure("connection_changed")
                                request(cfg, SUBSCRIBE, dict(session_id=conn[1], category=category,
                                                            symbols=list(symbols), sub_types=["QUOTE", "TICK"]))
                            except Exception as exc:
                                gate.finish(started, str(exc) if isinstance(exc, FeedFailure) else "unavailable",
                                            getattr(exc, "retry", 0))
                                raise
                            gate.finish(started)
                        self.connected = conn
                        attempts = 0
                        retry = now+180
                    except Exception:
                        self.connected = None
                        attempts = min(attempts+1, 6)
                        self.errors["subscribe"] += 1
                        retry = now+min(300, 5*2**attempts)
            if equity_session(now) != "closed" and now-self.last_equity > 2:
                rows, ns, _ = get(http, self.stop, qqq_health.stock_snapshots, cfg, STOCKS_PATH,
                                  dict(category="US_STOCK", symbols=",".join(context_feed.EQUITIES),
                                       extend_hour_required="true", overnight_required="false"))
                if not isinstance(rows, list) or len(rows) > len(context_feed.EQUITIES):
                    raise FeedFailure("invalid_stocks")
                self.inbox.push(("stocks", None, ns/1e9, rows))
                yield 2
            else:
                yield 1
