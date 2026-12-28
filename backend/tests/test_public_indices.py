import asyncio
from datetime import date, datetime, timedelta
import json
from threading import Event
import time
from types import SimpleNamespace

import pytest

from app.services import public_indices as indices, public_qqq
from app.services.qqq_collector import Collector
from app.services.qqq_levels import TRADING_TZ, session
from app.services.spy_study import Study


DAY = date(2026, 12, 23)
NOW = session(DAY)[0]+120
OWNER = "viewer"


@pytest.fixture
def setup(monkeypatch):
    clock = SimpleNamespace(time=lambda: NOW, monotonic=time.monotonic, perf_counter=time.perf_counter,
                            time_ns=lambda: int(NOW*1e9))
    monkeypatch.setattr(indices, "time", clock)
    monkeypatch.setattr(public_qqq, "time", clock)
    account = indices.qqq_health.Endpoint(600, 420)
    monkeypatch.setattr(indices.qqq_health, "public_account", account)
    monkeypatch.setattr(public_qqq, "public_account", account)
    collector = Collector()
    collector.owner = OWNER
    collector.problem = None
    collector.fresh_scopes = {"today", "all"}
    collector.latest = {s: dict(available=NOW) for s in collector.fresh_scopes}
    spy = Study()
    spy.spot = NOW, 600
    spy.next_chain = time.monotonic()+10
    spy.wall = (NOW, NOW, 600, 601, 599, NOW+20)
    collector.spy_study = OWNER, spy
    monkeypatch.setattr(indices.diagnostics, "pressure_until", 0.)
    monkeypatch.setattr(indices.qqq_health.health, "stream", dict(state="subscribed", quote=NOW))
    for gate in (indices.qqq_health.snapshots, indices.qqq_health.ticks):
        monkeypatch.setattr(gate, "status", "ok")
        monkeypatch.setattr(gate, "success", NOW)
    collector.next_public_cycle = time.monotonic()+60
    client = collector.public_client = public_qqq.PublicQQQ("private")
    client.path, client.token, client.renew = "private/", "secret", time.monotonic()+3600
    # All test requests must use the stub. Never let the test use the network.
    client.fetch = lambda *_: pytest.fail("Unexpected request")
    return collector, client, indices.IndexFeed(OWNER)


def test_rotation_visits_all_dates_including_deep_expirations_and_refreshes_fronts():
    plan = indices.Rotation(DAY)
    days = [DAY+timedelta(i) for i in range(1, 90) if session(DAY+timedelta(i))]
    counts = dict.fromkeys(indices.INDEXES, 0)
    for i in range(600):
        at = NOW+i*.25
        job = plan.select(at)
        route, symbol, day = job
        if route == "option-expirations":
            plan.replace(symbol, days)
        elif day == days[0]:
            counts[symbol] += 1
        plan.complete(job, at, True)
    assert min(counts.values()) >= 10
    assert plan.visited == {(s, d) for s in indices.INDEXES for d in days}
    plan.replace("SPX", days[:3])
    assert sum(s == "SPX" for s, d in plan.visited) == 3
    assert len(plan.attempts) == len(plan.visited)


def test_failed_date_does_not_starve_others_and_pm_expiration_rolls_off_on_short_day():
    early = DAY+timedelta(1)
    plan = indices.Rotation(early)
    at = session(early)[1]-901
    plan.cash_due = at+10
    plan.discover = dict.fromkeys(indices.INDEXES, at+90)
    plan.replace("NDX", [early, date(2026, 12, 30)])
    job = plan.select(at)
    assert job[-1] == early
    plan.complete(job, at, False)
    assert plan.select(at)[-1] != early and not plan.visited
    assert plan.select(at+31) == ("option-chain", "NDX", date(2026, 12, 30))
    assert early not in plan.listed["NDX"]


