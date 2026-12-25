import asyncio
import json
import sqlite3
import threading
from datetime import date
from types import SimpleNamespace

from cryptography.fernet import Fernet
import pytest

from app.services import webull_tape as tape
from tools import provision_webull as setup

OWNER = "c"*64
CFG = dict(purpose=tape.PURPOSE, owner=OWNER, app_key="test-key", app_secret="test-secret")
BASIC = dict(symbol="QQQ", timestamp="1797434112345", instrument_id="99", trading_session="RTH")


def credential(tmp_path, monkeypatch):
    key = Fernet.generate_key()
    monkeypatch.setenv("CREDENTIALS_ENCRYPTION_KEY", key.decode())
    path = tmp_path/"config"
    path.write_bytes(Fernet(key).encrypt(json.dumps(CFG).encode()))
    return path


def message(kind, **kwargs):
    return SimpleNamespace(topic=kind, payload=tape.MESSAGES[kind.title()](basic=BASIC, **kwargs).SerializeToString())


def test_feed_sealed_for_owner_only(tmp_path, monkeypatch):
    path = credential(tmp_path, monkeypatch)
    assert tape.load_config(path, OWNER) == CFG
    with pytest.raises(ValueError):
        tape.load_config(path, "d"*64)
    with pytest.raises(ValueError):
        tape.request(CFG, "/other")


def test_webull_body_signature_and_rejection(monkeypatch):
    class Reply:
        status_code = 403
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def check(self, method, url, **kw):
        assert not self.trust_env and not kw["allow_redirects"]
        assert method == "POST" and url == "https://api.webull.com/market-data/streaming/subscribe"
        assert kw["data"] == b'{"symbols":["QQQ"]}'
        hdr = kw["headers"]
        assert hdr["x-access-token"] == "fixture"
        assert "test-secret" not in str(kw)
        assert hdr["x-signature"] != tape.headers(CFG, {}, hdr["x-timestamp"],
                                                   hdr["x-signature-nonce"], path=tape.SUBSCRIBE)["x-signature"]
        return Reply()

    monkeypatch.setattr(tape.requests.Session, "request", check)
    with pytest.raises(tape.FeedFailure, match="^http_403$"):
        tape.request(dict(CFG, access_token="fixture"), tape.SUBSCRIBE, {"symbols": ["QQQ"]})


def test_verification_is_interactive_only(monkeypatch):
    cfg = CFG.copy()
    monkeypatch.setattr(setup, "request", lambda *_: {"token_check_enabled": False})
    setup.authenticate(cfg)
    assert "access_token" not in cfg
    steps = iter([{"token_check_enabled": True}, {"status": "PENDING", "token": "pending"},
                  {"status": "NORMAL", "token": "verified"}])
    monkeypatch.setattr(setup, "request", lambda *_: next(steps))
    monkeypatch.setattr(setup.time, "sleep", lambda _: None)
    setup.authenticate(cfg)
    assert cfg["access_token"] == "verified"


def test_capture_uses_one_tls_stream_and_drains_on_stop(tmp_path, monkeypatch):
    path = credential(tmp_path, monkeypatch)
    stop = threading.Event()
    health = dict(tick=0, quote=0, rejected=0, uncommitted=0)
    calls = []

    class Client:
        connected = False
        def __init__(self, version, **kw):
            self.id = kw["client_id"]
            assert kw["transport"] == "websockets"
        def username_pw_set(self, key, password):
            assert key == CFG["app_key"] and password != CFG["app_secret"]
        def tls_set(self):
            self.tls = True
        def ws_set_options(self, path):
            assert path == "/mqtt"
        def connect(self, host, port, keepalive):
            assert self.tls and host == "data-api.webull.com" and port == 8883
        def is_connected(self):
            return self.connected
        def loop(self, timeout):
            if not self.connected:
                self.connected = True
                return 0
            assert calls == [dict(session_id=self.id, symbols=["QQQ"], category="US_ETF",
                                  sub_types=["QUOTE", "TICK"])]
            def emit(msg):
                self.on_message(self, None, msg)
            emit(message("quote", bids=[dict(price="611.01", size="100")],
                         asks=[dict(price="611.04", size="80")]))
            trade = message("tick", price="611.035", volume="50", time="1797434112340", side="B")
            emit(trade)
            emit(trade)  # identical messages have no unique exchange ID
            emit(message("tick", price="nan", volume="50"))
            emit(SimpleNamespace(topic="quote", payload=b"\xff"))
            emit(SimpleNamespace(topic="notice", payload=b'{"type":"status","drop":2}'))
            stop.set()
            return 0
        def disconnect(self):
            self.connected = False

    def subscribe(cfg, route, payload):
        assert route == tape.SUBSCRIBE and cfg == CFG
        calls.append(payload)

    monkeypatch.setattr(tape.mqtt, "Client", Client)
    monkeypatch.setattr(tape, "request", subscribe)
    monkeypatch.setattr(tape, "MIN_FREE", 0)
    tape.stream(stop, path, OWNER, tmp_path, health)
    assert health["tick"] == 2 and health["quote"] == 1 and health["uncommitted"] == 0
    assert health["rejected"] == 2 and health["provider_drop"] == 2
    db = sqlite3.connect(tmp_path/"qqq.sqlite3")
    try:
        assert db.execute("select bid, bid_size, ask, ask_size from events where id=1").fetchone() == (
            "611.01", "100", "611.04", "80")
        assert db.execute("select provider_time, trade_time, price, volume, side from events where id=2").fetchone() == (
            BASIC["timestamp"], "1797434112340", "611.035", "50", "B")
        assert db.execute("select count(distinct capture),count(*) from events where received_ns>0").fetchone() == (1, 3)
    finally:
        db.close()


