from dataclasses import replace
from datetime import date, datetime
import json
from math import exp, log, pi, sqrt

import pytest

from app.services.context_options import ContextOptions, option_window, parse_code
from app.services.qqq_levels import Option, Quote, TRADING_TZ, YEAR


DAY = date(2026, 12, 22)
CONTRACT = "CON.F.US.MNQ.H27"


def clock(hm, day=DAY):
    return datetime.fromisoformat(f"{day} {hm}").replace(tzinfo=TRADING_TZ).timestamp()


AT = clock("10:30")


def chain(root="NDXP", at=AT, center=26500, interval=5, expiry="261222", iv=.25, shift=0):
    rows = []
    for i in range(-2, 3):
        strike = center+i*interval
        for side in "CP":
            midpoint = 2*interval+(shift-i*interval)*(.5 if side == "C" else -.5)
            peak = 1 if side == "C" else -1
            rows.append(dict(symbol=f"{root}{expiry}{side}{round(strike*1000):08d}",
                             strike_price=strike, bid=midpoint-.1, ask=midpoint+.1, quote_time=int(at*1000),
                             gamma=".001", open_interest=90 if i == peak else 10,
                             volume="101" if i == -2 else "4", imp_vol=str(iv), delay_minutes="0"))
    return rows


def view(model, at=AT, price=26600, **kwargs):
    args = dict(spots={}, future=Quote(price, at), contract=CONTRACT)
    result = model.view(at, **{**args, **kwargs})
    json.dumps(result, allow_nan=False)
    return result


def public(rows):
    result = {}
    for raw in rows:
        code = raw["symbol"]
        _, day, side, strike = parse_code(code)
        quoted = raw["quote_time"]/1000
        result[code] = Option(side, day, strike, raw["open_interest"], float(raw["gamma"]),
                              float(raw["imp_vol"]), quoted, bid=raw["bid"], ask=raw["ask"],
                              bid_at=quoted, ask_at=quoted, source="public")
    return result


def test_symbol_and_exchange_boundaries_for_index_options_and_holidays():
    assert parse_code("NDXP261222P26505000") == ("NDXP", DAY, "P", 26505)
    for code in ("NDXP1261222P26505000", "SPY261332C00000000", "AAPL261222C00100000"):
        with pytest.raises(ValueError):
            parse_code(code)
    for symbol in ("SPX", "VIX"):
        assert not option_window(symbol, clock("20:14:59"))
        assert option_window(symbol, clock("20:15")) == (
            date(2026, 12, 23), clock("20:15"), clock("09:25", date(2026, 12, 23)))
        assert not option_window(symbol, clock("09:25"))
        assert option_window(symbol, clock("16:50"))
        assert not option_window(symbol, clock("17:00"))
        assert not option_window(symbol, clock("21:00", date(2026, 12, 24)))
    for symbol in ("NDX", "QQQ", "SPY"):
        assert not option_window(symbol, clock("20:25"))
        assert option_window(symbol, clock("09:30"))
        assert not option_window(symbol, clock("16:15"))


@pytest.mark.parametrize("symbol", ["QQQ", "SPY"])
def test_etf_context_opens_early_and_resets_at_the_regular_open(symbol):
    assert not option_window("NDX", clock("07:30"))
    assert not option_window(symbol, clock("07:29:59"))
    assert option_window(symbol, clock("07:30")) == (DAY, clock("07:30"), clock("09:25"))
    model = ContextOptions()
    at = clock("09:24:59")
    model.snapshots(symbol, chain(symbol, at, 600, 1), at)
    early = view(model, at, spots={symbol: Quote(600, at)})[symbol]
    assert early["status"] == "live" and early["spot"] == 600 and early["walls"]
    assert early["expires"] == clock("09:25")
    assert view(model, clock("09:25"))[symbol]["status"] == "closed"
    assert view(model, clock("09:30"))[symbol]["status"] != "live"