def test_qqq_spy_and_account_limits_have_priority(setup):
    collector, client, feed = setup
    study = collector.spy_study[1]
    study.next_chain = 0
    clock = time.monotonic()
    asyncio.run(feed.poll(collector, None))
    study.next_chain = clock+30
    collector.wide_task = SimpleNamespace(done=lambda: False)
    asyncio.run(feed.poll(collector, None))
    collector.wide_task = None
    collector.next_public_cycle = clock+.2
    asyncio.run(feed.poll(collector, None))
    collector.next_public_cycle = 0
    asyncio.run(feed.poll(collector, None))
    collector.next_public_cycle = clock+10
    client.next_request = time.perf_counter()+1
    asyncio.run(feed.poll(collector, None))
    client.next_request = 0
    for _ in range(360):
        indices.qqq_health.public_account.start()
    asyncio.run(feed.poll(collector, None))
    assert feed.yielded == 6 and feed.meter.total == 0 and feed.rotation.cash_due == 0
    assert indices.room(collector, OWNER, NOW+65, clock+65) is False
    collector.next_public_cycle = clock+80
    assert not indices.room(collector, OWNER, NOW+65, clock+65)  # ETF inputs went stale.
    study.next_chain = clock+75
    assert indices.room(collector, OWNER, NOW, clock+65)
    for _ in range(feed.meter.target):
        feed.meter.start()
    asyncio.run(feed.poll(collector, None))
    assert feed.yielded == 7


@pytest.mark.parametrize("fault", ["pending", "spy_stale", "spy_failed", "wide", "quote", "trades", "backlog"])
def test_index_yields_during_etf_recovery(setup, monkeypatch, fault):
    collector, client, feed = setup
    spy = collector.spy_study[1]
    if fault == "pending":
        collector.public_writes.add(object())
    elif fault == "spy_stale":
        spy.spot = NOW-2.1, 600
    elif fault == "spy_failed":
        spy.chain_streak = 1
    elif fault == "wide":
        collector.wide_problem = "failed"
    elif fault == "quote":
        indices.qqq_health.health.stream["quote"] = NOW-9
    elif fault == "trades":
        indices.qqq_health.ticks.success = NOW-6
    else:
        indices.diagnostics.pressure(10)
    asyncio.run(feed.poll(collector, None))
    assert feed.yielded == 1 and feed.meter.total == 0


def test_index_rechecks_capacity_on_worker_handoff(setup, monkeypatch):
    collector, client, feed = setup
    def take_capacity(*_):
        if collector.problem:
            return False
        collector.problem = "unavailable"
        return True
    monkeypatch.setattr(indices, "room", take_capacity)
    asyncio.run(feed.poll(collector, None))
    assert feed.yielded == 1 and feed.meter.total == 0


def test_closed_wrong_owner_unavailable_cooldown_and_replaced_session_never_publish(setup, monkeypatch):
    collector, client, feed = setup
    monkeypatch.setattr(indices.time, "time", lambda: session(DAY)[0]-3600)
    asyncio.run(feed.poll(collector, None))
    assert feed.status["state"] == "closed" and feed.meter.total == 0
    monkeypatch.setattr(indices.time, "time", lambda: session(DAY)[1])
    asyncio.run(feed.poll(collector, None))
    assert feed.status["state"] == "closed"
    monkeypatch.setattr(indices.time, "time", lambda: NOW)
    collector.owner = "other"
    asyncio.run(feed.poll(collector, None))
    assert feed.status["state"] == "waiting"
    collector.owner = OWNER
    client.renew = time.monotonic()-1
    asyncio.run(feed.poll(collector, None))
    assert feed.status["state"] == "backoff"
    client.renew = time.monotonic()+90
    collector.public_retry = time.monotonic()+60
    asyncio.run(feed.poll(collector, None))
    assert feed.meter.total == 0
    collector.public_retry = 0

    def replace(*_):
        collector.public_client = None
        return dict(quotes=[dict(instrument=indices.instrument("NDX"), outcome="SUCCESS",
                                 last=24000, lastTimestamp=datetime.fromtimestamp(NOW, TRADING_TZ).isoformat())])

    client.fetch = replace
    asyncio.run(feed.poll(collector, None))
    assert not feed.cash and feed.rotation.cash_due == 0


