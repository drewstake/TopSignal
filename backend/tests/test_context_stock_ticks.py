"""Bounded basket polling with a simulated clock and the real endpoint gate."""
from collections import Counter
from datetime import date
from threading import Event
from types import SimpleNamespace

import pytest

from app.services import context_feed as feed, context_stock_ticks as ticks
from app.services.qqq_health import Endpoint
from app.services.qqq_levels import session
from app.services.webull_tape import FeedFailure

OPEN = session(date(2026, 12, 23))[0]
AT = OPEN+600
OWNER = "b"*64
PRIMARY = (OWNER, "primary")


def trade(at=AT, **fields):
    return dict(dict(time=str(round(at*1000)), price="459.3600", volume="80",
                     side="N", trading_session="RTH"), **fields)


@pytest.fixture
def worker(monkeypatch):
    clock = SimpleNamespace(now=AT)
    clock.time = lambda: clock.now
    scanner = SimpleNamespace(stop=Event(), inbox=feed.Inbox(OWNER), stock_tick_watermarks={},
                              stock_expanded=0, stock_beyond_200=0,
                              stock_tick_cuts=0, stock_ticks=Endpoint(300, 270, precise=True),
                              cursors=Counter(), calls=[], clock=clock)
    monkeypatch.setattr(scanner.stock_ticks, "clock", clock.time)
    monkeypatch.setattr(ticks, "time", clock)
    def get(http, stop, gate, cfg, path, query):
        assert gate is scanner.stock_ticks and gate.admit(stop)
        assert path == "/market-data/stocks/ticks/list" and query["count"] == "1000"
        symbol = query["symbol"]
        assert query["category"] == ("US_ETF" if symbol == "SPY" else "US_STOCK")
        scanner.calls.append(symbol)
        return dict(symbol=symbol, result=[trade(clock.now-.001)]), round(clock.now*1e9), clock.now

    monkeypatch.setattr(ticks, "get", get)
    return scanner


def test_continuous_round_robin_uses_own_budget_and_queue(worker):
    gen = ticks.collect(worker, None, {})
    for _ in range(18):
        worker.clock.now += next(gen)
    assert worker.calls == list(feed.BASKET)*2 and "QQQ" not in worker.calls
    assert worker.stock_ticks.total == 18
    assert worker.clock.now-AT >= 18*60/270-.001
    assert worker.inbox.queue.empty()
    assert [s for kind, s, _, _ in worker.inbox.drain() if kind == "stock_ticks"] == worker.calls
    assert len(worker.stock_tick_watermarks) == 9


def test_opening_rotation_keeps_every_name_and_bounds_nvda_revisits(worker):
    worker.clock.now = OPEN
    gen = ticks.collect(worker, None, {})
    for _ in range(270):
        worker.clock.now += next(gen)
    assert worker.stock_ticks.total == 270 and worker.clock.now >= OPEN+60-.001
    counts = Counter(worker.calls)
    assert set(counts) == set(feed.BASKET)
    assert min(counts.values()) >= 24
    turns = [i for i, s in enumerate(worker.calls) if s == "NVDA"]
    assert max(b-a for a, b in zip(turns, turns[1:])) == 4
    assert [s for s in worker.calls if s != "NVDA"][:16] == list(feed.BASKET[1:])*2


def test_priority_persists_through_third_minute_and_midday_bursts(worker, monkeypatch):
    worker.clock.now = OPEN+175
    turns = [ticks.next_stock(worker, worker.clock.now) for _ in range(22)]
    assert turns.count("NVDA") == 6
    assert [s for s in turns if s != "NVDA"] == list(feed.BASKET[1:])*2
    worker.clock.now = OPEN+7200
    worker.cursors.clear()
    sizes = {}
    def get(http, stop, gate, cfg, path, query):
        name = query["symbol"]
        sizes[name] = int(query["count"])
        at = worker.clock.now
        rows = [trade(at-i*.0015) for i in range(320)] if not worker.calls else []
        worker.calls.append(name)
        return dict(symbol=name, result=rows), int(at*1e9), at
    monkeypatch.setattr(ticks, "get", get)
    gen = ticks.collect(worker, None, {})
    for _ in range(13):
        next(gen)
    assert worker.calls[::3] == ["NVDA"]*5
    assert [s for s in worker.calls if s != "NVDA"] == list(feed.BASKET[1:])
    assert all(sizes[name] == 1000 for name in ("NVDA", "GOOGL", "SPY", "META"))
    worker.clock.now += 31
    assert [ticks.next_stock(worker, worker.clock.now) for _ in range(9)] == [*feed.BASKET[1:], "NVDA"]