def test_index_parity_distinct_synchronized_pairs_required_before_mapping():
    model = ContextOptions()
    for i in (0, 1, 2):
        at = AT+i
        assert len(model.snapshots("NDX", chain(at=at), at)) == 10
        result = view(model, at, qqq_levels=[26609.75], nq_levels=[26605, 26593])["NDX"]
        assert result["spot_source"] == "parity" and result["spot"] == 26500
        assert result["status"] == "live" and result["contracts"] == 10
        if i < 2:
            assert result["basis"] is None and result["walls"][0]["price"] is None
            # Repeated readings of the same pair cannot validate the basis.
            assert view(model, at)["NDX"]["basis"] is None
    assert result["basis"] == 100 and result["basis_at"] == at and result["basis_expires"] == at+7
    assert result["overlap_sources"] == ["QQQ", "NQ"]
    assert view(model, at, qqq_levels=[None, float("nan")])["NDX"]["overlap_sources"] == []
    call, put = result["walls"]
    assert (call["strike"], call["price"], call["overlap"]) == (26505, 26605, ["QQQ", "NQ"])
    assert call["exposure"] == pytest.approx(90*.001*100*26500**2*.01)
    assert (put["price"], put["overlap"]) == (26595, ["NQ"])
    assert [p["gamma_oi"] for p in result["concentrations"]] == pytest.approx([8, -8])
    assert result["net"] == pytest.approx(0)
    assert result["expirations"] == [dict(day=str(DAY), dte=0, calls=130, puts=130, net=0, gamma_oi=0)]
    assert result["oi_peaks"][0] == dict(side="C", strike=26505, oi=90)
    assert result["unusual"][0]["volume"] == 101
    assert view(model, at, price=28000)["NDX"]["basis"] is None
    assert view(model, at, contract="CON.F.US.MNQ.M27")["NDX"]["basis"] is None
    assert view(model, at+5)["NDX"]["spot"] is None
    assert view(model, at+31)["NDX"]["status"] == "stale"


@pytest.mark.parametrize("problem", ["skew", "dispersion", "width", "insufficient", "next_day"])
def test_bad_parity_keeps_native_strikes_only(problem):
    raw = chain(expiry="261223" if problem == "next_day" else "261222")
    if problem == "skew":
        for row in raw[::2]:
            row["quote_time"] -= 2200
    if problem == "dispersion":
        raw[0]["bid"] += 3
        raw[0]["ask"] += 3
    if problem == "width":
        for row in raw:
            row["ask"] += 4
    if problem == "insufficient":
        for row in raw[4:]:
            row["bid"] = 0
    model = ContextOptions()
    model.snapshots("NDX", raw, AT)
    value = view(model)["NDX"]
    assert value["spot"] is value["basis"] is value["net"] is None
    assert value["walls"][0]["strike"] == 26505
    assert value["walls"][0]["price"] is value["walls"][0]["exposure"] is None
    assert value["expirations"][0]["dte"] == int(problem == "next_day")


def test_cash_precedence_bad_clocks_outlier_and_delivery_change():
    model = ContextOptions()
    model.snapshots("NDX", chain(), AT)
    for i in range(3):
        now = AT+i
        result = view(model, now, spots={"NDX": Quote(26502, now)})["NDX"]
    assert result["spot_source"] == "cash" and result["basis"] == 98
    for future in (None, Quote(26600, now-2), Quote(26620, now), Quote(26600, now, now+1)):
        assert view(model, now, spots={"NDX": Quote(26502, now)}, future=future)["NDX"]["basis"] is None
    assert view(model, now, spots={"NDX": Quote(26502, now)}, contract="CON.F.US.ENQ.H27")["NDX"]["basis"] is None


def test_gap_never_projects_but_three_recent_synchronized_observations_can_validate():
    model = ContextOptions()
    for t in (0, 9, 18):
        if t:
            assert view(model, AT+t-1)["NDX"]["basis"] is None
        model.snapshots("NDX", chain(at=AT+t), AT+t)
        result = view(model, AT+t)["NDX"]
    assert result["basis"] == 100
    model.snapshots("NDX", chain(at=AT+50), AT+50)
    assert view(model, AT+50)["NDX"]["basis"] is None


