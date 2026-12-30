import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import sqlite3
from types import SimpleNamespace
import time
import zlib

import pytest

from app.services import public_qqq, spy_study as study
from app.services.qqq_levels import parse_chain, session
from tools import spy_wall_report as analysis

NOW = datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc).timestamp()
DAY = study.active_day(NOW)
OWNER = "a"*64


def chain():
    def row(side, k):
        return dict(instrument=dict(symbol=f"SPY261221{side}{1000*k:08d}", type="OPTION"),
                    outcome="SUCCESS", openInterest=500 if k == (733 if side == "C" else 729) else 100,
                    ask="2.5", askTimestamp="2026-12-21T15:59:59Z",
                    optionDetails=dict(strikePrice=k, greeks=dict(gamma="0.05")))
    return dict(baseSymbol="SPY", calls=[row('C', i) for i in range(725, 738)],
                puts=[row('P', i) for i in range(725, 738)])


def quote():
    return dict(symbol="SPY", quote_time=int((NOW-.5)*1000), bids=[dict(price="731")], asks=[dict(price="731.02")])


def test_rank_and_qqq_isolation():
    raw = chain()
    assert study.rank(raw, NOW, 731) == (733, 729, NOW+29, 26, 26)
    with pytest.raises(ValueError):
        parse_chain(raw, DAY)
    raw['calls'][0]['instrument']['symbol'] = 'QQQ261221C00725000'
    with pytest.raises(ValueError):
        study.rank(raw, NOW, 731)


def test_premarket_walls_expire_at_pause_and_repairs_stay_within_session():
    bell = session(DAY)[0]
    pause = bell-300
    assert study.active_day(bell-7200) == DAY
    assert study.active_day(bell-7201) is None
    assert study.active_day(pause) is None and study.active_day(bell) == DAY
    at = pause-1
    rows = [replace(r, quoted=at) for r in study.parse_rows(chain(), at)]
    ranked = study.rank_rows(rows, at, 731)
    assert ranked == (733, 729, pause, 26, 26)
    s = study.Study(OWNER)
    s.spot = (at, 731)
    s.wall = (at, at, 731, *ranked)
    s.samples = ((at, at, 731, s.wall),)
    contract = "CON.F.US.MES.H27"
    assert s.chart(contract, at)["expires"] == pause
    assert s.chart(contract, pause)["status"] == "closed"
    assert s.chart(contract, bell)["status"] == "unavailable"
    with pytest.raises(study.Rejection, match="stale_chain"):
        study.replace_rows(rows, {}, {}, at, pause)
    with pytest.raises(study.Rejection, match="outside_session"):
        study.midpoint(dict(quote(), quote_time=(bell-1)*1000), bell)
    # Within the age tolerance but before the regular provider window.
    rows = [replace(r, quoted=bell-1 if r.side == "P" else bell) for r in rows]
    with pytest.raises(study.Rejection, match="coverage_P"):
        study.rank_rows(rows, bell, 731)
    assert len(study.targets(rows, bell, 731)) == 13
    assert study.rank_rows([replace(r, quoted=bell) for r in rows], bell, 731)[:2] == (733, 729)


def test_expiration_and_stale_inputs():
    assert study.active_day(NOW+5*3600) is None
    for raw in [dict(quote(), symbol="QQQ"), dict(quote(), quote_time=(NOW-3)*1000),
                dict(quote(), delay_minutes=15), dict(quote(), asks=[dict(price=730)])]:
        with pytest.raises(ValueError):
            study.midpoint(raw, NOW)
    for raw in [dict(chain(), puts=[]), dict(chain(), baseSymbol="QQQ")]:
        with pytest.raises(ValueError):
            study.rank(raw, NOW, 731)
    with pytest.raises(ValueError):
        study.rank(chain(), NOW+20, 731)


def stale_rows():
    raw = chain()
    for row in raw["calls"][:2]:
        row["askTimestamp"] = "2026-12-21T15:59:30Z"
    rows = study.parse_rows(raw, NOW)
    with pytest.raises(study.Rejection, match="coverage_C") as error:
        study.rank_rows(rows, NOW, 731)
    return rows, error.value


