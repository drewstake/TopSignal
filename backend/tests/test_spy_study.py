import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
from types import SimpleNamespace
import time
import zlib

import pytest

from app.services import public_qqq, spy_study as study
from app.services.qqq_levels import parse_chain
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
        assert s.published == s.wall and s.quotes[-1].received == NOW
        assert not list(analysis.spy_samples(db, NOW-.1))
        assert list(analysis.spy_samples(db, NOW))[0][3] == [('C', 733), ('P', 729)]
        db.execute('update walls set available=?', (NOW+1,))
        assert not list(analysis.spy_samples(db, NOW))[0][3]
    monkeypatch.setattr(study.shutil, 'disk_usage', lambda _: SimpleNamespace(free=0))
    with pytest.raises(OSError):
        study.open_store(folder)


def test_terminal_spy_owner_delivery_freshness_and_shared_strike(monkeypatch):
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
    s.quotes = (study.Quote(730, NOW-4), study.Quote(732, NOW))
    s.wall = (NOW-1, NOW-2, 731, 731, 731, NOW+20, 20, 25)
    with pytest.raises(ValueError):
        s.project(contract, study.Quote(26280, NOW-2), NOW)
    s.project(contract, study.Quote(26280, NOW-3.9), NOW)
    assert "walls" not in read()  # not committed
    s.published = s.wall
    assert read()["walls"] == [dict(side=k, strike=731, price=26316) for k in "CP"]
    assert response.headers["Cache-Control"] == "private, no-store"
    assert read(delivery="CON.F.US.ENQ.H27")["ratio"] == 36
    assert "walls" not in read(delivery="CON.F.US.MNQ.M27")
    assert "walls" not in read("other")
    assert "walls" not in s.chart(contract, NOW+8)
    assert s.chart(contract, NOW+6*3600)["status"] == "closed"
    s.quotes = (study.Quote(730, NOW+12),)
    assert "walls" not in s.chart(contract, NOW+12)  # old projection
    s.project(contract, study.Quote(26280, NOW+12), NOW+12)
    s.wall = s.published = (*s.wall[:5], NOW+12, 20, 25)
    assert "walls" not in s.chart(contract, NOW+12)  # expired chain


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
