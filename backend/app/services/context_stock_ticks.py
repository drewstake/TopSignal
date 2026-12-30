"""Sample basket trades without opening a competing Webull streaming session."""
from datetime import datetime
import time

from . import context_feed
from .context_participation import equity_session
from .collection_diagnostics import diagnostics
from .qqq_levels import EQUITY_CLOSE_LEAD, TRADING_TZ, number, session
from .webull_chain import get
from .webull_tape import FeedFailure

TICKS = "/market-data/stocks/ticks/list"
COUNT = 200
DEEP = 1000
SESSIONS = {"premarket": "PRE", "regular": "RTH", "evening": "ATH"}
# Full responses observed even outside the auction windows.
DEEP_STOCKS = {"NVDA", "AAPL", "MSFT", "AVGO", "GOOGL", "META", "SPY"}
OPENING_PRIORITY = 5*60


def _trades(data, symbol, received, previous, limit=COUNT):
    if (not isinstance(data, dict) or data.get("symbol") != symbol
            or str(data.get("delay_minutes", 0)) != "0"
            or not isinstance(data.get("result"), list) or len(data["result"]) > limit):
        raise FeedFailure("unverified_stock_ticks")
    session = equity_session(received)
    accepted = []
    newest = previous
    for row in data["result"]:
        if not isinstance(row, dict) or row.get("symbol", symbol) != symbol:
            raise FeedFailure("unverified_stock_ticks")
        clock = str(row.get("time", ""))
        if len(clock) != 13 or not clock.isascii() or not clock.isdigit():
            continue
        stamp = int(clock)
        executed = stamp/1000
        # The stock endpoint may omit delay_minutes. Require a real execution
        # clock and compare with the prior poll, never with a row in this one.
        if (stamp <= previous or not 0 <= received-executed <= 3
                or equity_session(executed) != session or session not in SESSIONS
                or row.get("trading_session", SESSIONS[session]) != SESSIONS[session]
                or str(row.get("delay_minutes", 0)) != "0"):
            continue
        try:
            price = number(row.get("price"), 1e5)
            volume = number(row.get("volume"), 1e9)
        except (ValueError, OverflowError):
            continue
        if not volume.is_integer():
            continue
        side = row.get("side")
        accepted.append((executed, price, int(volume), side if side in ("B", "S") else ""))
        newest = max(newest, stamp)
    accepted.sort(key=lambda tick: tick[0])
    return accepted, newest


def depth(now, busy_until):
    # Use the largest tested window around the auctions and on busy names.
    # A quiet print stream need not transfer yesterday's history on each poll.
    hours = session(datetime.fromtimestamp(now, TRADING_TZ).date())
    if hours and hours[0] <= now < hours[1]:
        if now-hours[0] < 900 or hours[1]-EQUITY_CLOSE_LEAD-now <= 600 or now < busy_until:
            return DEEP
        return 500
    return COUNT


def next_stock(scanner, now):
    """Interleave the busiest name without skipping any ordinary turn."""
    basket = context_feed.BASKET
    cursors = scanner.cursors
    hours = session(datetime.fromtimestamp(now, TRADING_TZ).date())
    hot = None
    if hours and hours[0] <= now < hours[1]-EQUITY_CLOSE_LEAD:
        if now < hours[0]+OPENING_PRIORITY or now < getattr(scanner, "nvda_burst_until", 0):
            hot = "NVDA"
        elif now < getattr(scanner, "stock_hot_until", 0):
            hot = scanner.stock_hot
    cursor = cursors["stock_ticks"]
    symbol = basket[cursor % len(basket)]
    until_hot = (basket.index(hot)-cursor) % len(basket) if hot else 0
    spacing = 4
    if hot == "NVDA":
        spacing = 2 if now < getattr(scanner, "nvda_burst_until", 0) else 3
    if until_hot >= 2 and cursors["since_hot"] >= spacing:
        cursors["since_hot"] = 0
        return hot
    cursors["stock_ticks"] += 1
    cursors["since_hot"] = 0 if not hot or symbol == hot else cursors["since_hot"]+1
    return symbol


def collect(scanner, http, cfg):
    """Keep the millisecond watermark across retries. Never expand by making extra calls."""
    gate = scanner.stock_ticks
    marks = scanner.stock_tick_watermarks
    busy = getattr(scanner, "stock_busy", {})
    while True:
        now = time.time()
        if equity_session(now) == "closed":
            yield 1
            continue
        symbol = next_stock(scanner, now)
        category = "US_ETF" if symbol == "SPY" else "US_STOCK"
        limit = depth(now, busy.get(symbol, 0))
        if limit == 500 and symbol in DEEP_STOCKS:
            limit = DEEP
        data, ns, _ = get(http, scanner.stop, gate, cfg, TICKS,
                          dict(symbol=symbol, category=category, count=str(limit)))
        received = ns/1e9
        trades, newest = _trades(data, symbol, received, marks.get(symbol, 0), limit)
        if limit > COUNT:
            scanner.stock_expanded += 1
            scanner.stock_beyond_200 += max(0, len(trades)-COUNT)
        if trades:
            if len(trades) >= COUNT//2:
                busy[symbol] = received+90
            # A normal rotation can take two seconds. React before the window
            # fills, including midday bursts. Never skip a regular basket turn.
            fast_nvda = symbol == "NVDA" and len(trades) >= DEEP//4
            if fast_nvda or len(trades) >= .6*DEEP or len(trades) == limit:
                scanner.stock_hot, scanner.stock_hot_until = symbol, received+30
            if fast_nvda and newest-round(trades[0][0]*1000) <= 2*len(trades):
                scanner.nvda_burst_until = received+5
            if len(trades) == limit:
                scanner.stock_tick_cuts += 1
                diagnostics.event("stock_ticks", "window_cut", symbol_index=context_feed.BASKET.index(symbol),
                                  limit=limit, span_ms=newest-round(trades[0][0]*1000))
            marks[symbol] = newest
            scanner.inbox.push(("stock_ticks", symbol, received, trades), auxiliary=True)
        yield max(0., gate.next-gate.clock())