def test_repair_rescores_full_denominator_both_sides_and_original_clocks():
    rows, _ = stale_rows()
    wanted = study.targets(rows, NOW, 731)
    assert len(wanted) == 2
    code, old = next(iter(wanted.items()))
    fresh = replace(old, quoted=NOW+.5, source="webull", gamma=.9, oi=999)
    fixed, count = study.replace_rows(rows, wanted, {code: fresh}, NOW, NOW+1)
    assert count == 1 and len(fixed) == len(rows)
    assert study.rank_rows(fixed, NOW+1, 731) == (old.strike, 729, NOW+29, 25, 26)
    assert old.quoted == NOW-30
    for defect in [dict(quoted=NOW-15), dict(quoted=NOW+2), dict(gamma=None), dict(oi=None)]:
        assert study.replace_rows(rows, wanted, {code: replace(fresh, **defect)}, NOW, NOW+1) == (rows, 0)
    with pytest.raises(study.Rejection, match="stale_chain"):
        study.replace_rows(rows, wanted, {code: fresh}, NOW, NOW+9)
    for change in (dict(strike=732), dict(side="P"), dict(day=None)):
        with pytest.raises(study.Rejection, match="invalid_repair"):
            study.replace_rows(rows, wanted, {code: replace(fresh, **change)}, NOW, NOW+1)
    fading = [replace(r, quoted=NOW-15) if r.side == "P" else r for r in fixed]
    with pytest.raises(study.Rejection, match="coverage_P"):
        study.rank_rows(fading, NOW+1, 731)


def test_webull_repair_uses_existing_inbox_no_public_start_and_new_receipt(monkeypatch):
    rows, failure = stale_rows()
    s = study.Study(OWNER)
    s.spot = NOW, 731
    inbox = study.context_feed.Inbox(OWNER)
    monkeypatch.setattr(study.context_feed, "active", inbox)
    monkeypatch.setattr(study.time, "time", lambda: NOW+1)
    client = SimpleNamespace(token=True, path="test/")
    async def exercise():
        job = asyncio.create_task(s.targeted(SimpleNamespace(public_client=client), client, DAY,
                                             rows, NOW, s.spot, failure))
        await asyncio.sleep(0)
        day, codes, deadline, result = inbox.spy_requests.get_nowait()
        assert day == DAY and len(codes) == 2 and deadline == NOW+3.5
        s.spot = NOW+.8, 731.25
        result.set_result((int((NOW+1)*1e9), {codes[0]: replace(study.targets(rows, NOW, 731)[codes[0]],
                                                             quoted=NOW+.5, source="webull")}))
        levels, spot, ns = await job
        assert spot == s.spot and ns == int((NOW+1)*1e9)
        assert levels == (733, 729, NOW+29, 25, 26)
    asyncio.run(exercise())
    assert s.public.total == 0


def test_verified_auxiliary_quote_recovers_both_sides_without_an_extra_request(monkeypatch):
    rows, failure = stale_rows()
    code, old = next(iter(study.targets(rows, NOW, 731).items()))
    inbox = study.context_feed.Inbox(OWNER)
    monkeypatch.setattr(study.context_feed, "active", inbox)
    monkeypatch.setattr(study.time, "time", lambda: NOW)
    monkeypatch.setattr(study.diagnostics, "recovering", lambda: False)
    client = SimpleNamespace(token="test", path="test/")
    s = study.Study(OWNER)
    s.spot = NOW, 731
    inbox.spy_snapshots = {code: (int(NOW*1e9), replace(old, quoted=NOW-.5, source="webull"))}
    levels, _, ns = asyncio.run(s.targeted(SimpleNamespace(public_client=client), client, DAY,
                                          rows, NOW, s.spot, failure))
    assert levels == (733, 729, NOW+29, 25, 26) and ns == int(NOW*1e9)
    assert inbox.spy_requests.empty() and s.public.total == 0 and old.quoted == NOW-30
    # A different owner, an observation arriving later or a stale provider
    # clock cannot repair the old chain. Block all new requests in this test.
    s.next_quotes = float("inf")
    inbox.spy_requests.put_nowait("occupied")
    for owner, receipt, quoted in (("other", NOW, NOW), (OWNER, NOW+.1, NOW), (OWNER, NOW, NOW-15.1)):
        inbox.owner = owner
        inbox.spy_snapshots = {code: (round(receipt*1e9), replace(old, quoted=quoted, source="webull"))}
        with pytest.raises(study.Rejection, match="coverage_C"):
            asyncio.run(s.targeted(SimpleNamespace(public_client=client), client, DAY,
                                   rows, NOW, s.spot, failure))
    # A session handoff while waiting on a midpoint invalidates the
    # observation, even when the replacement inbox has the same owner.
    async def handoff(day):
        monkeypatch.setattr(study.context_feed, "active", study.context_feed.Inbox(OWNER))
        return s.spot
    inbox.spy_snapshots = {code: (int(NOW*1e9), replace(old, quoted=NOW-.5, source="webull"))}
    monkeypatch.setattr(s, "fresh_spot", handoff)
    with pytest.raises(study.Rejection, match="session_changed"):
        asyncio.run(s.targeted(SimpleNamespace(public_client=client), client, DAY,
                               rows, NOW, s.spot, failure))