def test_short_hold_keeps_original_time_and_label_and_expires_on_loss_or_contradiction():
    model = ContextOptions()
    for i in (0, 12, 24):
        at = AT+i
        model.snapshots("NDX", chain(at=at), at)
        view(model, at)
    assert view(model, at+1, future=None)["NDX"]["basis"] is None
    assert view(model, at+2, future=Quote(26600, at, at, at+3))["NDX"]["basis"] is None
    assert view(model, at+7, future=Quote(26600, at))["NDX"]["basis"] is None
    held = view(model, at+8)["NDX"]
    assert held["spot_source"] == "parity" and held["spot"] is None
    assert held["basis"] == 100 and held["basis_at"] == at and held["basis_expires"] == at+12
    assert view(model, at+12)["NDX"]["basis"] is None
    model.snapshots("NDX", chain(at=at+14), at+14)
    assert view(model, at+14)["NDX"]["basis"] == 100
    model.snapshots("NDX", chain(at=at+16), at+16)
    assert view(model, at+16, price=26612)["NDX"]["basis"] is None
    assert view(model, at+17)["NDX"]["basis"] is None
    assert view(model, at+18, spots={"NDX": Quote(26500, at+18)})["NDX"]["basis"] is None


def test_no_trade_day_for_am_series_and_no_expired_pm_or_stale_afternoon_gth():
    model = ContextOptions()
    for root, center in (("NDX", 26500), ("SPX", 6000), ("VIX", 20), ("VIXW", 20)):
        model.snapshots(root[:3], chain(root, center=center), AT)
        assert view(model)[root[:3]]["status"] != "live"
    for root, center in (("NDXP", 26500), ("SPXW", 6000)):
        model.snapshots(root[:3], chain(root, clock("15:59:59"), center=center), clock("15:59:59"))
        assert view(model, clock("16:00"))[root[:3]]["status"] != "live"
    evening = clock("20:30")
    raw = chain("SPXW", evening, 6000, expiry="261223")
    model.snapshots("SPX", [dict(r, quote_time=int(AT*1000)) for r in raw], evening)
    assert view(model, evening)["SPX"]["status"] != "live"
    model.snapshots("SPX", raw, evening)
    value = view(model, evening)["SPX"]
    assert value["status"] == "live" and value["spot"] == 6000 and value["spot_source"] == "parity"
    assert value["walls"][0]["price"] is None
    assert value["expirations"][0]["dte"] == 0
    assert view(model, evening+31)["SPX"]["status"] == "stale"
    model.snapshots("SPX", chain("SPXW", evening+60, 6000, expiry="261223", shift=1), evening+60)
    assert view(model, evening+60, price=26610)["comparison"]["spx"] == "confirms"


def test_partial_gamma_coverage_unsafe_rows_and_no_future_quotes():
    model = ContextOptions()
    raw = chain()
    bad = [dict(raw[0], **kw) for kw in (
        dict(symbol="SPY261222C26490000"), dict(delay_minutes="15"), dict(quote_time=AT*1000+1),
        dict(strike_price="NaN"), dict(multiplier=50), dict(bid=100), dict(symbol=[]), dict(ask=None))]
    assert not model.snapshots("NDX", bad, AT)
    model.snapshots("NDX", [dict(r, gamma=None) if i < 6 else r for i, r in enumerate(raw)], AT+1)
    assert view(model)["NDX"]["status"] != "live"
    value = view(model, AT+1)["NDX"]
    assert value["paired"] == 4 and value["contracts"] == 10 and value["walls"] == []
    assert value["oi_peaks"] and value["net"] is None


def test_gamma_flip_only_when_fixed_iv_check_reproduces_exposures():
    model = ContextOptions()
    raw = chain()
    width = .25*sqrt((clock("16:00")-AT)/YEAR)
    for r in raw:
        z = log(26501/r["strike_price"])/width+width/2
        r["gamma"] = exp(-.5*z*z)/(sqrt(2*pi)*26501*width)
    model.snapshots("NDX", raw, AT)
    result = view(model, spots={"NDX": Quote(26501, AT)})["NDX"]
    assert abs(result["flip"]["strike"]-26500) < 1 and result["flip"]["price"] is None
    model.snapshots("NDX", [dict(r, gamma=.3) for r in raw], AT+1)
    result = view(model, AT+1, spots={"NDX": Quote(26501, AT+1)})["NDX"]
    assert result["flip"] is None


