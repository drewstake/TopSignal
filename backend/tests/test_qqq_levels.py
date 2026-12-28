import asyncio
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
import json
import math
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.services import public_qqq as api, qqq_collector as feed
from app.services.nasdaq_gex_import import timestamp
from app.services.qqq_levels import (
    Basis, Option, Quote, calculate, expirations, mapped, opening_delay, parse_chain, session, spot_quote,
    trading, wall_window,
)

DAY = date(2026, 12, 16)
AT = timestamp("2026-12-16T15:30:01Z")
CONTRACT = "CON.F.US.MNQ.H27"
OWNER = "a"*64


def row(side="C", strike=630, oi=36, gamma="0.08", iv="0.35"):
    return dict(instrument=dict(symbol=f"QQQ261216{side}{strike*1000:08d}", type="OPTION"),
                outcome="SUCCESS", openInterest=oi, volume=123456, bid="0", ask="1.4",
                askTimestamp="2026-12-16T15:30:00Z", lastTimestamp="2026-12-15T20:00:00Z",
                optionDetails=dict(strikePrice=str(strike), greeks=dict(gamma=gamma, impliedVolatility=iv)))


def chain():
    return dict(baseSymbol="QQQ", calls=[row(), row("C", 650, 400, ".002")],
                puts=[row("P", 630, 24, ".09"), row("P", 620, 60, ".04")])


def data():
    return {DAY: parse_chain(chain(), DAY)}


def snap():
    value = feed.build([DAY], data(), Quote(630, AT-1), CONTRACT, Quote(26145, AT-2), 41.5, AT)
    return dict(value, available=AT+1, duration=6)


def test_terminal_chain_uses_exact_publication_and_isolates_custom_expiry():
    from app.services.terminal_options import qqq_inputs, qqq_detail

    collector = feed.Collector()
    collector.owner = OWNER
    other = DAY + timedelta(days=1)
    chains = data()
    chains[other] = ([Option(side, other, 645, 200, .02, .21, AT) for side in "CP"], Counter(C=1, P=1))
    value = feed.build(list(chains), chains, Quote(630, AT-1), CONTRACT, Quote(26145, AT-2),
                       41.5, AT, collector.intelligence)
    value.update(available=AT+1, duration=6)
    collector.publish(value, chains)

    def read(scope, owner=OWNER, contract=CONTRACT):
        return qqq_detail(*qqq_inputs(collector, owner, contract, scope, AT+2))

    original = list(collector.intelligence.prior)
    all_rows = read("all")
    for side in "CP":
        assert sum(r["exposure"] for r in all_rows["series"] if r["side"] == side) == pytest.approx(
            all_rows["snapshot"]["totals"][side])
    assert read("auto")["snapshot"]["expirations"] == [DAY.isoformat()]
    custom = read("next")
    assert custom["status"] == "live"
    assert custom["series"] == read(other.isoformat())["series"]
    assert custom["snapshot"]["expirations"] == [other.isoformat()]
    assert custom["series"][0]["price"] == mapped(645, 41.5)
    assert list(collector.intelligence.prior) == original
    assert read("2027-01-01")["snapshot"] is None
    assert "dates" not in read("next", owner="someone else")
    assert "series" not in read("all", contract="CON.F.US.MNQ.M27")
    collector.publish(value)
    assert "series" not in read("auto")
    assert read("next")["snapshot"] is None


