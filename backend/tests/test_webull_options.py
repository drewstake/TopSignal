import asyncio
from contextlib import closing
from datetime import date
import json
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest

from app.services import webull_options as op

DAY = date(2026, 12, 16)
HOURS = op.session(DAY)
MS = int(HOURS[0]*1000)+10000
SYMBOL = "QQQ261216C00641000"


def contract(strike=641, day=16, right="C"):
    return dict(symbol=f"QQQ2612{day}{right}{strike*1000:08d}", root_symbol="QQQ",
                underlying_symbol="QQQ", option_type="CALL" if right == "C" else "PUT",
                multiplier="100.000000", strike_price=str(strike), expiration_date=f"2026-12-{day}")


def tick(at=MS, price="1.05", volume="5", side="NB"):
    return dict(time=str(at), price=price, volume=volume, side=side)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(op, "capacity", lambda _: None)
    monkeypatch.setattr(op.time, "time_ns", lambda: int((HOURS[1]+600)*1e9))
    with closing(sqlite3.connect(tmp_path/"data.sqlite3")) as conn:
        op.prepare(conn, tmp_path)
        yield conn


def test_rolling_window_preserves_exact_multiplicity_and_first_observation(db):
    calls = []
    replies = iter([[tick(), tick(), tick(side="NS")], [tick(price="1.050"), tick()],
                    [tick(MS+1), tick(), tick(), tick(), tick(side="NS")]])
    def prints(cfg, symbol, count):
        calls.append(count)
        return next(replies)
    client = SimpleNamespace(prints=prints)
    for mode, expected in (("session", 3), ("session", 0), ("backfill", 2)):
        added, cut, _ = op.poll(db, client, {}, SYMBOL, HOURS, mode)
        assert added == expected and not cut
    assert calls == [1200, 100, 1200]
    assert db.execute("SELECT occurrence,mode FROM prints WHERE trade_ms=? AND side='NB' "
                      "ORDER BY occurrence", (MS,)).fetchall() == [(1,"session"), (2,"session"), (3,"backfill")]
    assert db.execute("SELECT min(received_ns) FROM prints").fetchone() == db.execute(
        "SELECT received_ns FROM polls WHERE id=1").fetchone()


def test_window_expands_and_flags_loss(db):
    calls = []
    def prints(cfg, code, count):
        calls.append(count)
        if len(calls) == 1:
            return [tick()]
        return [tick(MS+2000-i) for i in range(count)]
    client = SimpleNamespace(prints=prints)
    op.poll(db, client, {}, SYMBOL, HOURS, "session")
    assert op.poll(db, client, {}, SYMBOL, HOURS, "session") == (1200, 1, MS+2000)
    assert calls == [1200, 100, 1200]
    assert db.execute("SELECT sum(window_cut) FROM polls").fetchone()[0] == 1


def test_old_prints_excluded_and_invalid_batch_fails_atomically(db):
    rows = [tick(), tick(MS-86400000)]
    client = SimpleNamespace(prints=lambda *_: rows)
    assert op.poll(db, client, {}, SYMBOL, HOURS, "backfill")[0] == 1
    for invalid in (tick(volume="2.3"), tick(price="NaN"), tick(side="bogus"), tick(MS+15)):
        rows[:] = [tick(MS+1), invalid]
        with pytest.raises(ValueError):
            op.poll(db, client, {}, SYMBOL, HOURS, "session")
    assert db.execute("select count(*) from prints").fetchone()[0] == 1
    assert db.execute("select count(*) from polls").fetchone()[0] == 1