def test_mixed_settlement_clocks_preserve_observed_iv_and_pair_per_root():
    model = ContextOptions()
    expiry = date(2027, 1, 15)
    for root, settle in (("NDXP", "16:00"), ("NDX", "09:30")):
        raw = chain(root, expiry="270115", interval=100)
        width = .25*sqrt((clock(settle, expiry)-AT)/YEAR)
        for r in raw:
            z = log(26501/r["strike_price"])/width+width/2
            r["gamma"] = exp(-.5*z*z)/(sqrt(2*pi)*26501*width)
        model.snapshots("NDX", raw, AT)
    result = view(model, spots={"NDX": Quote(26501, AT)})["NDX"]
    assert result["iv"] == .25 and result["paired"] == 20
    assert result["spot_source"] == "cash" and result["flip"] is not None
    assert result["expirations"][0]["calls"] == 260


def test_qqq_fanout_only_accepts_verified_observations():
    from app.services.webull_chain import parse

    model = ContextOptions()
    raw = chain("QQQ", center=650, interval=1)
    rows = parse(raw, [r["symbol"] for r in raw], AT)
    assert len(model.snapshots("QQQ", rows, AT)) == 10
    value = view(model, spots={"QQQ": Quote(650, AT)})["QQQ"]
    assert value["walls"][0]["strike"] == 651 and value["basis"] is None
    assert value["net"] == pytest.approx(0)


@pytest.mark.parametrize("gap,expected", [(10, True), (16, False)])
def test_spx_reaction_requires_three_distinct_observations(gap, expected):
    model = ContextOptions()
    for i, shift in ((0, 2), (gap, 6), (gap+10, 3)):
        at = AT+i
        model.snapshots("SPX", chain("SPXW", at, 6000, shift=shift), at)
        view(model, at)
        result = view(model, at+1)["SPX"]
    assert bool(result["reaction"]) == expected


def test_matched_changes_spx_reaction_and_vix_option_only_context():
    model = ContextOptions()
    for i, spot in ((0, 6000), (58, 6002), (59, 6006), (60, 6003)):
        at = AT+i
        model.snapshots("VIX", chain("VIXW", at, 20, 1, expiry="261230", iv=.7+i*.001), at)
        model.snapshots("SPX", chain("SPXW", at, 6000, shift=spot-6000), at)
        model.snapshots("SPY", chain("SPY", at, 600, 1), at)
        raw = chain(at=at)
        if i > 0:
            raw[4]["open_interest"] = 100
        model.snapshots("NDX", raw, at)
        value = view(model, at, 26600+i*.01, spots={"VIX": Quote(12, at), "SPY": Quote(601-i*.01, at)})
    assert value["comparison"] == dict(spx="confirms", spy="diverges", vix="diverges")
    assert value["VIX"]["iv_change"] == pytest.approx(.06)
    assert value["VIX"]["spot"] is None and not value["VIX"]["walls"]
    assert value["VIX"]["oi_peaks"] and value["VIX"]["expirations"][0]["dte"] == 8
    assert value["SPX"]["reaction"] == dict(side="C", at=at, strike=6005, direction="reject")
    for symbol in ("SPX", "SPY"):
        assert value[symbol]["basis"] is None and value[symbol]["walls"][0]["price"] is None
    assert value["NDX"]["migration"] == dict(C=-5, P=0)
    assert value["NDX"]["net_change"] == pytest.approx(90*.001*100*26500**2*.01)


def test_rotating_expiries_cannot_flip_the_matched_ndx_change():
    model = ContextOptions()
    for i, extra, dominant in [(0, "261223", "C"), (60, "261224", "P")]:
        at = AT+i
        rolling = chain(at=at, expiry=extra)
        for row in rolling:
            if row["symbol"][-9] == dominant:
                row["open_interest"] = 500
        model.snapshots("NDX", chain(at=at)+rolling, at)
        current = view(model, at, spots={"NDX": Quote(26500, at)})["NDX"]
        if i == 0:
            assert current["net"] > 0 and "matched" not in current
    assert current["net"] < 0
    matched = current["matched"]
    assert matched["expirations"] == [str(DAY)] and matched["contracts"] == 10
    assert matched["net"] == pytest.approx(0, abs=1e-6)
    assert matched["change"] == current["net_change"] == 0
    assert current["migration"] == dict(C=0, P=0)
    # No common expiration, even at identical strike prices.
    model.snapshots("NDX", chain(at=AT+120, expiry="261228"), AT+120)
    unpaired = view(model, AT+120, spots={"NDX": Quote(26500, AT+120)})["NDX"]
    assert "matched" not in unpaired and unpaired["net_change"] is None