def test_terminal_flags_expired_walls_and_reprices_the_remaining_expirations():
    from app.services.terminal_options import qqq_inputs, qqq_detail

    collector = feed.Collector()
    collector.owner = OWNER
    other = DAY + timedelta(days=1)
    chains = data()
    chains[other] = ([Option(side, other, 645, 200, .02, .21, AT) for side in "CP"], Counter(C=1, P=1))
    value = feed.build(list(chains), chains, Quote(630, AT-1), CONTRACT, Quote(26145, AT-2),
                       41.5, AT, collector.intelligence)
    value.update(available=AT+1, duration=6)
    collector.publish(value, chains)
    close = session(DAY)[1]

    def read(scope, now):
        return qqq_detail(*qqq_inputs(collector, OWNER, CONTRACT, scope, now))

    for scope in ("auto", "today", "all", "next"):
        assert "expired" not in read(scope, close-1)
    assert read("all", close-1)["snapshot"]["expirations"] == [DAY.isoformat(), other.isoformat()]
    # Same-day contracts are gone. Their record stays readable, with the reason.
    for scope in ("auto", "today", DAY.isoformat()):
        ended = read(scope, close)
        assert ended["status"] == "closed" and ended["expired"] and "expired" in ended["reason"]
        assert ended["snapshot"]["walls"] and ended["series"]
    # What is left of a wider filter matches a view of that expiration alone.
    rest, alone = read("all", close), read("next", close)
    assert rest["status"] == "closed" and rest["scope"] == "all" and "expired" not in rest
    assert rest["snapshot"]["walls"] == alone["snapshot"]["walls"]
    assert rest["series"] == alone["series"]
    assert {r["expiry"] for r in rest["series"]} == {other.isoformat()}
    # The recorded publication keeps every expiration it was priced on.
    assert collector.latest["all"]["scopes"]["all"]["expirations"] == [DAY.isoformat(), other.isoformat()]
    # A restart drops the chain, so a mixed summary cannot be separated.
    collector.publish(value)
    assert read("all", close)["expired"]
    assert "expired" not in read("all", close-1)


def test_terminal_route_uses_authenticated_scope_and_json_safe_values(monkeypatch):
    from app.nasdaq_gex_routes import terminal_chain
    from app.services.probabilistic_shadow import scope_hash

    collector = feed.Collector()
    collector.owner = scope_hash("owner")
    chains = data()
    value = feed.build([DAY], chains, Quote(630, AT-1), CONTRACT, Quote(26145, AT-2), 41.5, AT, collector.intelligence)
    collector.publish(dict(value, available=AT+1, duration=6), chains)
    monkeypatch.setattr(feed, "collector", collector)
    monkeypatch.setattr("app.nasdaq_gex_routes.time", lambda: AT+5)
    response = asyncio.run(terminal_chain(CONTRACT, "qqq", "auto", "owner"))
    assert "no-store" in response.headers["cache-control"]
    assert len(json.loads(response.body)["series"]) == 4
    other = asyncio.run(terminal_chain(CONTRACT, "qqq", "auto", "other"))
    assert "series" not in json.loads(other.body)


def test_aggregates_calls_puts_and_oi_independently():
    result = calculate(data(), [DAY], 630, 41.5, AT)
    assert result["totals"] == pytest.approx({
        "C": float((36*Decimal(".08")+400*Decimal(".002"))*630**2),
        "P": float((24*Decimal(".09")+60*Decimal(".04"))*630**2),
    })
    assert result["net"] == pytest.approx(-.88*630**2)
    assert [(w["side"], w["strike"], w["rank"]) for w in result["walls"]] == [
        ("C", 630, 1), ("C", 650, 2), ("P", 620, 1), ("P", 630, 2)]
    assert result["oi_peaks"]["C"] == {"strike": 650, "oi": 400, "price": 26975}
    assert result["walls"][0]["price"] == 26145
    assert result["flip"] is None  # incoherent IV/gamma


def test_sum_across_expirations_then_rank():
    other = DAY+timedelta(days=1)
    chains = data()
    chains[other] = ([Option("C", other, 650, 2000, .002, None, AT),
                      Option("P", other, 630, 10, .1, None, AT)], Counter(C=1, P=1))
    result = calculate(chains, [DAY, other], 630, 41.5, AT)
    wall = result["walls"][0]
    assert wall["strike"] == 650 and wall["oi"] == 2400
    assert wall["exposure"] == pytest.approx(4.8*630**2)
    assert wall["expirations"] == [DAY.isoformat(), other.isoformat()]
    assert result["flip"] is None


