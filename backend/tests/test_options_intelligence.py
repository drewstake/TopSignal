import asyncio
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import math
import sqlite3
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.services import public_qqq, qqq_collector as feed, qqq_history as history, webull_qqq as webull
from app.services.imbalance_study import open_store
from app.services.nasdaq_gex_model import premium
from app.services.qqq_intelligence import Intelligence, flow, greeks, model
from app.services.qqq_levels import Option, Quote, YEAR, parse_chain, session
from test_qqq_levels import AT, CONTRACT, DAY, OWNER, chain, snap
from tools import options_study as study


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(history.shutil, "disk_usage", lambda path: SimpleNamespace(free=12*1024**3))
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("TOPSIGNAL_TOPBOT_AUDIT_DIR", raising=False)
    return history.location(tmp_path, OWNER)


def option(side="C", strike=630, oi=200, spot=630, iv=.3, at=AT):
    delta, gamma, _, _ = greeks(spot, strike, iv, session(DAY)[1]-900-at, side == "C")
    return Option(side, DAY, strike, oi, float(gamma), iv, at, float(delta), 101, 1.5, at, 1.4, 1.5, at, at)


@pytest.mark.parametrize("side", ["C", "P"])
def test_greeks_against_price_and_delta_finite_differences(side):
    s, k, iv, seconds = 631, 630, .3, 12500
    def value(x=s, v=iv, t=seconds):
        return premium(x, k, t/YEAR, v, side)
    def delta(v=iv, t=seconds):
        return (value(s+.001, v, t)-value(s-.001, v, t))/.002
    d, g, vanna, charm = greeks(s, k, iv, seconds, side == "C")
    assert d == pytest.approx(delta(), rel=1e-5)
    assert g == pytest.approx((value(s+.01)+value(s-.01)-2*value())/.0001, rel=1e-5)
    assert vanna == pytest.approx((delta(iv+.0001)-delta(iv-.0001))*.01/.0002, rel=.0001)
    assert charm == pytest.approx((delta(t=seconds-2)-delta(t=seconds+2))*86400/4, rel=.0001)


def test_validation_coverage_expected_move_skew_and_bad_provider():
    rows = [option(), option("P"), option(strike=633), option("P", 626, iv=.36)]
    check = model(rows, 630, sum(r.gamma*r.oi*630**2 for r in rows), AT, DAY)
    assert check["coverage"] == pytest.approx(1.)
    assert check["gamma_error"] < .0001 and check["delta_mae"] < .0001
    assert check["options_close"]["gamma_error"] > check["gamma_error"]
    assert check["skew"] == pytest.approx(.06)
    assert check["move"] == pytest.approx(630*.3*math.sqrt((session(DAY)[1]-900-AT)/YEAR))
    rows[0] = replace(rows[0], gamma=3., delta=None)
    check = model(rows, 630, 1e9, AT, DAY)
    assert check["gamma_error"] > .8 and check["delta_checked"] == 3
    assert model(rows, 630, 1e9, session(DAY)[1]-899, DAY) == {"checked": 0, "coverage": 0.}


@pytest.mark.parametrize("day, hour_utc", [(DAY, 21), (DAY.replace(day=24), 18)])
def test_options_close_comparison_archives_same_series_without_relaxing_checks(cache, day, hour_utc):
    equity = datetime(2026, 12, day.day, hour_utc, tzinfo=timezone.utc).timestamp()
    at = equity-300
    rows = []
    for side in ("C", "P"):
        d, g, _, _ = greeks(630, 630, .3, 1200, side == "C")
        rows.append(replace(option(side, at=at), day=day, gamma=float(g),
                            delta=float(d) if side == "C" else None))
    data = feed.build([day], {day:(rows, Counter(C=1, P=1))}, Quote(630, at), CONTRACT,
                      Quote(26145, at), 41.5, at, Intelligence())
    result = data["scopes"]["today"]
    check = result["model_check"]
    assert check["checked"] == 2 and check["delta_checked"] == 1
    assert check["options_close"] == pytest.approx(dict(gamma_error=0., delta_mae=0.))
    assert check["gamma_error"] > .9 and check["delta_mae"] > 0
    assert check["move"] == pytest.approx(630*.3*math.sqrt(300/YEAR))
    assert result["confidence"] == "low" and result["regime"] == "uncertain" and result["flip"] is None
    feed.archive(cache, dict(data, available=at+1, duration=5))
    assert feed.as_of(cache, at+1)["scopes"]["today"]["model_check"] == check
    assert model(rows, 630, 1e9, equity, day) == {"checked": 0, "coverage": 0.}