def test_reject_other_symbols_and_low_disk(tmp_path, monkeypatch):
    other = tape.MESSAGES["Tick"](basic=dict(BASIC, symbol="SPY"), price="1", volume="2")
    with pytest.raises(ValueError):
        tape.decode("tick", other.SerializeToString(), 1)
    monkeypatch.setattr(tape, "MIN_FREE", 10**20)
    with pytest.raises(tape.FeedFailure, match="low_disk"):
        tape.capacity(tmp_path)


def test_dedicated_tape_filters_basket_and_measures_qqq_latency(monkeypatch):
    inbox = tape.context_feed.Inbox(OWNER)
    monkeypatch.setattr(tape.context_feed, "active", inbox)
    monkeypatch.setattr(tape.telemetry, "stream", {})
    stamp = int(BASIC["timestamp"])*1_000_000
    times = iter(stamp+delay for delay in (0, 3_000_000_000, 3_100_000_000, 4_000_000_000))
    monkeypatch.setattr(tape, "time", SimpleNamespace(time_ns=lambda: next(times)))
    batch = tape.Batch(dict(rejected=0), OWNER)
    other = tape.MESSAGES["Tick"](basic=dict(BASIC, symbol="SPY"), price="1", volume="2")
    batch.receive(None, None, SimpleNamespace(topic="tick", payload=other.SerializeToString()))
    assert not batch.rows and batch.health["rejected"] == 1
    trade = message("tick", price="611", volume="20")
    batch.receive(None, None, trade)
    original = batch.latency.snapshot()
    trade.dup = True
    batch.receive(None, None, trade)
    batch.receive(None, None, message("quote", bids=[dict(price="600", size="5")]))
    # Keep original raw tape semantics. Only the observer ignores MQTT retransmits.
    assert len(batch.rows) == 3
    assert [(k, s) for k, s, _, _ in inbox.drain()] == [("tick", "QQQ"), ("quote", "QQQ")]
    assert original["tick"] == dict(count=1, late=0, max_ms=3000, last_ms=3000)
    assert batch.latency.snapshot()["tick"] == dict(count=2, late=1, max_ms=3100, last_ms=3100)
    assert batch.latency.snapshot()["quote"] == dict(count=1, late=1, max_ms=4000, last_ms=4000)
    assert tape.Batch({}, OWNER).latency.snapshot()["quote"]["count"] == 0


@pytest.mark.parametrize("day", [date(2026, 12, 17), date(2026, 12, 24)])
def test_silent_subscription_reconnects_only_during_equity_hours(day):
    opening, close = tape.session(day)
    subscribed = opening - 900
    health = dict(last_quote_ns=int((opening-300)*1e9), last_tick_ns=int((opening-301)*1e9))
    tape.check_activity(health, subscribed, opening-1)
    with pytest.raises(tape.FeedFailure, match="stream_silent"):
        tape.check_activity(health, subscribed, opening)
    tape.check_activity(health, opening, opening+29)
    with pytest.raises(tape.FeedFailure, match="stream_silent"):
        tape.check_activity({}, opening, opening+30)
    for kind in ("quote", "tick"):
        tape.check_activity({**health, "last_"+kind+"_ns": int(opening*1e9)}, subscribed, opening+5)
    tape.check_activity(health, subscribed, close-tape.EQUITY_CLOSE_LEAD)
    tape.check_activity(health, subscribed, opening+86400*2)


def test_disabled_off_host(monkeypatch, tmp_path):
    monkeypatch.setenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", str(tmp_path/"status.json"))
    monkeypatch.setenv("TOPSIGNAL_ENV", "development")
    monkeypatch.setattr(tape, "record", lambda *_: pytest.fail("connected outside production"))
    asyncio.run(tape.supervise())


def test_archive_page_limit_and_recovery_keep_live_delivery(tmp_path, monkeypatch):
    health = dict(tick=0, quote=0, rejected=0, uncommitted=0)
    batch = tape.Batch(health, OWNER)
    quotes = []
    monkeypatch.setattr(tape.quotes, "append", lambda _, row: quotes.append(row))
    monkeypatch.setattr(tape, "MAX_BYTES", 4096)
    with tape.ThreadPoolExecutor(max_workers=1) as worker:
        for i in range(3):
            if i == 2:
                monkeypatch.setattr(tape, "MAX_BYTES", 2**20)
                batch.retry_at = 0
            batch.receive(None, None, message("quote", bids=[dict(price="611.01", size="100")],
                                              asks=[dict(price="611.04", size="80")]))
            batch.submit(tmp_path, worker, drain=True)
            assert len(quotes) == i+1
            if i < 2:
                assert health["archive_error"] and health["quote"] == 0
                assert health["last_data_ns"] and not health.get("last_commit")
    batch.close()
    assert health["quote"] == 1 and health["uncommitted"] == 2
    assert not health["archive_error"] and health["last_commit"]
    assert tape.telemetry.archives["tape"]["state"] == "ok"
