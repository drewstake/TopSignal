"""Bounded basket fallback with a simulated clock and the real endpoint gate."""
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
                              stock_tick_cuts=0, stock_ticks=Endpoint(300, 210, precise=True),
                              cursors=Counter(), calls=[], clock=clock)
    monkeypatch.setattr(scanner.stock_ticks, "clock", clock.time)
    monkeypatch.setattr(ticks, "time", clock)
    monkeypatch.setattr(feed, "connection", PRIMARY)
    monkeypatch.setattr(feed, "auxiliary", dict(state="degraded", generation=1,
                                               retry_at=AT+120, reason="disconnected"))

    def get(http, stop, gate, cfg, path, query):
        assert gate is scanner.stock_ticks and gate.admit(stop)
        assert path == "/market-data/stocks/ticks/list" and query["count"] == "200"
        symbol = query["symbol"]
        assert query["category"] == ("US_ETF" if symbol == "SPY" else "US_STOCK")
        scanner.calls.append(symbol)
        return dict(symbol=symbol, result=[trade(clock.now-.001)]), round(clock.now*1e9), clock.now

    monkeypatch.setattr(ticks, "get", get)
    return scanner


def test_offline_only_round_robin_uses_own_budget_and_queue(worker):
    gen = ticks.fallback(worker, None, {})
    for _ in range(18):
        worker.clock.now += next(gen)
    assert worker.calls == list(feed.BASKET)*2 and "QQQ" not in worker.calls
    assert worker.stock_ticks.total == 18
    assert worker.clock.now-AT >= 18*60/210-.001
    assert worker.inbox.queue.empty()
    assert [s for kind, s, _, _ in worker.inbox.drain() if kind == "stock_ticks"] == worker.calls
    assert len(worker.stock_tick_watermarks) == 9


def test_no_requests_while_connected_repairing_closed_or_throttled(worker, monkeypatch):
    gen = ticks.fallback(worker, None, {})
    for state in ("waiting", "connecting", "subscribed", "stopped"):
        monkeypatch.setitem(feed.auxiliary, "state", state)
        assert next(gen) > 0
    monkeypatch.setitem(feed.auxiliary, "state", "degraded")
    for connection in (None, ("other", "socket")):
        monkeypatch.setattr(feed, "connection", connection)
        assert next(gen) > 0
    monkeypatch.setattr(feed, "connection", PRIMARY)
    worker.clock.now = OPEN-6*3600
    assert next(gen) > 0
    worker.clock.now = AT+120
    assert next(gen) > 0
    worker.clock.now = AT
    worker.stock_ticks.paused_until = AT+60
    assert next(gen) > 0
    worker.clock.now += 60
    monkeypatch.setattr(feed, "auxiliary", dict(state="degraded", generation=1, missing=["AAPL"]))
    assert next(gen) > 0
    assert not worker.calls and not worker.stock_ticks.total


@pytest.mark.parametrize("transition", [dict(state="subscribed"), dict(state="connecting"),
                                       dict(generation=2), dict(retry_at=AT+240)])
def test_reconnect_or_new_outage_during_read_discards_reply(worker, monkeypatch, transition):
    original = ticks.get

    def reconnect(*args):
        response = original(*args)
        feed.auxiliary.update(transition)
        return response

    monkeypatch.setattr(ticks, "get", reconnect)
    next(ticks.fallback(worker, None, {}))
    assert worker.calls == ["NVDA"]
    assert not worker.stock_tick_watermarks and not list(worker.inbox.drain())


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
        next(ticks.fallback(worker, None, {}))
    assert worker.stock_tick_watermarks == {"NVDA": int(AT*1000)}
    assert [batch for _, _, _, batch in worker.inbox.drain()] == [
        [(AT-.3, 459.36, 80, ""), (AT-.1, 459.36, 80, "B"), (AT-.1, 459.36, 80, "B")],
        [(AT, 459.36, 80, "S")]]
    assert worker.stock_tick_cuts == 0


def test_full_fresh_reply_without_overlap_flags_possible_cut_once(worker, monkeypatch):
    data = dict(symbol="NVDA", result=[trade(AT-i/1000) for i in range(200)])
    monkeypatch.setattr(ticks, "get", lambda *args: (data, int(AT*1e9), AT))
    gen = ticks.fallback(worker, None, {})
    next(gen)
    worker.cursors["stock_ticks"] = 0
    next(gen)
    assert worker.stock_tick_cuts == 1
    assert [len(batch) for _, _, _, batch in worker.inbox.drain()] == [200]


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