def test_close_checks_do_not_fill_missing_provider_inputs():
    rows = [replace(option(), gamma=0., delta=None), replace(option("P"), iv=None)]
    check = model(rows, 630, 1e9, AT, DAY)
    assert check["checked"] == 1 and check["delta_checked"] == 0
    assert check["gamma_error"] is None and check["delta_mae"] is None
    assert check["options_close"] == dict(gamma_error=None, delta_mae=None)


def test_missing_volume_crossed_quotes_and_no_open_interest_proxy():
    payload = chain()
    payload["calls"][0].update(volume=-1)
    payload["puts"][0].update(bid="2", bidTimestamp="2026-12-16T15:30:00Z")
    rows, count = parse_chain(payload, DAY)
    assert count["invalid"] == 1 and rows[0].volume is None
    row = replace(option(), oi=0, volume=400)
    stats = flow([row], {}, 630, AT, 0)
    assert stats["leaders"][0]["ratio"] is None and stats["contracts"] is None
    assert stats["unusual"] == 0 and stats["signed_gamma"] is None


def test_flow_new_trade_clock_signing_corrections_and_explicit_unknowns():
    old = {(DAY, "C", 630): option(at=AT-10)}
    row = replace(option(), volume=501)
    stats = flow([row], old, 630, AT, AT-10)
    assert stats["contracts"] == stats["buys"] == 400
    assert stats["premium"] == 60000 and stats["unusual"] == 1
    assert stats["signed_gamma"] == pytest.approx(row.gamma*400*630**2)
    sell = flow([replace(row,last=1.4)], old, 630, AT, AT-10)
    assert sell["sells"] == 400 and sell["signed_gamma"] == -stats["signed_gamma"]
    assert flow([replace(row,bid_at=AT+1)], old, 630, AT, AT-10)["buys"] is None
    assert flow([replace(row,traded=AT-10)], old, 630, AT, AT-10)["premium"] is None
    reset = flow([replace(row,volume=2)], old, 630, AT, AT-10)
    assert reset["resets"] == 1 and reset["contracts"] is None


def test_dynamics_expiry_scope_roll_and_decomposition(cache):
    tracker = Intelligence()
    def sample(offset, contract=CONTRACT):
        clock, spot = AT+offset, 630+offset*.0001
        rows = [replace(option(right, k, 500 if offset and k == 631 else 200, spot, .3+offset*.00001, clock),
                        volume=200+offset) for k in (630, 631) for right in ("C", "P")]
        rows[0] = replace(rows[0], oi=500 if not offset else 300)
        return feed.build([DAY], {DAY:(rows,Counter(C=2,P=2))}, Quote(spot,clock), contract,
                          Quote(26145,clock), 41.5, clock, tracker)
    before = sample(0)["scopes"]["today"]
    prior = before
    for i in range(10,901,10):
        data = sample(i)
        result = data["scopes"]["today"]
        parts = result["attribution"]
        assert sum(parts[k] for k in ("price","volatility","time","reported_oi","residual")) == pytest.approx(
            result["net"]-prior["net"])
        if i == 10:
            assert all(parts[k] for k in ("price","volatility","time","reported_oi"))
        prior = result
    assert [t["minutes"] for t in result["trends"]] == [1,5,15]
    assert result["trends"][-1]["C"]["shift"] == 1
    assert result["trends"][-1]["signed_contracts"] == 3600
    assert result["zero"]["share"] == pytest.approx(1.)
    assert result["clusters"][0]["share"] == pytest.approx(1.)
    assert result["confidence"] == "high"
    assert "leaders" not in result["flow"] and "last" not in json.dumps(result)
    feed.archive(cache, dict(data,available=AT+901,duration=5))
    reset = sample(910, "CON.F.US.MNQ.M27")["scopes"]["today"]
    assert reset["flow"]["contracts"] is None and not reset["trends"] and reset["attribution"] is None