def test_paged_chain_limits_expiries_and_strikes(monkeypatch):
    rows = [contract(k, d, r) for d in (18, 17, 16) for r in "CP" for k in range(631,652)]
    rows += [dict(contract(), symbol="SPY261216C00641000"), dict(contract(), multiplier="10")]
    client = op.Client(SimpleNamespace(), Event())
    def get(cfg, path, query):
        assert path == op.CONTRACTS and query["underlying_symbols"] == "QQQ"
        if "pagination_key" not in query:
            return dict(data=rows[:90], pagination_key="next")
        assert query["pagination_key"] == "next"
        return dict(data=rows[90:])
    monkeypatch.setattr(client, "get", get)
    codes = client.contracts({}, DAY, 640.57)
    assert len(codes) == len(set(codes)) == 44
    assert codes[0] == SYMBOL and codes[1] == SYMBOL.replace("C", "P")
    assert all(code.startswith("QQQ261216") for code in codes[:30])
    assert all(code.startswith("QQQ261217") for code in codes[30:])
    monkeypatch.setattr(client, "get", lambda *_: dict(data=rows, pagination_key="same"))
    with pytest.raises(op.FeedFailure, match="incomplete_chain"):
        client.contracts({}, DAY, 641)


def test_requests_fixed_market_data_only_and_throttle(monkeypatch):
    class Reply:
        status_code = 200
        headers = {"Retry-After": "75"}
        result = dict(symbol=SYMBOL, result=[tick()], delay_minutes=0)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def json(self):
            return self.result

    def get(url, **kw):
        assert url == "https://api.webull.com/market-data/options/ticks/list"
        assert not kw["allow_redirects"] and http.trust_env is False
        assert kw["params"] == dict(category="US_OPTION", symbol=SYMBOL, count="100")
        assert kw["headers"]["x-access-token"] == "test" and "fixture" not in str(kw)
        return Reply()
    http = SimpleNamespace(get=get)
    client = op.Client(http, SimpleNamespace(wait=lambda _: False))
    cfg = dict(app_key="key", app_secret="fixture", access_token="test")
    assert client.prints(cfg, SYMBOL, 100) == [tick()]
    assert client.ready > op.time.monotonic()
    for override in ({"delay_minutes": 15}, {"delay_minutes": None}, {"symbol": "unmatched"}):
        Reply.result = dict(symbol=SYMBOL, result=[tick()], delay_minutes=0) | override
        with pytest.raises(op.FeedFailure, match="unverified_feed"):
            client.prints(cfg, SYMBOL, 100)
    Reply.status_code = 429
    with pytest.raises(op.FeedFailure, match="http_429"):
        client.prints(cfg, SYMBOL, 100)
    assert client.ready >= op.time.monotonic()+74
    with pytest.raises(ValueError):
        client.get(cfg, "/other", {})


def test_after_close_is_one_replay_and_restart_is_idempotent(tmp_path, monkeypatch, db):
    owner = "a"*64
    folder = tmp_path/op.PURPOSE/owner
    folder.mkdir(parents=True)
    with closing(sqlite3.connect(folder/"qqq.sqlite3")) as etf, etf:
        etf.execute("create table events(received_ns,price,bid,ask)")
        etf.execute("insert into events values(?, '641', null, null)", (int((HOURS[1]+60)*1e9),))
    monkeypatch.setattr(op, "owner_hash", lambda _: owner)
    monkeypatch.setattr(op, "load_config", lambda *_: {})
    monkeypatch.setattr(op.time, "time", lambda: HOURS[1]+600)
    monkeypatch.setattr(op.Client, "contracts", lambda *args: [SYMBOL])
    monkeypatch.setattr(op.Client, "prints", lambda *args: [tick(),tick()])
    class Stop:
        done = False
        def is_set(self):
            return self.done
        def wait(self, delay):
            assert delay == 30
            self.done = True
    for expected in [2, 0]:
        op.record(Stop(), tmp_path/"cred", tmp_path)
        health = json.loads((tmp_path/op.STORE/owner/"status.json").read_bytes())
        assert health["state"] == "closed" and health["inserted"] == expected
        assert health["anchor"] == 641 and health["mode"] == "backfill"


def test_no_offhost_capture(monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_ENV", "development")
    monkeypatch.setattr(op, "record", lambda *_: pytest.fail("network capture"))
    asyncio.run(op.supervise())
