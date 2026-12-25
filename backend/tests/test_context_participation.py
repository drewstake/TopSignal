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


def test_trades_arriving_after_same_price_snapshot_count_once_on_observation():
    calc = Participation()
    for i in range(76):
        t = NOW+i
        mark = dict(at=t, price=100)
        if i == 5:
            mark.update(volume=10, turnover=1000, buy=0, sell=10)
        before = calc.update(t, None, {"NVDA": mark})["stocks"][0]
    assert before["volume"] is None and before["vwap_source"] is None
    batch = dict(mark, volume=10, turnover=990, buy=8, sell=2, trade_received=t+.5)
    first = calc.update(t+1, None, {"NVDA": batch})["stocks"][0]
    batch["trade_received"] = t+1.5
    second = calc.update(t+2, None, {"NVDA": batch})["stocks"][0]
    repeat = calc.update(t+3, None, {"NVDA": batch})["stocks"][0]
    assert len(calc.equities["NVDA"].rows) == 76
    assert before["volume"] is None and first["volume"] == 10
    assert second == repeat and second["volume"] == 20
    assert (second["buy"], second["sell"], second["volume_ratio"]) == (16, 4, 8)
    assert second["vwap_source"] == "sampled_60s" and second["above_vwap"]
    for i in range(4, 18):
        price = dict(at=t+i, price=100)
        result = calc.update(t+i, None, {"NVDA": price})["stocks"][0]
        if i == 16:
            assert result["volume"] == 10
    assert result["volume"] is None and result["vwap_source"] == "sampled_60s"


def test_future_regressing_and_stale_trade_receipts_are_ignored_and_gaps_reset_volume():
    calc = Participation()
    mark = dict(price=100, volume=5, turnover=500, buy=4, sell=1)
    for i, receipt in enumerate((NOW, NOW+2, NOW, NOW+1, NOW+.5, NOW+1.5)):
        inputs = {"QQQ": dict(mark, at=NOW+i, trade_received=receipt)}
        result = calc.update(NOW+i, None, inputs)["qqq"]
        assert result["volume"] == (5 if i < 3 else 10)
    # A future price cannot import trades or advance the receipt watermark.
    future = dict(mark, at=NOW+7, trade_received=NOW+6)
    assert calc.update(NOW+6, None, {"QQQ": future})["qqq"] is None
    valid = calc.update(NOW+7, None, {"QQQ": future})["qqq"]
    assert valid["volume"] == 15
    calc.update(NOW+12, None, {})
    resumed = calc.update(NOW+18, None, {"QQQ": dict(at=NOW+18, price=100)})["qqq"]
    assert resumed["volume"] is None and resumed["buy"] is None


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


@pytest.mark.parametrize("delay", [0, 2, 5, 7])
@pytest.mark.parametrize("sign", [1, -1])
def test_eight_lockstep_breaks_use_the_last_mnq_sample_even_after_stocks_return(delay, sign):
    calc = Participation()
    at = NOW+315
    for i in range(316):
        now = NOW+i+delay
        price = 100+sign if now == at else 100
        result = calc.update(now, book(NOW+i-i%5, 25100+sign if i == 315 else 25100), stocks(now, price))
    event = result["event"]
    assert result["market"] == CONTRACT and result["mnq_age"] == delay
    assert event["range_end"] == at-5 and event["mnq_at"] == at
    assert event["samples"] == dict.fromkeys(SYMBOLS, at)
    assert event["observed"] == 8 and event["held"] == 0
    assert event["divergent"] is False and event["qqq_held"] is False
    reclaimed = calc.update(now+1, book(at+1, 25100-sign), stocks(now+1))["event"]
    assert reclaimed["kind"] == "reclaim" and reclaimed["held"] == 0
    assert reclaimed["divergent"] is False


def test_a_missing_break_mark_or_an_unbracketed_stock_cannot_vote_for_a_hold():
    calc = warmed()
    t = NOW+300
    move = stocks(t, 101)
    del move["NVDA"]
    calc.update(t, book(t-5), move)
    late = stocks(t+2)
    late["AAPL"] = dict(at=t-1, price=100)
    event = calc.update(t+2, book(t, 25101), late)["event"]
    assert event["observed"] == 6 and event["held"] == 0
    assert event["divergent"] is None
    assert event["held_by_symbol"]["NVDA"] is event["held_by_symbol"]["AAPL"] is None
    assert set(event["samples"]) == set(SYMBOLS)-{"NVDA","AAPL"}
