import asyncio
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
from threading import Event
import zlib

import pytest

from app.services import qqq_chain as chain, qqq_collector as feed, webull_chain as wc, webull_options as op
from app.services.qqq_intelligence import flow
from app.services.qqq_levels import Option, Quote, calculate, parse_option, session

DAY = date(2026, 12, 16)
AT = session(DAY)[0]+120
OWNER = "1"*64
CODE = "QQQ261216C00641000"
PUT = CODE.replace("C", "P")
PUBLIC = Option("C", DAY, 641, 200, .04, .30, AT, .5, 8, 1.2, AT, 1.1, 1.2, AT, AT)
PRIMARY = replace(PUBLIC, source="webull", gamma=.1, volume=200)


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    chain.book.cache_clear()
    monkeypatch.setattr(chain, "capacity", lambda _: None)
    yield
    chain.book.cache_clear()


def raw(code=CODE, **kwargs):
    return dict(symbol=code, delay_minutes=0, strike_price="641.00", open_interest="200",
                gamma=".1", delta=".5", imp_vol=".3", volume="200", price="1.20", bid="1.1", ask="1.2",
                quote_time=int(AT*1000), last_trade_time=int(AT*1000)) | kwargs


def test_snapshot_fields_clocks_duplicates_identity_and_delay():
    assert wc.parse([raw()], [CODE], AT) == {CODE: PRIMARY}
    for row in [raw(delay_minutes=15), raw(PUT), raw(strike_price="640"), raw(open_interest="NaN")]:
        assert not wc.parse([row], [CODE], AT)
    for row in [raw(bid="2"), raw(quote_time=(AT+60)*1000)]:
        assert wc.parse([row], [CODE], AT)[CODE].quoted is None
    with pytest.raises(ValueError):
        wc.parse([raw(), raw()], [CODE, PUT], AT)


@pytest.mark.parametrize("missing", ["",None])
def test_missing_oi_preserves_quotes_and_activity_without_false_exposure(missing):
    state = chain.Book(DAY)
    observation = wc.parse([raw(open_interest=missing)], [CODE], AT)
    assert observation[CODE].oi is None and observation[CODE].bid == 1.1
    state.observe("webull", observation, AT)
    assert state.select(1, set(), AT) == [CODE]
    backup = {DAY: ([PUBLIC], Counter(C=1))}
    assert state.merge([DAY], backup, AT)[1] == backup
    record = dict(instrument=dict(symbol=CODE, type="OPTION"), optionDetails=dict(strikePrice=641),
                  outcome="SUCCESS", openInterest=missing, volume=3)
    assert parse_option(record, DAY, "C").oi is None
    rows = [observation[CODE], replace(PUBLIC, strike=642), replace(PUBLIC, side="P", strike=640)]
    result = calculate({DAY: (rows,Counter(C=2,P=1))}, [DAY], 641, 41, AT)
    assert result["coverage"]["missing_oi"] == 1 and result["coverage"]["used_C"] == 1
    assert result["flip"] is None and result["oi_peaks"]["C"]["strike"] == 642
    assert wc.parse([raw(open_interest="0")], [CODE], AT)[CODE].oi == 0


def test_resume_skips_only_post_close_successes(tmp_path):
    path = tmp_path/"test.sqlite3"
    end = session(DAY)[1]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE polls(id INTEGER PRIMARY KEY,symbol,received_ns,mode)")
        db.executemany("INSERT INTO polls(symbol,received_ns,mode) VALUES(?,?,?)",
                       [(PUT, int((end-86400)*1e9), "backfill"), (PUT, int((end+30)*1e9), "session"),
                        (CODE, int((end+600)*1e9), "backfill")])
    scheduler = op.Schedule()
    scheduler.resume(path, end)
    assert scheduler.completed == {CODE}
    assert scheduler.batch(chain.Book(DAY), [PUT, CODE], end+900, "backfill") == [PUT]