def test_subsecond_full_opening_window_accelerates_briefly_and_keeps_the_cut(worker, monkeypatch):
    worker.clock.now = OPEN+60
    def fetch(http, stop, gate, cfg, path, query):
        at = worker.clock.now
        return dict(symbol="NVDA", result=[trade(at-i*.00089) for i in range(1000)]), int(at*1e9), at
    monkeypatch.setattr(ticks, "get", fetch)
    next(ticks.collect(worker, None, {}))
    assert worker.stock_tick_cuts == 1
    turns = [ticks.next_stock(worker, worker.clock.now) for _ in range(12)]
    assert turns[2::3] == ["NVDA"]*4
    assert [s for s in turns if s != "NVDA"] == list(feed.BASKET[1:])
    worker.clock.now += 5
    assert [ticks.next_stock(worker, worker.clock.now) for _ in range(3)] == list(feed.BASKET[1:4])


def test_busy_stock_gets_bounded_extra_turns_then_reverts(worker, monkeypatch):
    worker.clock.now = OPEN+1800
    seen = []
    def get(http, stop, gate, cfg, path, query):
        name = query["symbol"]
        seen.append((name, int(query["count"])))
        now = worker.clock.now
        rows = [trade(now-i/1000) for i in range(650)] if len(seen) == 2 else []
        return dict(symbol=name, result=rows), int(now*1e9), now
    monkeypatch.setattr(ticks, "get", get)
    gen = ticks.collect(worker, None, {})
    for _ in range(20):
        next(gen)
    assert [i for i, (s, _) in enumerate(seen) if s == "AAPL"] == [1, 6, 11, 16]
    assert all(n == 1000 for s, n in seen if s in {"AAPL", "AVGO", "MSFT", "NVDA"})
    assert worker.stock_tick_cuts == 0
    worker.clock.now += 31
    assert [ticks.next_stock(worker, worker.clock.now) for _ in range(9)] == list(feed.BASKET)


def test_basket_does_not_depend_on_qqq_and_sleeps_while_closed(worker, monkeypatch):
    gen = ticks.collect(worker, None, {})
    worker.clock.now = OPEN-6*3600
    assert next(gen) > 0 and not worker.calls
    worker.clock.now = AT
    for primary in (None, PRIMARY, None):
        monkeypatch.setattr(feed, "connection", primary)
        worker.clock.now += next(gen)
    assert worker.calls == list(feed.BASKET[:3])


def test_overlapping_replies_preserve_multiplicity_across_restart(worker, monkeypatch):
    first = trade(AT-.1, side="B")
    second = trade(AT, side="S")
    replies = iter([[first, first, trade(AT-.3)], [second, first, first], [second]])

    def get(http, stop, gate, cfg, path, query):
        assert query["symbol"] == "NVDA"
        return dict(symbol="NVDA", result=next(replies)), int(AT*1e9), AT

    monkeypatch.setattr(ticks, "get", get)
    for _ in range(3):
        worker.cursors["stock_ticks"] = 0
        next(ticks.collect(worker, None, {}))
    assert worker.stock_tick_watermarks == {"NVDA": int(AT*1000)}
    assert [batch for _, _, _, batch in worker.inbox.drain()] == [
        [(AT-.3, 459.36, 80, ""), (AT-.1, 459.36, 80, "B"), (AT-.1, 459.36, 80, "B")],
        [(AT, 459.36, 80, "S")]]
    assert worker.stock_tick_cuts == 0