def test_flip_reprices_and_requires_a_credible_crossing():
    years = (session(DAY)[1]-900-AT)/(365*86400)
    width = .35*math.sqrt(years)
    def option(side, strike):
        d = math.log(630/strike)/width+width/2
        g = math.exp(-d*d/2)/(630*width*math.sqrt(2*math.pi))
        return Option(side, DAY, strike, 1000, g, .35, AT)
    def result(put):
        return calculate({DAY: ([option("C", 634), put], Counter(C=1, P=1))}, [DAY], 630, 41.5, AT)
    flip = result(option("P", 628))["flip"]
    assert flip["strike"] == pytest.approx(math.sqrt(634*628)*math.exp(-width**2/2), abs=.0002)
    assert result(option("P", 634))["flip"] is None


@pytest.mark.parametrize("bad", ["nan", "inf", -1, True, None, 1e50, ""])
def test_invalid_greeks_are_never_replaced_with_oi_or_volume(bad):
    raw = chain()
    raw["calls"].append(row("C", 631, 10000, bad))
    m = calculate({DAY: parse_chain(raw, DAY)}, [DAY], 630, 41.5, AT)
    assert m["coverage"]["missing_gamma"] == 1
    assert m["oi_peaks"]["C"]["oi"] == 10000
    assert m["walls"][0]["strike"] == 630


def test_adjustments_duplicates_malformed_and_undated_quotes():
    raw = chain()
    raw["puts"] += [dict(row("P", 627), multiplier=10), row("P", 650, -1),
                    row("P", 641, .5), dict(row("P", 624), askTimestamp="2026-12-16T15:00:00Z"),
                    dict(row("P", 639), outcome="FAILURE"), None]
    m = calculate({DAY: parse_chain(raw, DAY)}, [DAY], 630, 41.5, AT)
    assert m["coverage"]["invalid"] == 5 and m["coverage"]["stale"] == 1
    raw["calls"].append(row())
    with pytest.raises(ValueError):
        parse_chain(raw, DAY)
    with pytest.raises(ValueError):
        calculate(data(), [DAY], 630, 41.5, AT+30)
    with pytest.raises(ValueError):
        calculate(data(), [DAY], 630, 41.5, session(DAY)[1])


def test_selection_holiday_half_day_and_dst():
    dates = [DAY+timedelta(days=n) for n in (8, 7, 1, 0, -1, 1, 3, 9)]
    scopes = expirations(dates, AT)
    assert scopes["today"] == scopes["nearest"] == [DAY]
    assert scopes["week"] == [DAY, dates[2], dates[1]]
    assert scopes["all"] == scopes["week"]+[dates[0]]
    after = expirations(dates, session(DAY)[1])
    assert not after["today"] and after["nearest"] == [dates[2]]
    for clock in ("2026-12-25T15:30:00Z", "2026-12-24T18:15:00Z", "2027-03-26T15:30:00Z",
                  "2026-12-16T14:29:59Z", "2028-07-03T17:15:00Z", "2026-12-16T21:15:00Z"):
        assert not trading(timestamp(clock))
    assert trading(timestamp("2026-12-16T21:14:59Z"))
    assert trading(timestamp("2027-06-08T13:30:00Z"))


@pytest.mark.parametrize("early,regular", [
    ("2026-12-24T12:30:00Z", "2026-12-24T14:30:00Z"),
    ("2027-06-08T11:30:00Z", "2027-06-08T13:30:00Z"),
])
def test_etf_early_quotes_and_idle_poll_boundaries(early, regular):
    first, bell = timestamp(early), timestamp(regular)
    pause = bell-300
    assert not trading(first-.01)
    assert wall_window(first) == wall_window(pause-.01) == (first, pause)
    assert not trading(pause) and not trading(bell-.01)
    assert wall_window(bell)[0] == bell
    for start in (first, bell):
        assert opening_delay(start-2.25, 30) == 2.25
        assert opening_delay(start-120, 30, directory=True) == 0
        assert opening_delay(start-120, 30) == 30
        assert opening_delay(start, 30) == 0
    assert not trading(timestamp("2026-12-25T12:30:00Z"))
    assert not trading(timestamp("2026-12-26T12:30:00Z"))