def test_preference_freshness_and_switch_do_not_manufacture_flow():
    state = chain.Book(DAY)
    public = {DAY: ([PUBLIC, replace(PUBLIC, side="P")], Counter(C=1, P=1))}
    state.observe("webull", {CODE: PRIMARY}, AT)
    dates, merged = state.merge([DAY], public, AT)
    assert dates == [DAY] and merged[DAY][0][0] == PRIMARY
    assert merged[DAY][0][1].source == "public"
    assert state.merge([DAY], public, AT+16)[1] == public
    assert public[DAY][0][0] == PUBLIC
    stats = flow([PRIMARY], {(DAY, "C", 641): PUBLIC}, 641, AT, AT-5)
    assert stats["compared"] == 0 and not stats["contracts"]
    assert chain.book(OWNER, DAY) is not chain.book("b"*64, DAY)
    assert chain.book(OWNER, DAY) is not chain.book(OWNER, DAY+timedelta(days=1))


def test_active_and_quiet_materially_expand_the_core_without_starvation():
    state = chain.Book(DAY)
    codes = [f"QQQ2612{d}{side}{k*1000:08d}" for d in (16,17,18) for side in "CP" for k in range(615,665)]
    state.directory = {code: DAY+timedelta(days=int(code[7:9])-16) for code in codes}
    core = op.nearest(codes, 641)
    assert len(core) == len(set(core)) == 44 and core[0] == CODE
    active = {code: replace(PUBLIC, strike=int(code[-8:])/1000) for code in codes[:40]}
    state.observe("public", active, AT)
    outside = codes[-1]
    state.observe("webull", {outside: PRIMARY}, AT)
    state.observe("webull", {outside: replace(PRIMARY, volume=1500)}, AT+5)
    scheduler = op.Schedule()
    batch = scheduler.batch(state, core, AT+5, "session")
    assert batch[:44] == core and batch[44] == outside
    assert len(set(batch)) == len(batch) == 66
    state.consumed(outside, AT+6)
    assert outside not in state.pending
    seen = set()
    for _ in range(55):
        seen.update(scheduler.batch(state, core, AT+10, "session"))
    assert set(codes) == seen
    scheduler.completed.update(core)
    assert not set(core).intersection(scheduler.batch(state, core, AT, "backfill"))


def test_snapshot_rotation_interleaves_and_finishes_every_series():
    state = chain.Book(DAY)
    state.directory = {f"QQQ2612{d}C{k*1000:08d}": DAY+timedelta(days=d-16)
                       for d in (16,17) for k in range(600,645)}
    rotation = wc.Rotation()
    seen = []
    for turn in range(10):
        codes = rotation.next(state, False)
        assert 0 < len(codes) <= 20
        if turn%2:
            seen.extend(codes)
        else:
            assert all(c.startswith("QQQ261216") for c in codes)
        rotation.advance(len(codes), False)
    assert seen == sorted(state.directory)
    assert not rotation.wide


def test_slow_front_rotation_reserves_broad_requests(monkeypatch):
    state = chain.Book(DAY)
    state.directory = {CODE: DAY, PUT: DAY}
    rotation = wc.Rotation()
    clock = iter(range(0,2000,20))
    monkeypatch.setattr(wc.time, "monotonic", lambda: next(clock))
    turns = []
    for _ in range(20):
        batch = rotation.next(state, False)
        turns.append(rotation.fast_turn)
        rotation.advance(len(batch), False)
    assert rotation.fast_weight == 3 and turns[-12:].count(False) == 3


def test_snapshot_archive_and_provider_clocks(tmp_path):
    ns = int(AT*1e9)
    chain.save(tmp_path, "webull", "backfill", ns, [CODE, PUT], {CODE: PRIMARY})
    with closing(sqlite3.connect(tmp_path/"webull.sqlite3")) as db:
        stamp, mode, requested, returned, payload = db.execute("SELECT * FROM batches").fetchone()
    assert (stamp, mode, requested, returned) == (ns, "backfill", 2, 1)
    data = json.loads(zlib.decompress(payload))
    assert data["missing"] == [PUT]
    row = dict(zip(data["columns"], data["rows"][0]))
    assert row["symbol"] == CODE and row["volume"] == 200 and row["quoted"] == AT
    folder = tmp_path/chain.PURPOSE/OWNER
    folder.mkdir(parents=True)
    with closing(sqlite3.connect(folder/"qqq.sqlite3")) as db, db:
        db.execute("CREATE TABLE events(kind,received_ns,bid,ask,provider_time)")
        db.execute("INSERT INTO events VALUES ('quote', ?, '640.95', '641.05', ?)", (ns, int(AT*1000)))
    assert chain.midpoint(tmp_path, OWNER, AT+1) == Quote(641, AT)
    with pytest.raises(ValueError):
        chain.midpoint(tmp_path, OWNER, AT+7)