def test_history_excludes_future_partial_wrong_owner_roll_legacy_and_stale(cache):
    feed.archive(cache, dict(snap(), model="qqq-public-gamma-ratio-v1"))
    with closing(history.readonly(cache)) as db:
        assert not history.context(db, CONTRACT, AT+.999)
        assert history.context(db, "CON.F.US.ENQ.H27", AT+1)["net"] == snap()["scopes"]["today"]["net"]
        assert not history.context(db, "CON.F.US.MNQ.Z26", AT+2)
        assert not history.context(db, CONTRACT, AT+18)
        partial = snap()
        partial["scopes"].pop("today")
        feed.archive(cache, dict(partial, available=AT+3))
        assert not history.context(db, CONTRACT, AT+4)
        assert history.context(db, CONTRACT, AT+1)
    assert not history.lookup("wrong", CONTRACT, AT+1)


def test_observer_tail_is_idempotent_no_backdating_and_realized_link(cache,tmp_path):
    feed.archive(cache, snap())
    audit = tmp_path/"topbot-audit"/OWNER/"actions.sqlite3"
    audit.parent.mkdir(parents=True)
    def clock(offset):
        return datetime.fromtimestamp(AT+offset, timezone.utc).isoformat()
    with closing(sqlite3.connect(audit)) as db, db:
        db.execute("CREATE TABLE events(seq INTEGER PRIMARY KEY, account, kind, at, payload)")
        for kind, payload in [
            ("evaluation_result",dict(action="HOLD")),
            ("evaluation_result",dict(action="BUY",depth={"checked_at":clock(0)})),
            ("entry_fill_verified",dict(fill_at=clock(1),entry_id=42,side="BUY")),
            ("exit_fill_verified",dict(exit_at=clock(2),entry_id=42,net_pnl_usd=17)),
            ("evaluation_result",dict(action="SELL",depth={"checked_at":clock(19)})),
        ]:
            db.execute("INSERT INTO events(account,kind,at,payload) VALUES(7,?,?,?)",
                       (kind,clock(20),json.dumps(dict(payload,contract_id=CONTRACT))))
    for _ in range(2):
        assert history.observe(tmp_path, OWNER, AT+30)
    with closing(history.readonly(cache)) as db:
        assert db.execute("SELECT kind,available FROM observations ORDER BY seq").fetchall() == [
            ("signal", None), ("entry", AT+1), ("exit", AT+1), ("signal", None)]
        result = study.outcomes(db, 7, AT, AT+30)
        assert result["entry"]["linked"] == 1
        assert list(result["realized_by_entry_regime"].values()) == [dict(n=1, net_usd=17.)]
        assert study.outcomes(db, 8, AT, AT+30)["realized_by_entry_regime"] == {}


def test_dom_no_future_or_overlap_and_sealed_holdout(cache,tmp_path):
    data = snap()
    feed.archive(cache, data)
    price = data["scopes"]["today"]["walls"][0]["price"]
    path = tmp_path/"imbalance-study-v1"/OWNER/"7"/"study.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(open_store(path)) as db, db:
        for i in range(3):
            db.execute("INSERT INTO anchors(source,contract,rule,at,side,bid,ask) VALUES('Worker',?,'0.1/30',?,-1,?,?)",
                       (CONTRACT, AT+i, price-1.25, price-1))
            for h, points in [(30,2), (120,8)]:
                db.execute("INSERT INTO marks VALUES(?,?,?,?,NULL)", (i+1,h,price+points,price+points+.25))
    assert history.observe(tmp_path, OWNER, AT+200)
    r = study.run(tmp_path, OWNER, 7, AT+200)
    assert "out_of_sample" not in r
    sample = r["exploratory"]["Worker"]
    assert sample["matched"] == sample["near_ahead"] == 1
    assert sample["dom_mean_usd"] == 16.78
    assert sample["skip_near_wall"]["mean_usd"] == 0.
    assert sample["early_exit_near_wall"]["incremental_usd"] == -12.
    assert sample["exclusions"] == {"overlap":1,"missing_context_or_book":1}
    assert sample["wall_reactions"] == {"breakout":1}
    assert r["exploratory"]["observations"]["Worker"] == dict(events=3,linked=2)
    assert not study.run(tmp_path, OWNER, 7, study.END)["out_of_sample"]["Worker"]["matched"]