def test_snapshot_jump_is_an_estimate_and_cannot_create_individual_prints():
    from app.services.qqq_intelligence import flow, series
    model = ContextOptions()
    code = "QQQ261222C00600000"
    before = Option("C", DAY, 600, 200, .02, .2, AT, bid=1.8, ask=2, bid_at=AT, ask_at=AT,
                    source="webull", volume=100, traded=AT-1)
    after = replace(before, volume=200, last=2, traded=AT+1, quoted=AT+1)
    estimate = flow([after], {series(before): before}, 600, AT+1, AT)
    assert estimate["buys"] == 100 and estimate["premium"] == 20_000
    model.snapshots("QQQ", {code: before}, AT)
    model.snapshots("QQQ", {code: after}, AT+1)
    assert view(model, AT+1)["QQQ"]["flow"] is None
    ticks = [dict(time=int((AT+.5)*1000), price=1.8, volume=90),
             dict(time=int((AT+1)*1000), price=2, volume=10)]
    assert len(model.prints(code, ticks, AT+1.5)) == 2
    observed = view(model, AT+1.5)["QQQ"]["flow"]
    assert observed["contracts"] == 100 and observed["calls"] == 18_200
    assert observed["sell"] == 16_200 and observed["buy"] == 2_000


def test_shifted_wall_placebos_can_also_overlap_and_react():
    from app.services.context_options import _project
    from app.services.wall_reaction import reaction
    levels = {"QQQ": [26000, 26040]}
    assert [_project(25900+shift, 100, levels)["overlap"] for shift in (0, 20, 40)] == [["QQQ"], [], ["QQQ"]]
    # Same path, no predictive assumption. Both the original and a displaced
    # wall meet the touch/return rule, even in opposite directions.
    path = [600.30, 599.90, 600.30, 599.90]
    for shift in (0, .20):
        samples = [(AT+i, AT+i, p, [("C", 600+shift)], "test") for i, p in enumerate(path)]
        for direction, offset in ((1, 2), (-1, 3)):
            assert reaction(samples[:offset+1], AT+offset, direction)["strike"] == 600+shift


def test_trade_direction_multiplicity_and_potential_spread_legs():
    model = ContextOptions()
    raw = chain("SPY", AT, 600, 1)
    model.snapshots("SPY", raw, AT)
    view(model)
    call, put = raw[6], raw[7]
    tick = dict(time=int((AT+.5)*1000), price=call["ask"], volume=1000, side="S")
    assert len(model.prints(call["symbol"], [tick, tick], AT+1)) == 2
    assert not model.prints(call["symbol"], [tick], AT+1.5)
    value = view(model, AT+1.5)["SPY"]["flow"]
    assert value["large"] == 2 and value["repeated"] == 1
    assert value["buy"] == value["calls"] == value["near_wall"] == call["ask"]*100*2000
    assert value["unknown"] == value["sell"] == value["puts"] == 0
    assert value["by_expiry"] == [dict(day=str(DAY), premium=value["buy"])]
    assert value["by_strike"] == [dict(strike=601, premium=value["buy"])]
    model.prints(put["symbol"], [dict(tick, price=put["bid"])], AT+2)
    value = view(model, AT+2)["SPY"]["flow"]
    assert value["buy"] == value["sell"] == 0
    assert value["unknown"] == value["calls"]+value["puts"]
    assert value["contracts"] == 3000 and value["large"] == 3
    assert view(model, AT+61)["SPY"]["flow"] is None


def test_direction_ignores_later_stale_or_midpoint_quotes_and_trade_backfill():
    model = ContextOptions()
    raw = chain()
    call = raw[0]
    model.snapshots("NDX", raw, AT+1)
    ticks = [dict(time=int((AT+t)*1000), price=call["bid"], volume=1)
             for t in (-120, .2, 1.5, 2.1, 15)]
    ticks.append(dict(time=int((AT+1.6)*1000), price=call["bid"]+.1, volume=1))
    assert len(model.prints(call["symbol"], ticks, AT+3)) == 4
    flow = view(model, AT+3)["NDX"]["flow"]
    assert flow["sell"] == call["bid"]*100 and flow["buy"] == 0
    assert flow["unknown"] == pytest.approx((call["bid"]*3+.1)*100)