def test_collector_matches_live_recorder_with_recent_webull_quote(tmp_path, monkeypatch):
    folder = tmp_path/chain.PURPOSE/OWNER
    folder.mkdir(parents=True)
    path = folder/"qqq.sqlite3"
    status = tmp_path/"status.json"
    status.write_text(json.dumps({"at": datetime.fromtimestamp(AT, timezone.utc).isoformat()}))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE events(kind,received_ns,bid,ask,provider_time)")
        for offset, price in [(0, 640), (1, 641), (3, 642)]:
            db.execute("INSERT INTO events VALUES ('quote', ?, ?, ?, ?)",
                       (int((AT+offset)*1e9), price-.05, price+.05, int((AT+offset)*1000)))
    assert chain.midpoint(tmp_path, OWNER, AT+3) == Quote(642, AT+3)
    c = feed.Collector()
    c.owner = OWNER
    monkeypatch.setattr(feed, "pair_schedule", lambda *_: (0, 0))
    monkeypatch.setattr(feed.time, "time", lambda: AT+3)
    def pair(future_at):
        monkeypatch.setattr(feed, "recorder", lambda *_: ("CON.F.US.MNQ.H27", Quote(26145, future_at)))
        return asyncio.run(c.paired(status, tmp_path, None, 1))
    assert pair(AT)[0] == Quote(641, AT+1)
    assert c.spot_source == "webull"
    with pytest.raises(feed.PairUnavailable):
        pair(AT-2)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE events SET ask=650 WHERE bid>641")
    with pytest.raises(feed.PairUnavailable):
        pair(AT)


def test_public_outage_requires_complete_directory_and_fresh_webull_rows(tmp_path, monkeypatch):
    state = chain.book(OWNER, DAY)
    state.directory = {CODE: DAY, PUT: DAY}
    state.observe("webull", {CODE: PRIMARY}, AT)
    assert state.merge([], {}, AT)[1] == {}
    state.observe("webull", {PUT: replace(PRIMARY, side="P", delta=-.5)}, AT)
    assert not state.merge([], {}, AT+16)[1]
    c = feed.Collector()
    c.owner = OWNER
    async def fail():
        raise feed.FeedError("rate limited", 60)
    async def pair(*args):
        return Quote(641,AT), "CON.F.US.MNQ.H27", Quote(26145,AT)
    monkeypatch.setattr(c, "paired", pair)
    monkeypatch.setattr(feed.time, "time", lambda: AT)
    monkeypatch.setattr(feed, "archive", lambda *a: None)
    asyncio.run(c.cycle(SimpleNamespace(active=fail), None, tmp_path, None))
    assert c.latest["today"]["scopes"]["today"]["coverage"]["webull"] == 2
    assert c.public_retry > feed.time.monotonic()+55


def test_public_archive_survives_missed_futures_pair(tmp_path, monkeypatch):
    c = feed.Collector()
    c.owner = OWNER
    async def active():
        return [DAY]
    async def chains(days):
        return {DAY: ([PUBLIC], Counter(C=1))}
    async def fail(*args):
        raise feed.PairUnavailable
    monkeypatch.setattr(c, "paired", fail)
    monkeypatch.setattr(feed.time, "time", lambda: AT)
    monkeypatch.setattr(feed.time, "time_ns", lambda: int(AT*1e9))
    with pytest.raises(feed.PairUnavailable):
        asyncio.run(c.cycle(SimpleNamespace(active=active, chains=chains), None, tmp_path, None))
    assert chain.book(OWNER, DAY).public[CODE] == PUBLIC and not c.latest
    assert (tmp_path/chain.STORE/OWNER/"public.sqlite3").exists()