def test_synchronized_midpoints_smoothing_and_rollover():
    raw = dict(instrument=api.INSTRUMENT, outcome="SUCCESS", bid="629.99", ask="630.01",
               bidTimestamp="2026-12-16T15:30:00Z", askTimestamp="2026-12-16T15:30:01Z")
    spot = spot_quote(raw, AT)
    basis = Basis()
    assert basis.update(CONTRACT, spot, Quote(26145, AT), AT) == 41.5
    assert basis.update(CONTRACT, spot, Quote(26146, AT), AT) == 41.5
    assert mapped(630.11, 41.5) == 26149.5
    with pytest.raises(ValueError):
        basis.update(CONTRACT, spot, Quote(26145, AT-5), AT)
    with pytest.raises(ValueError):
        spot_quote(raw, AT+60)
    with pytest.raises(ValueError):
        spot_quote(dict(raw, ask="629"), AT)
    assert basis.update("CON.F.US.MNQ.M27", spot, Quote(26200, AT), AT) == 26200/630


def test_recorder_contract_capture_and_credential_scope(tmp_path, monkeypatch):
    status = tmp_path/"depth-recorder/status.json"
    health = tmp_path/"depth-recordings-v1/recording-health.json"
    status.parent.mkdir()
    health.parent.mkdir()
    common = dict(state="recording", at="2026-12-16T15:30:00Z", pid=42, started_at="start",
                  connection_started_at="2026-12-16T14:30:00Z")
    health.write_text(json.dumps(dict(common, owner_hash=OWNER)))
    sample = dict(received_at=common["at"], provider_age_ms=dict(bid=250, ask=300), best_bid=26144.75,
                  best_ask=26145.25, quality_flags=[], source_capture_id="one")
    def save():
        status.write_text(json.dumps(dict(common, data_live=False, contract_id=CONTRACT,
            recording=dict(run_id="one", contract_totals=dict(latest=sample)))))
    save()
    assert feed.recorder(status, tmp_path, OWNER, AT) == (CONTRACT, Quote(26145, AT-1.3))
    for user, now in (("b"*64, AT), (OWNER, AT+10)):
        with pytest.raises(ValueError):
            feed.recorder(status, tmp_path, user, now)
    sample["source_capture_id"] = "two"
    save()
    with pytest.raises(ValueError):
        feed.recorder(status, tmp_path, OWNER, AT)
    key = Fernet.generate_key()
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", key.decode())
    (tmp_path/"public-qqq.fernet").write_bytes(Fernet(key).encrypt(json.dumps(
        dict(purpose="public-qqq-v1", owner=OWNER, secret="fixture")).encode()))
    assert feed.credential(status) == (OWNER, "fixture")


def test_closed_retention_isolation_and_receipt_cutoff(tmp_path, monkeypatch):
    c = feed.Collector()
    c.owner = OWNER
    c.publish(snap())
    def view(t, owner=OWNER, contract=CONTRACT):
        return c.view(owner, contract, "auto", t)
    assert view(AT+2)["status"] == "live"
    assert view(AT+2, contract="CON.F.US.NQ.H27")["scope"] == "today"
    assert not view(AT+2, owner="b"*64)["snapshot"]
    assert not view(AT+2, contract="CON.F.US.MNQ.Z26")["snapshot"]
    assert view(AT+21)["status"] == "stale"
    c.problem = "Public rate limit"
    assert view(AT+2)["status"] == "stale"
    closed = view(AT+8*3600)
    assert closed["status"] == "closed" and closed["snapshot"]["available"] == AT+1
    path = tmp_path/"levels.sqlite3"
    monkeypatch.setattr(feed.shutil, "disk_usage", lambda p: SimpleNamespace(free=12*1024**3))
    feed.archive(path, snap())
    assert feed.as_of(path, AT) is None
    assert feed.as_of(path, AT+1) == snap()
    monkeypatch.setattr(feed.shutil, "disk_usage", lambda p: SimpleNamespace(free=1))
    with pytest.raises(OSError):
        feed.archive(path, snap())