def test_spy_can_wait_for_a_valid_midpoint_but_never_uses_a_stale_one(monkeypatch):
    clock = [NOW]
    s = study.Study(OWNER)
    s.spot = NOW-3, 731
    monkeypatch.setattr(study.time, "time", lambda: clock[0])
    async def advance(delay):
        clock[0] += delay
    async def publish(delay):
        await advance(delay)
        s.spot = clock[0], 732
    monkeypatch.setattr(study.asyncio, "sleep", advance)
    with pytest.raises(study.Rejection, match="missing_midpoint"):
        asyncio.run(s.fresh_spot(DAY))
    assert NOW+.6 < clock[0] < NOW+.8
    monkeypatch.setattr(study.asyncio, "sleep", publish)
    assert asyncio.run(s.fresh_spot(DAY)) == (clock[0], 732)


def test_public_targeted_quotes_share_the_spy_budget_and_yield_at_handoff(monkeypatch):
    rows, failure = stale_rows()
    monkeypatch.setattr(study.context_feed, "active", study.context_feed.Inbox("different"))
    monkeypatch.setattr(study.time, "time", lambda: NOW+1)
    s = study.Study(OWNER)
    s.spot = NOW, 731
    def fetch(path, data, token):
        assert path == "test/quotes" and token == "test"
        assert {x["symbol"] for x in data["instruments"]} == set(study.targets(rows, NOW, 731))
        return {"quotes": chain()["calls"][:2]}
    client = public_qqq.PublicQQQ("test", fetch)
    client.path, client.token, client.renew = "test/", "test", float("inf")
    monkeypatch.setattr(study.time, "time_ns", lambda: int((NOW+1)*1e9))
    collector = SimpleNamespace(public_client=client)
    async def exercise():
        for _ in range(7):
            s.public.start()
        result = await s.targeted(collector, client, DAY, rows, NOW, s.spot, failure)
        assert result[0] == (733, 729, NOW+29, 26, 26)
        assert s.public.total == 8
        s.next_quotes = client.next_request = 0
        with pytest.raises(study.Rejection, match="coverage_C"):
            await s.targeted(collector, client, DAY, rows, NOW, s.spot, failure)
        assert s.public.total == 8
    asyncio.run(exercise())


def test_public_repair_rejects_duplicate_wrong_or_delayed_series():
    rows, _ = stale_rows()
    wanted = study.targets(rows, NOW, 731)
    first, _, other = chain()["calls"][:3]
    for quotes in ([first, first], [other], [dict(first, delay_minutes=1)], [dict(first, multiplier=10)]):
        with pytest.raises(study.Rejection, match="invalid_repair"):
            study.public_quotes(dict(quotes=quotes), wanted)


@pytest.mark.parametrize("defect,reason", [("gamma", "missing_gamma"), ("oi", "missing_oi"),
                                           ("stale", "stale"), ("future", "future")])
def test_near_coverage_reasons_do_not_relax_either_side(defect, reason):
    data = chain()
    for row in data["puts"][:2]:
        if defect == "gamma":
            row["optionDetails"]["greeks"] = {}
        elif defect == "oi":
            row["openInterest"] = None
        elif defect == "stale":
            row["askTimestamp"] = "2026-12-21T15:59:44Z"
        else:
            row["askTimestamp"] = "2026-12-21T16:00:01Z"
    with pytest.raises(study.Rejection, match="coverage_P") as error:
        study.rank(data, NOW, 731)
    assert error.value.fields[reason] == 2
    assert error.value.fields["near"] == 13 and error.value.fields["used"] == 11