def sweep_fixture(monkeypatch, pair_at=AT):
    collector = feed.Collector()
    collector.owner = OWNER
    contract = "CON.F.US.MNQ.H27"

    async def active():
        return [DAY]

    async def chains(days):
        assert days == [DAY]
        return {DAY: ([PUBLIC, replace(PUBLIC, side="P")], Counter(C=1, P=1))}

    async def paired(*args):
        return Quote(641, pair_at), contract, Quote(26145, pair_at)

    monkeypatch.setattr(collector, "paired", paired)
    monkeypatch.setattr(feed.time, "time", lambda: AT)
    monkeypatch.setattr(feed.time, "time_ns", lambda: int(AT*1e9))
    monkeypatch.setattr(feed, "archive", lambda *args: None)
    return collector, SimpleNamespace(active=active, chains=chains, repairs=0, front_ms=320)


def test_public_batch_write_does_not_delay_committed_wall(tmp_path, monkeypatch):
    collector, client = sweep_fixture(monkeypatch)
    started, release = Event(), Event()
    saved = []

    def slow_save(root, owner, chains, received_ns):
        started.set()
        assert release.wait(5)
        saved.append((owner, received_ns))

    monkeypatch.setattr(chain, "public_sweep", slow_save)

    async def check():
        task = asyncio.create_task(collector.cycle(client, None, tmp_path, None))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            async with asyncio.timeout(3):
                while not collector.committed:
                    await asyncio.sleep(.01)
            assert collector.committed["available"] == AT
            assert collector.view(OWNER, "CON.F.US.MNQ.H27", "today", AT)["status"] == "live"
            assert not task.done()
        finally:
            release.set()
            await task

    asyncio.run(check())
    assert saved == [(OWNER, int(AT*1e9))]


@pytest.mark.parametrize("fault", [None, "stale", "skew", "roll", "missing", "recorder"])
def test_expired_pair_gets_one_local_retry_with_unchanged_limits(tmp_path, monkeypatch, fault):
    collector, client = sweep_fixture(monkeypatch, AT-8)
    reads = []

    def latest(status, root, owner):
        reads.append(owner)
        if fault == "recorder":
            raise ValueError("Recorder unavailable")
        contract = "CON.F.US.MNQ.M27" if fault == "roll" else "CON.F.US.MNQ.H27"
        return contract, Quote(26150, AT-(8 if fault == "stale" else 1))

    def quote(root, owner, now, future_at):
        if fault == "missing":
            raise ValueError("Webull unavailable")
        return Quote(642, future_at-(2 if fault == "skew" else .25))

    monkeypatch.setattr(feed, "recorder", latest)
    monkeypatch.setattr(chain, "midpoint", quote)
    cycle = collector.cycle(client, None, tmp_path, None)
    if fault:
        with pytest.raises(feed.PairUnavailable):
            asyncio.run(cycle)
        assert not collector.committed and not collector.latest and not collector.basis.pairs
    else:
        asyncio.run(cycle)
        assert collector.committed["future_at"] == AT-1
        assert collector.committed["qqq_at"] == AT-1.25
        assert collector.committed["spot_source"] == "webull"
        assert list(collector.basis.pairs) == [(AT, 26150/642)]
    assert reads == [OWNER]
    assert chain.book(OWNER, DAY).public[CODE] == PUBLIC


def test_public_batch_failure_is_visible_and_level_commit_is_still_required(tmp_path, monkeypatch):
    collector, client = sweep_fixture(monkeypatch)

    def fail(*args):
        raise sqlite3.OperationalError("busy")

    monkeypatch.setattr(chain, "public_sweep", fail)
    asyncio.run(collector.cycle(client, None, tmp_path, None))
    assert collector.committed and collector.chain_warning and collector.archive_failures == 1
    monkeypatch.setattr(feed, "archive", fail)
    asyncio.run(collector.cycle(client, None, tmp_path, None))
    assert collector.committed is None and collector.storage_warning and collector.archive_failures == 3