def test_market_data_calls_only_shared_refresh_token_renewal_and_backoff(monkeypatch):
    monkeypatch.setattr(api, "trading", lambda t: True)
    monkeypatch.setattr(api.time, "time", lambda: AT)
    requests = []
    def fetch(path, body, token):
        requests.append(path)
        if path == api.TOKEN:
            assert token is None
            return {"accessToken": "fixture"}
        if path == api.ACCOUNTS:
            return {"accounts": [{"accountId":"test", "accountType":"BROKERAGE"}]}
        if path.endswith("/option-expirations"):
            return dict(baseSymbol="QQQ", expirations=[DAY.isoformat()])
        if path.endswith("/option-chain"):
            return chain()
        assert path.endswith("/quotes") and body["instruments"] == [api.INSTRUMENT]
        return {"quotes":[dict(instrument=api.INSTRUMENT, outcome="SUCCESS", bid=629.99, ask=630.01,
            bidTimestamp="2026-12-16T15:30:00Z", askTimestamp="2026-12-16T15:30:01Z")]}
    async def exercise():
        client = api.PublicQQQ("fixture", fetch)
        days = await client.active()
        chains, quote = await client.chains(days), await client.spot()
        assert days == [DAY] and chains == data() and quote.price == 630
        await client.connect()
        assert requests.count(api.TOKEN) == 1
        client.renew = 0
        await client.connect()
        assert requests.count(api.TOKEN) == 2
        def limit(*args):
            raise api.FeedError("Public rate limit", api.retry_delay("25"))
        client.fetch = limit
        with pytest.raises(api.FeedError) as err:
            await client.chains(days)
        assert err.value.retry == 25
    asyncio.run(exercise())


def test_one_missing_expiration_does_not_replace_complete_levels():
    c = feed.Collector()
    c.owner = OWNER
    c.publish(snap())
    partial = feed.build([DAY, DAY+timedelta(days=2)], data(), Quote(630, AT-1), CONTRACT,
                         Quote(26145, AT), 41.5, AT)
    assert set(partial["scopes"]) == {"today", "nearest"}
    c.publish(dict(partial, available=AT+2))
    assert c.view(OWNER, CONTRACT, "all", AT+3)["status"] == "stale"
    assert c.view(OWNER, CONTRACT, "today", AT+3)["status"] == "live"


def test_restart_after_partial_sweep_restores_each_close_without_crossing_roll(tmp_path, monkeypatch):
    monkeypatch.setattr(feed.shutil, "disk_usage", lambda p: SimpleNamespace(free=12*1024**3))
    path = tmp_path/"levels.sqlite3"
    feed.archive(path, snap())
    late = snap()
    late["available"] += 10
    late["scopes"].pop("all")
    feed.archive(path, late)
    def restore():
        c = feed.Collector()
        c.owner = OWNER
        for prior in feed.last_observations(path, AT+86400):
            c.publish(prior)
        return c
    c = restore()
    close = session(DAY)[1]
    assert c.view(OWNER, CONTRACT, "all", close)["snapshot"]["available"] == AT+1
    assert c.view(OWNER, CONTRACT, "auto", close)["snapshot"]["available"] == AT+11
    assert feed.as_of(path, AT+5) == snap()
    feed.archive(path, dict(late, available=AT+21, contract="CON.F.US.MNQ.M27"))
    assert "all" not in restore().latest