def test_excess_traffic_suppresses_partial_minute_and_recovers(monkeypatch):
    monkeypatch.setattr("app.services.context_options.MAX_PRINT_KEYS", 2)
    model = ContextOptions()
    code = chain()[0]["symbol"]
    ticks = [dict(price=10, time=int((AT+i)*1000), volume=1) for i in range(3)]
    assert len(model.prints(code, ticks, AT+3)) == 2
    item = view(model, AT+3)["NDX"]
    assert item["flow"] is None and item["flow_overflow"]
    assert not view(model, AT+63)["NDX"]["flow_overflow"]
    model.prints(code, [dict(ticks[0], time=int((AT+64)*1000))], AT+64)
    assert view(model, AT+64)["NDX"]["flow"]["contracts"] == 1


def test_public_chain_is_index_only_and_rechecks_contract_and_both_clocks():
    model = ContextOptions()
    for symbol in ("QQQ", "SPY"):
        raw = chain(symbol, center=650, interval=1)
        model.snapshots(symbol, raw, AT)
        previous = view(model)[symbol]
        assert not model.public_chain(symbol, public(raw), AT)
        assert view(model)[symbol] == previous
    for root in ("NDX", "SPX", "VIX", "VIXW"):
        assert not model.public_chain(root[:3], public(chain(root)), AT)  # same-day AM
    overnight = clock("20:30")
    extended = chain("SPXW", at=overnight, center=6000, expiry="261223")
    assert not model.public_chain("SPX", public(extended), overnight)
    assert model.snapshots("SPX", extended, overnight)
    code, row = next(iter(public(chain()).items()))
    assert not model.public_chain("SPX", {code: row}, AT)
    assert not model.snapshots("NDX", {code: row}, AT)
    for change in (dict(source="webull"), dict(day=date(2026, 12, 23)), dict(side="P"),
                   dict(strike=row.strike+5), dict(gamma=None), dict(oi=None),
                   dict(ask_at=AT+1), dict(bid_at=AT-1), dict(quoted=AT-1),
                   dict(iv=float("nan")), dict(volume="12")):
        assert not model.public_chain("NDX", {code: replace(row, **change)}, AT)
    assert model.public_chain("NDX", {"bad": row, code: row}, AT+1) == 1
    assert view(model)["NDX"]["status"] != "live"  # not yet received
    assert view(model, AT+1)["NDX"]["contracts"] == 1
    assert not model.public_chain("NDX", {code: row}, AT)
    older = replace(row, quoted=AT-1, bid_at=AT-1)
    assert not model.public_chain("NDX", {code: older}, AT+2)


def test_rollup_selects_a_whole_row_per_code_and_never_counts_both_providers():
    model = ContextOptions()
    raw = chain()
    assert model.public_chain("NDX", public(raw), AT) == 10
    tick = int((AT+1)*1000)
    # Tie goes to Webull. A newer incomplete row must not replace, or supply
    # volume to, a complete Public quote. The third Webull row wins on time.
    model.snapshots("NDX", [dict(raw[0], open_interest=30),
                            dict(raw[1], quote_time=tick, gamma=None, volume=9999),
                            dict(raw[2], quote_time=tick, open_interest=50)], AT+1)
    value = view(model, AT+1)["NDX"]
    assert value["sources"] == {"webull": 2, "public": 8}
    assert value["paired"] == value["contracts"] == 10
    assert value["expirations"][0]["calls"] == 190 and value["expirations"][0]["puts"] == 130
    assert value["net_gamma_oi"] == pytest.approx(6)
    assert all(r["volume"] < 9999 for r in value["unusual"])
    assert view(model, AT+25)["NDX"]["expires"] == AT+30
    assert view(model, AT+26)["NDX"]["sources"] == {"webull": 2, "public": 0}
    model.public_chain("NDX", public(chain(at=AT+61, iv=.29)), AT+61)
    latest = view(model, AT+61)["NDX"]
    assert latest["sources"] == {"public": 10, "webull": 0}
    assert latest["gamma_oi_change"] == pytest.approx(-6)
    assert latest["iv_change"] == pytest.approx(.04)