@pytest.mark.parametrize("code,attempts", [(sqlite3.SQLITE_BUSY, 2), (sqlite3.SQLITE_LOCKED, 2),
                                            (sqlite3.SQLITE_FULL, 1)])
def test_archive_lock_retry_is_bounded_and_uses_first_publication(cache, monkeypatch, code, attempts):
    calls = []
    insert = feed._insert
    def write(path, data, blob):
        calls.append((data["available"], blob))
        if len(calls) == 1:
            error = sqlite3.OperationalError()
            error.sqlite_errorcode = code
            raise error
        return insert(path, data, blob)
    monkeypatch.setattr(feed, "_insert", write)
    data = snap()
    if attempts == 2:
        feed.archive(cache, data)
        assert calls[0] == calls[1]
        assert feed.as_of(cache, data["available"]) == data
        assert feed.as_of(cache, data["available"]-.01) is None
    else:
        with pytest.raises(sqlite3.OperationalError):
            feed.archive(cache, data)
    assert len(calls) == attempts


def test_webull_read_only_owner_clock_identity_and_no_secret_leak(monkeypatch,tmp_path):
    key = Fernet.generate_key()
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY",key.decode())
    path = tmp_path/"webull-qqq.fernet"
    cfg = dict(purpose="webull-qqq-v1",owner=OWNER,app_key="key",app_secret="fixture",access_token="token")
    path.write_bytes(Fernet(key).encrypt(json.dumps(cfg).encode()))
    sample = webull.sample([option()],630)
    name = next(iter(sample))
    row = dict(symbol=name, gamma=str(option().gamma), quote_time=AT*1000, bid="1.4", ask="1.5", open_interest="200")
    assert webull.compare(sample,[row],AT+20)["matched"] == 0
    assert webull.compare(sample,[dict(row, quote_time=(AT-4)*1000)],AT)["matched"] == 0
    with pytest.raises(ValueError):
        webull.compare(sample,[dict(row,symbol="different")],AT)
    class Reply:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def json(self): return [row]
    calls = []
    def get(self,url,**kwargs):
        calls.append(url)
        assert url == "https://api.webull.com/market-data/options/snapshots/list"
        assert not self.trust_env and kwargs["allow_redirects"] is False
        assert kwargs["params"] == {"category":"US_OPTION","symbols":name}
        assert kwargs["headers"]["x-signature-algorithm"] == "HMAC-SHA256"
        assert "fixture" not in str(kwargs)
        return Reply()
    monkeypatch.setattr(webull.requests.Session,"get",get)
    monkeypatch.setattr(webull.time,"time",lambda: AT)
    with pytest.raises(ValueError):
        webull.fetch(path, "b"*64,sample)
    result, delay = webull.fetch(path,OWNER,sample)
    assert len(calls) == 1 and not delay and result["matched"] == 1
    assert result["oi_match"] == 1 and result["gamma_gap"] == result["mid_gap"] == 0


def test_webull_uses_identical_pairs_for_age_and_preserves_unmatched_coverage():
    calls = [option(strike=630+i) for i in range(5)]
    public = webull.sample(calls, 630)
    ids = list(public)
    quotes = [dict(symbol=name, quote_time=None if age is None else (AT-age)*1000, bid=1.4, ask=1.5)
              for name, age in zip(ids, [0, 14, None, 20])]
    public[ids[4]] = replace(calls[4], quoted=AT+1)
    result = webull.compare(public, quotes, AT+1)
    assert (result["requested"], result["returned"], result["fresh"], result["public_fresh"]) == (5, 4, 2, 5)
    assert result["matched"] == result["mid_pairs"] == 1
    assert result["age"] == result["public_age"] == 1
    public[ids[0]] = replace(calls[0], quoted=AT-5)
    result = webull.compare(public, quotes, AT+1)
    assert result["age"] is result["public_age"] is None
    assert result["fresh"] == 2 and result["matched"] == 0