def test_full_fresh_reply_without_overlap_flags_possible_cut_once(worker, monkeypatch):
    data = dict(symbol="NVDA", result=[trade(AT-i/1000) for i in range(1000)])
    monkeypatch.setattr(ticks, "get", lambda *args: (data, int(AT*1e9), AT))
    gen = ticks.collect(worker, None, {})
    next(gen)
    worker.cursors["stock_ticks"] = 0
    next(gen)
    assert worker.stock_tick_cuts == 1
    assert worker.stock_expanded == 2 and worker.stock_beyond_200 == 800
    assert [len(batch) for _, _, _, batch in worker.inbox.drain()] == [1000]


def test_adaptive_window_only_changes_the_next_request_for_the_busy_symbol(worker, monkeypatch):
    worker.clock.now = OPEN+1800
    sizes = []
    def get(http, stop, gate, cfg, path, query):
        sizes.append(query["count"])
        at = worker.clock.now
        rows = [trade(at-i/1000) for i in range(360)] if len(sizes) == 1 else []
        return dict(symbol=query["symbol"], result=rows), int(at*1e9), at
    monkeypatch.setattr(ticks, "get", get)
    gen = ticks.collect(worker, None, {})
    for symbol, delta in [("AMZN", 0), ("TSLA", 1), ("AMZN", 1), ("AMZN", 90)]:
        worker.cursors["stock_ticks"] = feed.BASKET.index(symbol)
        worker.clock.now += delta
        next(gen)
    assert sizes == ["500", "500", "1000", "500"]
    assert worker.stock_beyond_200 == 160 and worker.stock_tick_cuts == 0
    assert ticks.depth(OPEN-1, OPEN+90) == 200
    assert ticks.depth(OPEN+900, 0) == 500
    early_open, early_close = session(date(2026, 12, 24))
    assert ticks.depth(early_open, 0) == ticks.depth(early_close-600, 0) == 1000
    assert ticks.depth(early_close, 0) == 200


@pytest.mark.parametrize("day", [date(2026, 12, 23), date(2026, 12, 24)])
def test_deep_window_starts_ten_minutes_before_equity_auction(day):
    close = session(day)[1]-900
    assert ticks.depth(close-601, 0) == 500
    assert ticks.depth(close-600, 0) == ticks.depth(close-1, 0) == 1000


@pytest.mark.parametrize("response", [None, {}, dict(symbol="QQQ", result=[]),
                                     dict(symbol="SPY", delay_minutes=15, result=[]),
                                     dict(symbol="SPY", result=[trade(symbol="MSFT")]),
                                     dict(symbol="SPY", result=[trade()]*201),
                                     dict(symbol="SPY", result="bad")])
def test_unverified_replies_are_rejected(response):
    with pytest.raises(FeedFailure, match="unverified_stock_ticks"):
        ticks._trades(response, "SPY", AT, 0)


def test_execution_age_session_boundaries_and_bad_values():
    rows = [trade(AT-3), trade(AT-3.001), trade(AT+.001), trade(time="09:39:59"),
            trade(price="nan"), trade(price="-5"), trade(volume=0), trade(volume="0.5"),
            trade(volume=True), trade(delay_minutes=15), trade(trading_session="PRE")]
    assert ticks._trades(dict(symbol="AAPL", result=rows), "AAPL", AT, 0) == (
        [(AT-3, 459.36, 80, "")], int((AT-3)*1000))
    for at, period in [(OPEN-1, "PRE"), (OPEN, "RTH"), (OPEN+6.5*3600, "ATH")]:
        rows = [trade(at, trading_session=period), trade(at-1, trading_session=period)]
        trades, _ = ticks._trades(dict(symbol="SPY", result=rows), "SPY", at, 0)
        assert len(trades) == (2 if period == "PRE" else 1)
