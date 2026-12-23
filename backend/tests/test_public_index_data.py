from datetime import date, datetime, timezone

import pytest

from app.services.public_index_data import chain, dates, quotes
from app.services.qqq_levels import TRADING_TZ


DAY = date(2026, 12, 23)
EARLY = date(2026, 12, 24)
NEXT = date(2026, 12, 30)
AT = datetime(2026, 12, 23, 12, tzinfo=TRADING_TZ).timestamp()
CLOSE = datetime(2026, 12, 24, 13, tzinfo=TRADING_TZ).timestamp()


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


def cash(symbol="NDX", price="26550.75", at=AT):
    return dict(instrument=dict(symbol=symbol, type="INDEX"), outcome="SUCCESS",
                last=price, lastTimestamp=iso(at-1))


def row(side="C", strike=26550, root="NDXP", day=DAY, at=AT):
    code = f"{root:<6}{day:%y%m%d}{side}{round(strike*1000):08d}"
    return dict(instrument=dict(symbol=code, type="OPTION"), outcome="SUCCESS",
                openInterest="31", volume=20, bid="4", ask="4.4",
                bidTimestamp=iso(at-2), askTimestamp=iso(at-.25),
                optionDetails=dict(strikePrice=str(strike),
                                   greeks=dict(gamma=".0002", impliedVolatility=".30")))


def data(root="NDXP", strike=26550, day=DAY, at=AT):
    return dict(baseSymbol=root[:3]+"-INDEX", expirationDate=day.isoformat(),
                calls=[row("C", strike, root, day, at)], puts=[row("P", strike, root, day, at)])


def test_listed_dates_and_expiry_close():
    values = ["2026-12-30", "2026-12-23", "2026-12-22", "2026-12-25", "2026-12-26", "2026-12-30"]
    assert dates("NDX", dict(baseSymbol="NDX-INDEX", expirations=values), AT) == [DAY, NEXT]
    assert dates("VIX", dict(baseSymbol="VIX-INDEX", expirations=values), AT) == [NEXT]
    values.append(EARLY.isoformat())
    spx = dict(baseSymbol="SPX-INDEX", expirations=values)
    assert dates("SPX", spx, CLOSE-1) == [EARLY, NEXT]
    assert dates("SPX", spx, CLOSE) == [NEXT]
    for invalid in (None, [], ["2026-99-01"], [DAY.isoformat(), None], ["2026-W52-3"]):
        with pytest.raises(ValueError):
            dates("SPX", spx | dict(expirations=invalid), AT)


def test_reject_unexpected_envelopes_and_etfs():
    for value in (None, {}, dict(quotes={}), [], dict(quotes="")):
        with pytest.raises(ValueError):
            quotes(value, AT)
    for symbol, base in (("NDX", "QQQ"), ("NDX", "SPX-INDEX"), ("SPY", "SPY-INDEX"), ("QQQ", "QQQ")):
        with pytest.raises(ValueError):
            dates(symbol, dict(baseSymbol=base, expirations=[DAY.isoformat()]), AT)
        with pytest.raises(ValueError):
            chain(symbol, DAY, data() | dict(baseSymbol=base), AT)
    for invalid in (dict(calls=None), dict(puts=[]), dict(expirationDate=NEXT.isoformat())):
        with pytest.raises(ValueError):
            chain("NDX", DAY, data() | invalid, AT)


def test_cash_is_independent_fresh_and_unambiguous():
    others = [cash("SPX", 6550), cash("VIX", "17.2"), cash("QQQ", "600"), None]
    result = quotes(dict(quotes=[cash(), *others]), AT)
    assert set(result) == {"NDX", "SPX", "VIX"}
    assert result["NDX"].price == 26550.75
    assert result["NDX"].at == AT-1 and result["NDX"].received == AT
    assert result["SPX"].price == 6550 and result["VIX"].price == 17.2
    for invalid in (dict(lastTimestamp=iso(AT-4)), dict(lastTimestamp=iso(AT+.001)),
                    dict(lastTimestamp="2026-12-23T12:00:00"), dict(last=None),
                    dict(last=630), dict(last="NaN"), dict(instrument=dict(type="EQUITY", symbol="NDX")),
                    dict(outcome="FAILED"), dict(lastTimestamp=[])):
        assert set(quotes(dict(quotes=[cash() | invalid, *others]), AT)) == {"SPX", "VIX"}
    assert not quotes(dict(quotes=[cash(), cash(price=27000)]), AT)
    assert not quotes(dict(quotes=[cash(at=CLOSE)]), CLOSE)