def test_webull_separates_http_success_from_quote_and_clock_matches(monkeypatch, tmp_path):
    path = tmp_path/"depth"/"status"
    (tmp_path/"webull-qqq.fernet").touch()
    monkeypatch.setattr(webull, "trading", lambda _: True)
    adapter = webull.Comparison()
    async def exercise():
        async def complete(delay):
            raise asyncio.CancelledError()
        monkeypatch.setattr(webull.asyncio, "sleep", complete)
        for response, counts in [({"status": "matched", "returned": 1}, (1,1,1)),
                                 ({"status": "no synchronized quotes", "returned": 0}, (2,2,1)),
                                 ({"status": "rate limited"}, (3,2,1))]:
            monkeypatch.setattr(webull, "fetch", lambda *args: (response, 0))
            adapter.submit(webull.time.time(), [option()], 630, 88)
            with pytest.raises(asyncio.CancelledError):
                await adapter.run(path, OWNER)
            assert (adapter.attempts, adapter.responses, adapter.success) == counts
            assert adapter.latest["public_ms"] == 88
    asyncio.run(exercise())


def test_partial_transport_repair_keeps_rate_pacer(monkeypatch):
    from datetime import timedelta
    other = DAY+timedelta(days=1)
    attempts = []
    def fetch(path, payload, token):
        attempts.append(payload["expirationDate"])
        if len(attempts) == 1:
            raise public_qqq.FeedError("Public data unavailable")
        data = chain()
        if payload["expirationDate"] == other.isoformat():
            data = json.loads(json.dumps(data).replace("QQQ261216","QQQ261217"))
        return data
    monkeypatch.setattr(public_qqq,"trading",lambda _: True)
    client = public_qqq.PublicQQQ("fixture",fetch)
    client.path,client.renew = "example/",float("inf")
    chains = asyncio.run(client.chains([DAY,other]))
    assert set(chains) == {DAY,other} and client.repairs == 1 and len(attempts) == 3
    assert client.front_ms is not None and client.front_ms >= 0
    assert math.ceil(1/public_qqq.SPACING) < 10


@pytest.mark.parametrize("period", [5., 5.06, 5.12])
def test_pair_schedule_tracks_recorder_without_bursts(period):
    for phase in range(50):
        elapsed = phase/10
        for cycle in range(25):
            age = elapsed % period
            wait, adjustment = feed.pair_schedule(age, 31)
            assert .1 <= wait < 7.5
            assert -.5 <= adjustment <= .5
            assert (age+wait) % 5 == pytest.approx(.55)
            # Even at 120 ms drift per recorder tick the two requests
            # converge within one second of each other after startup.
            if cycle >= 12:
                assert abs(wait-30*public_qqq.SPACING) < 1
            elapsed += feed.INTERVAL + adjustment


def test_failed_sweep_does_not_shorten_retry_after(monkeypatch):
    collector = feed.Collector()
    monkeypatch.setattr(feed, "trading", lambda _: True)
    async def cycle(*args):
        collector.phase_adjustment = -.5
        raise public_qqq.FeedError("Public rate limit", 17)
    async def wait(delay):
        assert delay >= 17
        raise asyncio.CancelledError
    monkeypatch.setattr(collector, "cycle", cycle)
    monkeypatch.setattr(feed.asyncio, "sleep", wait)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(collector.collect(None, None, None, None))