def test_real_shared_client_routes_cash_dates_and_expiries_without_touching_etf_state(setup):
    collector, client, feed = setup
    routes = []
    stamp = datetime.fromtimestamp(NOW-1, TRADING_TZ).isoformat()

    def fetch(path, payload, token):
        routes.append(path)
        if path == "private/quotes":
            assert payload == dict(instruments=[dict(symbol=s, type="INDEX") for s in ("NDX", "SPX", "VIX")])
            return dict(quotes=[dict(instrument=indices.instrument("NDX"), outcome="SUCCESS", last=26001,
                                     lastTimestamp=stamp)])
        symbol = payload["instrument"]["symbol"]
        assert payload["instrument"]["type"] == "INDEX"
        if path == "private/option-expirations":
            return dict(baseSymbol=symbol+"-INDEX", expirations=["2026-12-23", "2026-12-30"])
        assert path == "private/option-chain" and payload["expirationDate"] == DAY.isoformat()

        def row(side):
            return dict(instrument=dict(symbol=f"NDXP261223{side}26000000", type="OPTION"), outcome="SUCCESS",
                        optionDetails=dict(strikePrice=26000, greeks=dict(gamma=.001)), openInterest="7",
                        bid=1.1, ask=1.3, bidTimestamp=stamp, askTimestamp=stamp)

        return dict(baseSymbol="NDX-INDEX", calls=[row("C")], puts=[row("P")])

    client.fetch = fetch
    for _ in range(5):
        client.next_request = 0
        asyncio.run(feed.poll(collector, None))
    assert len(routes) == feed.meter.total == indices.qqq_health.public_account.total == 5
    assert not client.dates and not client.refresh_dates and not client.paused
    assert feed.cash["NDX"].price == 26001
    assert feed.status["chains"]["NDX"] == dict(visited=1, listed=2, rows=2, at=NOW)
    assert feed.status["chains"]["VIX"]["listed"] == 1
    (s, d, t, rows), = feed.drain()
    assert (s, d, t, len(rows)) == ("NDX", DAY, NOW, 2)
    assert all(r.source == "public" for r in rows.values())
    assert all(x not in json.dumps(feed.status) for x in ("secret", "viewer", "private"))


def test_queue_pressure_is_local_and_session_rollover_clears_cash_and_coverage(setup, monkeypatch):
    collector, client, feed = setup
    feed.rotation = plan = indices.Rotation(DAY)
    plan.cash_due = NOW+10
    plan.discover = dict.fromkeys(indices.INDEXES, NOW+90)
    plan.replace("NDX", [DAY])
    for i in range(feed.pending.maxsize):
        feed.pending.put_nowait(("SPX", DAY, NOW-i, {}))
    # A valid envelope can contain no eligible quotes.
    client.fetch = lambda *_: dict(baseSymbol="NDX-INDEX", calls=[{}], puts=[{}])
    asyncio.run(feed.poll(collector, None))
    assert feed.status["state"] == "degraded" and feed.dropped == 1
    assert feed.status["chains"]["NDX"]["visited"] == 1
    assert feed.status["chains"]["NDX"]["rows"] == 0
    assert len(list(feed.drain())) == feed.pending.maxsize and not list(feed.drain())
    assert not client.paused and not collector.public_retry
    collector.next_public_cycle = 0
    feed.cash = {"NDX": SimpleNamespace(at=NOW)}
    monkeypatch.setattr(indices.time, "time", lambda: NOW+86400)
    asyncio.run(feed.poll(collector, None))
    assert feed.rotation.day == DAY+timedelta(1)
    assert not feed.status["chains"] and not feed.status["cash"]


@pytest.mark.parametrize("retry", [0, 15])
def test_research_errors_are_private_and_yield_to_shared_retry_after(setup, monkeypatch, retry):
    collector, client, feed = setup
    stop = Event()

    def failure(*_):
        stop.set()
        if retry:
            raise public_qqq.FeedError("secret", retry)
        raise public_qqq.AccessError("secret")

    async def sleep(_):
        pass

    client.fetch = failure
    monkeypatch.setattr(indices, "asyncio", SimpleNamespace(sleep=sleep))
    asyncio.run(feed.run(collector, stop, None))
    assert feed.status["errors"] == 1
    assert feed.status["throttles"] == int(bool(retry))
    assert "secret" not in json.dumps(feed.status)
    assert client.renew > time.monotonic()
    if retry:
        assert client.paused and client.retry_at > time.monotonic()
        assert feed.backoff > client.retry_at
    else:
        assert not client.paused and not client.retry_at
        assert feed.rotation.select(NOW)[0] == "option-expirations"


def test_public_snapshot_archive_failure_alone_does_not_stop_live_index_reads(setup, monkeypatch):
    collector, client, feed = setup
    collector.chain_warning = True
    assert indices.room(collector, OWNER, NOW, time.monotonic())
    feed.last_poll, feed.last_data = NOW, NOW-35
    feed.publish("polling")
    assert feed.status["state"] == "stale"
    assert feed.status["last_poll"] > feed.status["last_data"]
    feed.last_data = NOW
    feed.publish("polling")
    assert feed.status["state"] == "polling"
    collector.storage_warning = True
    assert not indices.room(collector, OWNER, NOW, time.monotonic())