def test_auth_and_network_failures_are_sanitized(monkeypatch):
    class Transport:
        def request(self, method, url, **kwargs):
            assert kwargs["allow_redirects"] is False
            raise api.requests.ConnectionError("sensitive-provider-message")
    monkeypatch.setattr(api._local, "http", Transport(), raising=False)
    with pytest.raises(api.FeedError, match="^Public connection interrupted$"):
        api._fetch(api.TOKEN, {}, None)

    monkeypatch.setattr(api, "trading", lambda t: True)
    def denied(*args):
        raise api.AccessError("Public access unavailable")
    client = api.PublicQQQ("fixture", denied)
    client.path = "userapigateway/marketdata/test/"
    client.renew = float("inf")
    with pytest.raises(api.AccessError):
        asyncio.run(client.spot())
    assert client.renew == 0


def test_collector_runs_without_browser_and_does_not_contact_provider_when_closed(monkeypatch, tmp_path):
    c = feed.Collector()
    calls = []
    monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", str(tmp_path/"status.json"))
    monkeypatch.setattr(feed, "credential", lambda _: (OWNER, "fixture"))
    monkeypatch.setattr(feed, "cache_root", lambda: tmp_path)
    monkeypatch.setattr(feed, "trading", lambda _: bool(calls))

    async def wait(delay):
        if calls:
            raise asyncio.CancelledError
        calls.append(("closed", delay))

    async def cycle(client, status, root, path):
        calls.append(("open", root))
        c.publish(snap())

    monkeypatch.setattr(c, "cycle", cycle)
    monkeypatch.setattr(feed.asyncio, "sleep", wait)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(c.run())
    assert calls == [("closed", 5), ("open", tmp_path)]
    assert c.view(OWNER, CONTRACT, "auto", AT+2)["status"] == "live"


def test_display_counts_near_spot_by_side_without_changing_the_registered_publication():
    from app.services.terminal_options import qqq_detail, qqq_inputs
    from copy import deepcopy
    collector = feed.Collector()
    collector.owner = OWNER
    rows = [Option(side, DAY, 630+i*.25, 200, .02 if i == 0 else None, .21, AT)
            for side in "CP" for i in range(-40, 41)]
    chains = {DAY: (rows, Counter(C=81, P=81))}
    value = feed.build([DAY], chains, Quote(630, AT-1), CONTRACT, Quote(26145, AT-2),
                       41.5, AT, collector.intelligence)
    value.update(available=AT+1, duration=6)
    collector.publish(value, chains)
    original = deepcopy(value)
    display = qqq_detail(*qqq_inputs(collector, OWNER, CONTRACT, "auto", AT+2))
    assert display["near_spot"] == {side: {"expected": 81, "used": 1} for side in "CP"}
    assert len(display["series"]) == 2
    assert value == original and "near_spot" not in value


def test_terminal_projection_matches_detail_and_reuses_only_current_publication(monkeypatch):
    from app.services import terminal_options as terminal
    collector = feed.Collector()
    collector.owner = OWNER
    chains = data()
    value = feed.build([DAY], chains, Quote(630, AT-1), CONTRACT, Quote(26145, AT-2), 41.5, AT,
                       collector.intelligence)
    collector.publish(dict(value, available=AT+1, duration=6), chains)
    def read(detail=True, known=None, now=AT+2):
        inputs = terminal.qqq_inputs(collector, OWNER, CONTRACT, "auto", now)
        return terminal.terminal_qqq(*inputs, contract=CONTRACT, scope="auto", detail=detail, known=known)
    full = read()
    compact = read(False, full["publication"])
    assert "series" not in compact and "overlay" not in full
    assert compact["snapshot"] == full["snapshot"]
    assert compact["overlay"] == [tuple(r[k] for k in ("side","price","strike","expiry","oi","exposure"))
                                  for r in full["series"]]
    assert not read(True, full["publication"], AT+25).get("unchanged")
    monkeypatch.setattr(terminal, "join_series", lambda *a, **kw: pytest.fail("rebuilt detail"))
    assert read(True, full["publication"], AT+3)["unchanged"]
    assert read(False, compact["publication"], AT+3)["unchanged"]