def test_failures_keep_original_expiry_and_bound_repairs():
    s = study.Study()
    s.wall = wall = (NOW-18, NOW-19, 731, 733, 729, NOW+1, 20, 25)
    s.spot = NOW, 731
    s.samples = ((NOW, NOW, 731, wall),)
    problem = study.Rejection("coverage_C", missing_gamma=3)
    assert [s.failed_refresh(problem) for _ in range(4)] == [1, 3, 10, 10]
    assert s.wall is wall and s.stats["chain_errors"] == 4
    assert s.chart("CON.F.US.MES.H27", NOW+.5)["expires"] == NOW+1
    assert s.chart("CON.F.US.MES.H27", NOW+1)["status"] == "unavailable"
    assert s.failed_refresh(public_qqq.FeedError("limit", 93)) == 93
    assert s.failed_refresh(public_qqq.AccessError("denied")) == 60


def test_spy_rejection_codes_for_invalid_quotes_and_chain():
    for bad, code in [(dict(quote(), bids=[]), "malformed_book"),
                      (dict(quote(), asks=[dict(price=731.1)]), "wide_book"),
                      (dict(quote(), quote_time=(NOW-2.01)*1000), "stale_quote"),
                      (dict(quote(), delay_minutes=1), "delayed")]:
        with pytest.raises(study.Rejection, match=code):
            study.midpoint(bad, NOW)
    data = chain()
    data["calls"][0].update(bid=3, bidTimestamp="2026-12-21T15:59:59Z")
    with pytest.raises(study.Rejection, match="invalid_series") as error:
        study.rank(data, NOW, 731)
    assert error.value.fields == {"crossed": 1}


def test_shared_public_queue_and_isolated_access_error(monkeypatch):
    monkeypatch.setattr(public_qqq, 'trading', lambda _: True)
    calls = []
    def failed(*args):
        calls.append(args[0])
        raise public_qqq.AccessError("Unavailable")
    client = public_qqq.PublicQQQ("unused", failed)
    meter = study.Study().public
    async def check():
        async with client.pacer:
            assert await client.request('test/option-chain', research=meter) is None
        client.next_request = time.perf_counter()+5
        assert await client.request('test/option-chain', research=meter) is None
        client.next_request = 0
        with pytest.raises(public_qqq.AccessError):
            await client.request('test/option-chain', research=meter)
        assert client.paused is None and meter.errors == 1 and client.next_request > 0
    asyncio.run(check())
    assert calls == ['test/option-chain']


def test_public_refresh_reads_only_existing_session(monkeypatch):
    monkeypatch.setattr(study.time, 'time', lambda: NOW)
    s = study.Study()
    s.spot = (NOW-.5, 731)
    calls = []
    async def request(path, payload, **kwargs):
        calls.append((path, payload))
        return chain(), int(NOW*1e9)
    client = SimpleNamespace(token=True, path='test/', renew=float('inf'), paused=None, retry_at=0, request=request)
    async def check():
        task = asyncio.create_task(s.refresh(SimpleNamespace(public_client=client)))
        try:
            for _ in range(200):
                if s.wall:
                    break
                await asyncio.sleep(.01)
            assert s.wall[3:5] == (733, 729)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(check())
    assert calls == [('test/option-chain', dict(instrument=study.SPY, expirationDate=DAY.isoformat()))]


def test_quote_recorder_and_asof_join(tmp_path, monkeypatch):
    monkeypatch.setattr(study.time, 'time', lambda: NOW)
    monkeypatch.setattr(study, 'owner_hash', lambda _: OWNER)
    monkeypatch.setattr(study, 'load_config', lambda *_: {})
    monkeypatch.setattr(study.shutil, 'disk_usage', lambda _: SimpleNamespace(free=study.FLOOR+1))
    s = study.Study()
    def fetch(http, stop, gate, cfg, endpoint, params):
        assert endpoint == "/market-data/stocks/depths/list" and params['symbol'] == "SPY"
        stop.set()
        return quote(), int(NOW*1e9), None
    monkeypatch.setattr(study, 'get', fetch)
    folder = tmp_path/study.STORE/OWNER
    with closing(study.open_store(folder)) as db:
        s.wall = (NOW-1, NOW-2, 731, 733, 729, NOW+20, 20, 25)
        s.poll(db, None, folder, OWNER, None)
        assert s.samples[-1][3] == s.wall and s.samples[-1][0] == NOW
        assert not list(analysis.spy_samples(db, NOW-.1))
        assert list(analysis.spy_samples(db, NOW))[0][3] == [('C', 733), ('P', 729)]
        db.execute('update walls set available=?', (NOW+1,))
        assert not list(analysis.spy_samples(db, NOW))[0][3]
    monkeypatch.setattr(study.shutil, 'disk_usage', lambda _: SimpleNamespace(free=0))
    with pytest.raises(OSError):
        study.open_store(folder)