def test_close_lists_pages_saves_snapshot_and_backfills_active_distant_strike(tmp_path, monkeypatch):
    closed = session(DAY)[1]+600
    monkeypatch.setattr(wc.time, "time", lambda: closed)
    monkeypatch.setattr(wc.time, "time_ns", lambda: int(closed*1e9))
    monkeypatch.setattr(op, "capacity", lambda _: None)
    monkeypatch.setattr(op, "reference", lambda *args: 641)
    distant = "QQQ261218C00710000"
    requests = []

    class Stop:
        done = False
        def is_set(self):
            return self.done
        def wait(self, delay):
            assert delay < 3 or delay == 30
            if delay == 30:
                self.done = True
            return self.done

    class Response:
        status_code = 200
        def __init__(self, data):
            self.data = data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def json(self):
            return self.data

    class Http:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def get(self, url, params, **kwargs):
            assert not kwargs["allow_redirects"] and not self.trust_env
            requests.append(url)
            if url.endswith(wc.LIST):
                item = dict(symbol=CODE, expiration_date=DAY.isoformat(), option_type="CALL",
                            root_symbol="QQQ", underlying_symbol="QQQ", multiplier="100", strike_price="641")
                if "pagination_key" not in params:
                    return Response(dict(data=[item], pagination_key="next"))
                return Response(dict(data=[dict(item, option_type="PUT", symbol=PUT),
                    dict(item, expiration_date="2026-12-18", symbol=distant, strike_price="710")]))
            if url.endswith(wc.PATH):
                assert set(params["symbols"].split(",")) == {CODE, PUT, distant}
                return Response([raw(), raw(PUT), raw(distant, strike_price="710")])
            assert url.endswith(op.TICKS)
            return Response(dict(symbol=params["symbol"], delay_minutes=0,
                                 result=[dict(time=int(AT*1000), price="1.2", volume="42", side="B")]))

    for mod in (op,wc):
        monkeypatch.setattr(mod, "owner_hash", lambda _: OWNER)
        monkeypatch.setattr(mod, "load_config", lambda *_: dict(app_key="test", app_secret="test"))
    monkeypatch.setattr(wc.requests, "Session", Http)
    wc.scan(Stop(), None, tmp_path, directory=True)
    wc.scan(Stop(), None, tmp_path)
    state = chain.book(OWNER, DAY)
    assert state.closed and len(state.webull) == 3
    op.record(Stop(), None, tmp_path, scanning=True)
    assert len(requests) == 6 and not state.pending
    with closing(sqlite3.connect(tmp_path/op.STORE/OWNER/"options.sqlite3")) as db:
        assert db.execute("SELECT volume,mode FROM prints WHERE symbol=?", (distant,)).fetchone() == (42,"backfill")

    # After a restart the directory is refreshed, but both durable passes
    # are already complete. No snapshot or trade request should repeat.
    chain.book.cache_clear()
    wc.scan(Stop(), None, tmp_path, directory=True)
    wc.scan(Stop(), None, tmp_path)
    recovered = chain.book(OWNER, DAY)
    assert recovered.closed and not recovered.webull and not recovered.receipts["webull"]
    assert distant in recovered.pending
    op.record(Stop(), None, tmp_path, scanning=True)
    assert not recovered.pending
    assert len(requests) == 8 and all(url.endswith(wc.LIST) for url in requests[6:])