def test_public_quotes_never_classify_webull_prints():
    model = ContextOptions()
    raw = chain()
    model.snapshots("NDX", [raw[0]], AT)
    rows = public(chain(at=AT+1, shift=3))
    model.public_chain("NDX", rows, AT+1)
    for i in (0, 1):
        code = raw[i]["symbol"]
        price = raw[i]["ask"] if i == 0 else rows[code].ask
        model.prints(code, [dict(time=round((AT+1.2+i*.1)*1000), price=price, volume=1)], AT+2)
    result = view(model, AT+2)["NDX"]
    assert result["sources"]["public"] == 10
    assert result["flow"]["buy"] == raw[0]["ask"]*100
    assert result["flow"]["unknown"] == rows[raw[1]["symbol"]].ask*100


def test_ndx_direct_cash_survives_short_misses_then_parity_must_revalidate():
    model = ContextOptions()
    for i in (0, 5, 10):
        at = AT+i
        model.public_chain("NDX", public(chain(at=at)), at)
        result = view(model, at, spots={"NDX": Quote(26502, at)})["NDX"]
        assert result["spot_at"] == at and result["spot_source"] == "cash"
        assert result["basis"] == (98 if i == 10 else None)
        if i < 10:
            assert view(model, at+1)["NDX"]["spot"] is None
    assert result["walls"][0]["price"] == 26603
    model.public_chain("NDX", public(chain(at=at+8)), at+8)
    held = view(model, at+8, spots={"NDX": Quote(26502, at)})["NDX"]
    assert held["spot"] is held["spot_at"] is held["net"] is None
    assert held["basis"] == 98 and held["basis_at"] == at and held["basis_expires"] == at+12
    for delay in (12, 13, 14):
        model.public_chain("NDX", public(chain(at=at+delay)), at+delay)
        result = view(model, at+delay)["NDX"]
        assert result["spot_source"] == "parity" and result["spot_at"] == at+delay
        assert result["basis"] == (100 if delay == 14 else None)


def test_public_parity_must_synchronize_all_four_quote_sides():
    model = ContextOptions()
    rows = {k: replace(r, ask_at=AT+2) for k, r in public(chain("SPXW", center=6000)).items()}
    assert model.public_chain("SPX", rows, AT+2) == 10
    assert view(model, AT+2)["SPX"]["spot"] is None
    result = view(model, AT+2, spots={"SPX": Quote(6002, AT+1)})["SPX"]
    assert result["spot"] == 6002 and result["spot_at"] == AT+1 and result["spot_source"] == "cash"


def test_vix_gamma_is_two_sided_per_expiry_without_cash_scaling_or_projection():
    model = ContextOptions()
    full = chain("VIXW", center=20, interval=1, expiry="261230")
    full[0]["open_interest"] += 50
    sparse = chain("VIXW", center=20, interval=1, expiry="270106")[:4]
    one_sided = chain("VIX", center=20, interval=1, expiry="270120")
    for raw in one_sided[::2]:
        raw["gamma"] = "0"
    model.snapshots("VIX", full[::2], AT)
    assert model.public_chain("VIX", public(full+sparse+one_sided), AT) == 24
    result = view(model, spots={"VIX": Quote(20, AT)})["VIX"]
    assert result["sources"] == {"public": 19, "webull": 5}
    assert result["paired"] == 24
    assert [x["gamma_oi"] for x in result["expirations"]] == [pytest.approx(5), None, None]
    assert all(x["net"] is None for x in result["expirations"])
    assert result["spot"] is result["net"] is result["net_gamma_oi"] is result["flip"] is None
    assert not result["walls"] and not result["concentrations"] and result["basis"] is None


def test_public_storage_is_bounded_and_releases_expired_history(monkeypatch):
    monkeypatch.setattr("app.services.context_options.MAX_PUBLIC_CONTRACTS", 6)
    model = ContextOptions()
    for i in range(100):
        at = AT+i
        assert model.public_chain("NDX", public(chain(at=at)), at) == 6
        assert view(model, at)["NDX"]["contracts"] == 6
    series = model.series["NDX"]
    assert not series.quotes and len(series.public) == 6 and len(series.samples) <= 66
    assert view(model, at+91)["NDX"]["status"] == "unavailable"
    assert not series.public and not any(s.rows for s in series.samples)