def test_terminal_spy_owner_delivery_and_freshness(monkeypatch):
    from fastapi import Response
    from app import nasdaq_gex_routes as routes
    from app.services.qqq_collector import collector
    from app.services.probabilistic_shadow import scope_hash

    s = study.Study()
    contract = "CON.F.US.MNQ.H27"
    owner = scope_hash("viewer")
    monkeypatch.setattr(collector, "owner", owner)
    monkeypatch.setattr(collector, "spy_study", (owner, s))
    monkeypatch.setattr(routes, "time", lambda: NOW)
    response = Response()
    def read(user="viewer", delivery=contract):
        return asyncio.run(routes.terminal_spy(response, delivery, user))
    assert read()["status"] == "unavailable"
    s.spot = (NOW, 732)
    s.wall = (NOW-1, NOW-2, 731, 733, 729, NOW+20, 20, 25)
    assert "spot" not in read(delivery="CON.F.US.MES.H27")  # not committed
    s.samples = ((NOW, NOW-.1, 732, s.wall),)
    assert read()["status"] == "waiting"
    assert response.headers["Cache-Control"] == "private, no-store"
    mes = read(delivery="CON.F.US.MES.H27")
    assert (mes["spot"], mes["call"], mes["put"]) == (732, 733, 729)
    assert "spot" not in read("other", "CON.F.US.MES.H27")
    assert "spot" not in read(delivery="CON.F.US.ENQ.H27")
    assert s.chart(contract, NOW+3)["status"] == "unavailable"
    assert s.chart(contract, NOW+6*3600)["status"] == "closed"
    s.wall = None
    assert read()["status"] == "unavailable"


@pytest.mark.parametrize("sign", [-1, 1])
def test_terminal_spy_matches_report_without_nasdaq_price_lines(sign):
    s = study.Study()
    contract = "CON.F.US.MNQ.H27"
    s.spot = (NOW, 730+sign*.10)
    s.wall = (NOW-12, NOW-13, 730, 730, 730, NOW+15, 20, 25)
    s.samples = tuple((t, p, m, s.wall) for t, p, m, _, _ in samples(sign))
    result = s.chart(contract, NOW)
    assert result["signal"] == dict(side="both", strike=730, direction="reclaim" if sign > 0 else "reject")
    assert not {"call", "put", "walls", "ratio", "price", "spot"}.intersection(result)
    s.samples += tuple((NOW+i, NOW+i-.1, 730+sign*.10, s.wall) for i in range(1, 8))
    assert "signal" not in s.chart(contract, NOW+7)
    final = (*s.wall[:3], 735, 725, *s.wall[5:])
    s.wall = final
    s.samples = (*s.samples[:-8], (NOW, NOW-.1, 730, final))
    assert "signal" not in s.chart(contract, NOW)


def samples(sign, start=-30):
    for n in range(start, 1):
        yield NOW+n, NOW+n-.1, 730+(0 if n == -5 else sign*.10), [('C', 730)], 'x'


@pytest.mark.parametrize("sign", [-1, 1])
def test_confirmation_is_directional_and_point_in_time(sign):
    assert analysis.reaction(samples(sign), NOW, sign)['seconds_before'] == 4
    assert analysis.reaction(samples(sign), NOW, -sign) is False
    assert not analysis.reaction(samples(sign), NOW-5, sign)
    assert analysis.reaction(samples(sign), NOW+15, sign) is None
    assert analysis.reaction(samples(sign, -3), NOW, sign) is None
    assert analysis.reaction(samples(sign), NOW, sign, ('P', 730)) is False
    changed = [(t, p, m, w, 'other' if t >= NOW-4 else c) for t,p,m,w,c in samples(sign)]
    assert analysis.reaction(changed, NOW, sign) is None
    assert analysis.classify({'strike': 730}, None) == 'unknown'