def test_partial_closing_restart_fetches_only_holes_and_keeps_unread_trades(tmp_path, monkeypatch):
    state = chain.book(OWNER, DAY)
    state.install({CODE: DAY, PUT: DAY})
    folder = tmp_path/chain.STORE/OWNER
    stamp = int((state.end+90)*1e9)
    now = state.end+600
    chain.save(folder, "webull", "backfill", stamp, [CODE, PUT], {CODE: PRIMARY})
    monkeypatch.setattr(wc, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(wc, "owner_hash", lambda _: OWNER)
    monkeypatch.setattr(wc, "load_config", lambda *_: {})
    calls = []
    def get(http, stop, gate, cfg, endpoint, query):
        calls.append(query["symbols"])
        return [raw(PUT)], int(now*1e9), 1
    monkeypatch.setattr(wc, "get", get)
    stop = SimpleNamespace(is_set=lambda: state.closed, wait=lambda _: pytest.fail("Unexpected delay"))
    wc.scan(stop, None, tmp_path)
    assert calls == [PUT] and set(state.webull) == {PUT}
    assert state.pending[CODE] == (stamp/1e9, 1)
    assert op.Schedule().batch(state, [], now, "backfill") == [CODE, PUT]
    status = json.loads((folder/"snapshots/status.json").read_text())
    assert status["state"] == "closed" and status["resumed"] == status["returned"] == 1
    assert status["contracts"] == 2 and status["remaining"] == 0
    with closing(sqlite3.connect(folder/"webull.sqlite3")) as db:
        assert db.execute("SELECT received_ns FROM batches ORDER BY received_ns").fetchall() == [
            (stamp,), (int(now*1e9),)]


def test_closing_restart_uses_current_list_and_original_post_grace_receipts_only(tmp_path):
    state = chain.Book(DAY)
    state.install({CODE: DAY, PUT: DAY})
    now = state.end+300
    path = tmp_path/"webull.sqlite3"
    distant = "QQQ261218C00710000"
    for t, mode in [(state.end-86400, "backfill"), (state.end+89, "backfill"),
                    (state.end+91, "session"), (now+1, "backfill")]:
        chain.save(tmp_path, "webull", mode, int(t*1e9), [PUT], {PUT: replace(PRIMARY, side="P")})
    chain.save(tmp_path, "webull", "backfill", int((now-2)*1e9), [CODE, distant],
               {CODE: replace(PRIMARY, volume=None), distant: PRIMARY})
    assert chain.closing_progress(path, state, state.universe(), state.end+25) == (set(), {})
    seen, activity = chain.closing_progress(path, state, state.universe(), now)
    assert seen == {CODE} and activity == {CODE: (now-2, 1)}
    assert not state.webull and not state.pending
    chain.save(tmp_path, "webull", "backfill", int(now*1e9), [PUT],
               {PUT: replace(PRIMARY, side="P", volume=0, traded=state.start-1)})
    seen, activity = chain.closing_progress(path, state, state.universe(), now)
    assert seen == {CODE, PUT} and list(activity) == [CODE]
    tomorrow = chain.Book(DAY+timedelta(days=1))
    assert chain.closing_progress(path, tomorrow, [distant], tomorrow.end+500) == (set(), {})


@pytest.mark.parametrize("payload", [b"broken", zlib.compress(b'{"columns":[],"rows":[]}')])
def test_unreadable_closing_progress_falls_back_to_full_pass(tmp_path, payload):
    state = chain.Book(DAY)
    state.install({CODE: DAY, PUT: DAY})
    with closing(chain.connect(tmp_path, "webull")) as db:
        chain.persist(db, tmp_path, [(int((state.end+91)*1e9), "backfill", 2, 2, payload)])
    rotation, status = wc.Rotation(), {}
    rotation.resume(tmp_path/"webull.sqlite3", state, state.end+200, status)
    assert status == {"resume_failed": True}
    assert rotation.next(state, True) == [CODE, PUT]
    assert not state.pending and not state.webull


def test_public_full_archive_continues_valuation_then_recovers(tmp_path, monkeypatch):
    collector, client = sweep_fixture(monkeypatch)
    monkeypatch.setattr(chain, "MAX_BYTES", 4096)
    asyncio.run(collector.cycle(client, None, tmp_path, None))
    assert collector.committed and collector.chain_warning
    assert chain.book(OWNER, DAY).public[CODE] == PUBLIC
    assert feed.health.archives["public"]["state"] == "degraded"
    monkeypatch.setattr(chain, "MAX_BYTES", 1024**2)
    asyncio.run(collector.cycle(client, None, tmp_path, None))
    assert not collector.chain_warning and feed.health.archives["public"]["state"] == "ok"