@pytest.mark.parametrize("root,strike", [("NDXP", 26550), ("NDX", 26550), ("SPX", 6550),
                                          ("SPXW", 6550), ("VIX", 17.5), ("VIXW", 17.5)])
def test_expiration_roots_and_canonical_symbols(root, strike):
    today = chain(root[:3], DAY, data(root, strike), AT)
    assert len(today) == (2 if root in ("NDXP", "SPXW") else 0)
    payload = data(root, strike, NEXT)
    payload["calls"][0]["instrument"]["symbol"] = payload["calls"][0]["instrument"]["symbol"].replace(" ", "")
    result = chain(root[:3], NEXT, payload, AT)
    assert len(result) == 2
    for side in "CP":
        q = result[f"{root}261230{side}{round(strike*1000):08d}"]
        assert (q.source, q.day, q.side, q.strike) == ("public", NEXT, side, strike)
        assert (q.bid, q.ask, q.quoted, q.bid_at, q.ask_at) == (4, 4.4, AT-2, AT-2, AT-.25)
        assert (q.oi, q.gamma, q.iv, q.volume) == (31, .0002, .3, 20)


def test_two_sided_fresh_contracts_only_without_dropping_unrelated_rows():
    original = data()
    detail = row()["optionDetails"]
    invalid = [None, {}, row("P", strike=26560), row(root="N DX"), row(day=EARLY),
               row(root="QQQ"), row(root="SPXW"), row(root="NDXP1"), row(root="SPY")]
    for patch in (dict(askTimestamp=iso(AT-30)), dict(bidTimestamp=iso(AT-30)),
                  dict(askTimestamp=iso(AT+.001)), dict(bidTimestamp=iso(AT+.001)),
                  dict(bid=0), dict(ask=0), dict(bid=4.5), dict(ask=None),
                  dict(contractSize=10), dict(openInterest=1.2), dict(openInterest="NaN"),
                  dict(openInterest=None), dict(askTimestamp=None), dict(outcome="DENIED"),
                  dict(askTimestamp="2026-12-23T12:00:00"),
                  dict(instrument=row()["instrument"] | dict(type="INDEX")),
                  dict(optionDetails=detail | dict(greeks=dict(gamma="NaN"))),
                  dict(optionDetails=detail | dict(greeks={})), dict(optionDetails=[]),
                  dict(optionDetails=detail | dict(strikePrice=26551)),
                  dict(optionDetails=detail | dict(multiplier=10))):
        invalid.append(row() | patch)
    for call in invalid:
        assert list(chain("NDX", DAY, original | dict(calls=[call]), AT)) == ["NDXP261223P26550000"]
    duplicate = row()
    duplicate["instrument"]["symbol"] = "NDXP261223C26550000"
    original["calls"].append(duplicate)
    assert list(chain("NDX", DAY, original, AT)) == ["NDXP261223P26550000"]


def test_older_ask_sets_observation_time_and_last_trade_cannot_refresh_a_quote():
    payload = data()
    payload["puts"][0].update(askTimestamp=iso(AT-25.9), lastTimestamp=iso(AT))
    put = "NDXP261223P26550000"
    assert chain("NDX", DAY, payload, AT)[put].quoted == AT-25.9
    assert put not in chain("NDX", DAY, payload, AT+.1)


def test_zero_greeks_and_open_interest_and_shortened_session_boundaries():
    payload = data(day=EARLY, at=CLOSE)
    payload["calls"][0].update(openInterest="0", bid="11050", ask="11052")
    payload["calls"][0]["optionDetails"].update(greeks=dict(gamma="0"), contractMultiplier="100")
    q = chain("NDX", EARLY, payload, CLOSE-.1)["NDXP261224C26550000"]
    assert (q.oi, q.gamma, q.iv) == (0, 0, None)
    assert not chain("NDX", EARLY, payload, CLOSE)
    opened = AT-2.5*3600
    assert not chain("NDX", DAY, data(at=opened+1), opened+1)


def test_large_realistic_expiry_has_no_subscription_cutoff():
    payload = dict(baseSymbol="NDX-INDEX", calls=[row("C", k) for k in range(25000, 27580, 5)],
                   puts=[row("P", k) for k in range(25000, 27580, 5)])
    assert len(chain("NDX", DAY, payload, AT)) == 1032