def test_comparison_excludes_gaps_and_unscored_paths():
    def sample(group, net, scope="current"):
        return dict(group=group, net=net, scope=scope)
    result = analysis.compare([sample("both", 10), sample("both", None), sample("unknown", 100),
                               sample("qqq_only", -10, "additional")])
    assert result["current"]["both_minus_qqq_only"]["average_net"] is None
    d = result["directional"]
    assert d["both"]["scored"] == 1 and d["both"]["signals"] == 2
    assert d["both_minus_qqq_only"] == dict(win_rate=1, average_net=20)


def test_retries_do_not_duplicate_the_first_confirmation_study():
    events = [(i, str(i), dict(setup=dict(side='C', strike=680, direction=sign),
                                recovered=True, reason='confirmed'))
              for i, sign in enumerate((-1, -1, 1, 1))]
    assert [(t, scope) for t, _, _, scope in analysis.decisions(events)] == [(0, 'current'), (2, 'additional')]


def test_report_uses_existing_history_and_separates_simulations(tmp_path):
    def database(name, filename):
        folder = tmp_path/name/OWNER
        folder.mkdir(parents=True)
        return closing(sqlite3.connect(folder/filename))
    health = tmp_path/'depth-recordings-v1'/'recording-health.json'
    health.parent.mkdir()
    health.write_text(json.dumps(dict(owner_hash=OWNER)))
    with database('topbot-reclaims-v1', 'setups.sqlite3') as db:
        db.execute("create table events(account,config,day,seq integer primary key,setup,stage,at,payload)")
        def add(key, stage, at, payload):
            db.execute("insert into events values(1,2,?,null,?,?,?,?)",
                       (DAY.isoformat(), key, stage, at, json.dumps(payload)))
        for i, sign in enumerate((-1, 1, 1)):
            add(i,'approach',NOW-5,dict(contract='MNQ'))
            add(i,'decision',NOW+i,dict(setup=dict(side='C', strike=680, direction=sign),
                                        recovered=True, reason='confirmed' if not i else 'level_used'))
        add(0,'simulation',NOW+40,dict(model="mnq-sampled-v2", start=NOW, direction=-1, net=25, status='complete'))
        db.commit()
    with database('webull-qqq-tape-v1','qqq.sqlite3') as db:
        db.execute("create table events(received_ns,provider_time,bid,ask,capture,kind,id integer primary key)")
        for t,p,m,_,_ in samples(-1):
            db.execute("insert into events values(?,?,?,?,'a','quote',null)",(int(t*1e9),p*1000,m-50,m-50))
        db.commit()
    with database('qqq-levels-v1','levels.sqlite3') as db:
        db.execute("create table levels(available real primary key,payload blob)")
        for t in [NOW-31, NOW-16, NOW-1]:
            scope = dict(expirations=[DAY.isoformat()], oldest=t, walls=[dict(rank=1,side='C',strike=680)])
            data = dict(available=t,valued=t,qqq_at=t,future_at=t,contract='MNQ',scopes=dict(today=scope))
            db.execute("insert into levels values(?,?)",(t,zlib.compress(json.dumps(data).encode())))
        db.commit()
    with database('spy-walls-v1','study.sqlite3') as db:
        db.execute('create table walls(available,expiry,call,put)')
        db.execute('create table quotes(received,provider,bid,ask,publication)')
        db.execute('insert into walls values(?,?,730,725)',(NOW-31,NOW+2))
        for t,p,m,_,_ in samples(-1):
            db.execute('insert into quotes values(?,?,?,?,?)',(t,p,m,m,NOW-31))
        db.commit()
    result = analysis.report(tmp_path,1,2,DAY,DAY)
    assert [r['scope'] for r in result['signals']] == ['current','additional']
    assert result['comparisons']['current']['both']['average_net'] == 25
    assert result['comparisons']['directional']['neither']['scored'] == 0
    assert not analysis.report(tmp_path,2,2,DAY,DAY)['signals']
