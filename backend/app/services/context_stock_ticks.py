"""Sample basket trades without opening a competing Webull streaming session."""
import time

from . import context_feed
from .context_participation import equity_session
from .qqq_levels import number
from .webull_chain import get
from .webull_tape import FeedFailure

TICKS = "/market-data/stocks/ticks/list"
COUNT = 200
SESSIONS = {"premarket": "PRE", "regular": "RTH", "evening": "ATH"}


def _trades(data, symbol, received, previous):
    if (not isinstance(data, dict) or data.get("symbol") != symbol
            or str(data.get("delay_minutes", 0)) != "0"
            or not isinstance(data.get("result"), list) or len(data["result"]) > COUNT):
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


def collect(scanner, http, cfg):
    """Persist only one millisecond watermark per symbol across worker retries."""
    gate = scanner.stock_ticks
    marks = scanner.stock_tick_watermarks
    while True:
        if equity_session(time.time()) == "closed":
            yield 1
            continue
        symbol = context_feed.BASKET[scanner.cursors["stock_ticks"] % len(context_feed.BASKET)]
        scanner.cursors["stock_ticks"] += 1
        category = "US_ETF" if symbol == "SPY" else "US_STOCK"
        data, ns, _ = get(http, scanner.stop, gate, cfg, TICKS,
                          dict(symbol=symbol, category=category, count=str(COUNT)))
        received = ns/1e9
        trades, newest = _trades(data, symbol, received, marks.get(symbol, 0))
        if trades:
            # All 200 rows new within the fresh window means overlap is unknown.
            if len(trades) == COUNT:
                scanner.stock_tick_cuts += 1
            marks[symbol] = newest
            scanner.inbox.push(("stock_ticks", symbol, received, trades), auxiliary=True)
        yield max(0., gate.next-gate.clock())