@pytest.mark.parametrize("call,put,regime", [(300,100,"pinning"),(100,300,"breakout"),(100,100,"balanced")])
def test_regimes_live_leaders_and_display_independent_history(cache,call,put,regime):
    c = feed.Collector()
    c.owner = OWNER
    rows = [option(oi=call),option("P",oi=put)]
    data = feed.build([DAY], {DAY:(rows,Counter(C=1,P=1))}, Quote(630,AT), CONTRACT,
                      Quote(26145,AT), 41.5, AT, c.intelligence)
    data.update(available=AT+1,duration=4.5)
    c.publish(data)
    feed.archive(cache,data)
    view = c.view(OWNER, "CON.F.US.ENQ.H27", "auto", AT+2)
    assert view["snapshot"]["regime"] == regime and len(view["snapshot"]["flow"]["leaders"]) == 2
    assert "leaders" not in json.dumps(feed.as_of(cache,AT+2))
    assert view["webull"]["status"] == "disabled"
    json.dumps(view, allow_nan=False)
    # Simulate a reader during the next threaded calculation. The current
    # strike table must neither disappear nor show an unpublished observation.
    c.intelligence.leaders[(DAY,)] = (AT+10, [{"volume": 999}])
    assert c.view(OWNER, CONTRACT, "auto", AT+10)["snapshot"]["flow"] == view["snapshot"]["flow"]


def test_wall_reaction_freezes_at_approach_and_censors_gaps(cache):
    def write(second, price):
        data = snap()
        data.update(available=AT+second+1,valued=AT+second,qqq_at=AT+second,future_at=AT+second,future=price)
        for scope in data["scopes"].values():
            scope["oldest"] = AT+second
            if second >= 10:
                scope["walls"][0]["price"] = 27000
        feed.archive(cache,data)
    write(0,26135)
    write(10,26144)
    write(20,26146)
    for second in range(30,141,10):
        write(second,26138)
    with closing(history.readonly(cache)) as db:
        assert study.wall_study(db,AT,AT+130) == {"immature":1}
        assert study.wall_study(db,AT,AT+150) == {"rejection":1}
        assert not study.wall_study(db,AT+1.0001,AT+150)


def test_held_out_aggregation_never_claims_edge_from_small_sample():
    rows = [(str(i//4), i%2 == 0, 1., 0. if i%2 == 0 else 1., 1., "near", "balanced") for i in range(100)]
    assert study.report(rows[:4],{},True)["evidence"] == "insufficient"
    summary = study.report(rows,{},True)
    assert summary["evidence"] == "holdout"
    assert summary["skip_near_wall"]["session_bootstrap_95"] == [-.5,-.5]


def test_consumer_cutoffs_leave_registered_study_unchanged(cache):
    feed.archive(cache, snap())
    with closing(history.readonly(cache)) as db:
        original = history.context(db, CONTRACT, AT+1)
        assert original and not history.context(db, CONTRACT, AT+3, consumer="committed")
        history.record_availability(cache, "levels", AT+1, AT+1.5, AT+2, AT+2.5)
        assert not history.context(db, CONTRACT, AT+1.49, consumer="display")
        assert history.context(db, CONTRACT, AT+1.5, consumer="display")["available"] == AT+1.5
        assert not history.context(db, CONTRACT, AT+2.49, consumer="committed")
        assert history.context(db, CONTRACT, AT+2.5, consumer="committed")["committed"] == AT+2
        assert history.context(db, CONTRACT, AT+1) == original
        assert feed.as_of(cache, AT+1) == snap()


def test_collector_records_actual_commit_before_consumer_without_mutating_snapshot(cache, monkeypatch):
    monkeypatch.setattr(feed.time, "time", lambda: AT+2)
    collector = feed.Collector()
    asyncio.run(collector.publish_and_archive(cache, snap(), None))
    assert collector.committed == snap()
    with closing(history.readonly(cache)) as db:
        assert history.context(db, CONTRACT, AT+2, consumer="committed")["eligible"] == AT+2
    def offline(*args):
        raise sqlite3.OperationalError("clock sink offline")

    monkeypatch.setattr(feed, "record_availability", offline)
    later = dict(snap(), available=AT+3)
    asyncio.run(collector.publish_and_archive(cache, later, None))
    assert collector.committed == later
    with closing(history.readonly(cache)) as db:
        assert history.context(db, CONTRACT, AT+4, consumer="committed") is None
        assert history.context(db, CONTRACT, AT+4)["available"] == AT+3


def test_optional_measurement_never_recreates_an_absent_store(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        history.record_availability(str(path), "levels", AT, AT+1, AT+2, AT+3)
    assert not path.exists()
