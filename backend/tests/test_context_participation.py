from datetime import datetime
import json

import pytest

from app.services.context_participation import Participation, SYMBOLS, equity_session
from app.services.trading_day import TRADING_TZ

CONTRACT = "CON.F.US.MNQ.H27"
NOW = datetime(2026, 12, 22, 19, tzinfo=TRADING_TZ).timestamp()


def book(t, price=25100, contract=CONTRACT):
    return dict(at=t, contract=contract, price=price, bid=price-.25, ask=price+.25)


def stocks(t, price=100, size=10):
    return {s: dict(at=t, price=price, buy=2, sell=size-2, volume=size, turnover=99*size) for s in SYMBOLS}


def warmed():
    calc = Participation()
    for i in range(300):
        t = NOW+i
        # Deliberately repeat the five-second MNQ publication between frames.
        result = calc.update(t, book(t-i % 5), stocks(t))
        assert not result["event"]
    assert len(calc.future.rows) == 60
    return calc


def test_evening_observed_volume_momentum_and_missing_values():
    calc = Participation()
    start = stocks(NOW)
    for i in range(61):
        t = NOW+i
        inputs = stocks(t)
        inputs["AAPL"]["price"] = 99
        inputs["NVDA"] = dict(inputs["NVDA"], price=102, vwap=103)
        inputs["AMZN"] = start["AMZN"]
        inputs["AVGO"] = dict(price=100, at=t)
        result = calc.update(t, book(t, 25100-i), inputs if i else start)
    assert result["session"] == "evening"
    assert [result[k] for k in ("covered", "up", "down", "flat", "divergent")] == [7, 1, 1, 5, 1]
    assert result["momentum"] == pytest.approx(100/7, abs=.0001)
    rows = {r["symbol"]: r for r in result["stocks"]}
    assert "AMZN" not in rows
    assert rows["NVDA"]["relative"] == pytest.approx(200+1e4*60/25100, abs=.0001)
    assert not rows["NVDA"]["above_vwap"] and rows["NVDA"]["vwap_source"] == "provider"
    assert rows["MSFT"]["above_vwap"] and rows["MSFT"]["vwap_source"] == "sampled_60s"
    assert rows["AVGO"]["volume"] is None and rows["AVGO"]["above_vwap"] is None
    repeat = calc.update(t+1, book(t, 25040), inputs)
    assert repeat["qqq"]["volume"] == 140
    assert repeat["qqq"]["sell"] == 112 and repeat["qqq"]["buy"] == 28


def test_low_break_seven_hold_reclaim_and_immutable_review():
    calc = warmed()
    t = NOW+300
    current = stocks(t, size=500)
    current["NVDA"]["price"] = 98
    options = dict(comparison=dict(vix="diverges"), SPX=dict(flow=dict(at=t-61, calls=100)),
                   QQQ=dict(flow=dict(at=t, calls=3200, puts=700)))
    result = calc.update(t, book(t, 25099), current, options)
    event = result["event"]
    assert event["kind"] == "break" and event["side"] == "low"
    assert event["held"] == 7 and event["observed"] == 8 and event["divergent"]
    assert result["stocks"][0]["low"] and event["qqq_held"]
    assert event["before"]["at"] == t-15 and event["after"] is None
    assert event["during"]["flow"] == 3900 and event["during"]["vix"] == "diverges"
    for i in range(1, 5):
        assert calc.update(t+i, book(t, 25099), stocks(t+i))["event"] == event
    reclaimed = calc.update(t+5, book(t+5, 25101), stocks(t+5))["event"]
    assert reclaimed["kind"] == "reclaim" and reclaimed["held"] == 7 and reclaimed["absorption"]
    assert not reclaimed["held_by_symbol"]["NVDA"] and reclaimed["held_by_symbol"]["AAPL"]
    assert reclaimed["extreme"] == 25099 and reclaimed["level"] == 25100
    assert reclaimed["break_at"] == t and reclaimed["at"] == t+5
    assert reclaimed["before"] == event["before"]
    for i in range(6, 21):
        latest = calc.update(t+i, book(t+i, 25100), stocks(t+i))
    assert latest["event"]["after"]["at"] == t+20
    assert reclaimed["after"] is None and event["after"] is None
    assert json.dumps(latest, allow_nan=False)


def test_high_sweep_unknown_when_stale_or_broken_through():
    calc = warmed()
    t = NOW+300
    partial = stocks(t)
    partial["GOOGL"]["at"] = t-4
    partial["QQQ"]["price"] = 100.1
    event = calc.update(t, book(t, 25101), partial)["event"]
    assert event["side"] == "high" and not event["qqq_held"] and event["divergent"] is None
    assert event["held"] == event["observed"] == 7
    missing = stocks(t+1)
    del missing["TSLA"]
    missing["MSFT"]["price"] = 101
    calc.update(t+1, book(t+1, 25103), missing)
    reclaimed = calc.update(t+2, book(t+2, 25099), stocks(t+2))["event"]
    assert reclaimed["observed"] == 6 and reclaimed["held"] == 5
    assert reclaimed["kind"] == "reclaim" and reclaimed["extreme"] == 25103
    assert not reclaimed["qqq_held"] and not reclaimed["absorption"]
    assert not calc.update(t+3, book(t+3, contract="CON.F.US.MNQ.M27"), stocks(t+3))["event"]


def test_session_and_feed_gates():
    assert equity_session(NOW+3600) == "closed"
    assert equity_session(NOW-10*3600) == "premarket"
    assert equity_session(NOW-9*3600) == "regular"
    assert equity_session(NOW+2*86400-2*3600) == "closed"  # shortened Dec 24
    assert equity_session(NOW+3*86400-8*3600) == "closed"  # Christmas
    calc = warmed()
    t = NOW+300
    assert not calc.update(t, book(t+1, 25200), stocks(t))["event"]
    assert not calc.update(t+1, book(t-7, 25200), stocks(t+1))["event"]
    result = calc.update(t+14, book(t+14, 25200), stocks(t+14))
    assert result["covered"] == 0 and not result["event"]
    closed = calc.update(NOW+3600, None, stocks(NOW+3600))
    assert not closed["stocks"] and closed["qqq"] is None


def test_break_must_be_one_tick_and_reclaim_within_thirty_seconds():
    calc = warmed()
    t = NOW+300
    assert not calc.update(t, book(t, 25100.125), {})["event"]
    for i in range(1, 32):
        calc.update(t+i, book(t+i, 25102), {})
    result = calc.update(t+32, book(t+32, 25100), {})
    assert result["event"]["kind"] == "break" and result["event"]["divergent"] is None
