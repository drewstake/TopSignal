"""Socket isolation and reconnect tests. No external calls or real credentials."""
from datetime import date
import json
from threading import Event
import time
from types import SimpleNamespace

import pytest

from app.services import context_feed as feed, context_stream as stream, webull_tape as tape
from app.services.qqq_health import Endpoint
from app.services.qqq_levels import session

OWNER = "a"*64
OPEN, CLOSE = session(date(2026, 12, 23))
AT = OPEN+3600
PRIMARY = (OWNER, "primary-identifier")


@pytest.fixture
def inbox(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail("Unexpected network request")
    monkeypatch.setattr(tape.mqtt, "Client", denied)
    monkeypatch.setattr(tape, "request", denied)
    monkeypatch.setattr(tape, "owner_hash", lambda root: OWNER)
    monkeypatch.setattr(tape, "load_config", lambda path, owner: dict(app_key="fixture"))
    monkeypatch.setattr(tape.telemetry, "stream", dict(quote=AT, tick=AT))
    monkeypatch.setattr(stream, "time", SimpleNamespace(time=lambda: AT, time_ns=lambda: int(AT*1e9)))
    monkeypatch.setattr(feed, "connection", PRIMARY)
    monkeypatch.setattr(feed, "auxiliary", {})
    return feed.Inbox(OWNER)


def tick(symbol, *, dup=False, at=AT):
    raw = tape.MESSAGES["Tick"](basic=dict(symbol=symbol, timestamp=str(int(at*1000))),
                                price="125.25", volume="40", time=str(int(at*1000)))
    return SimpleNamespace(topic="tick", payload=raw.SerializeToString(), dup=dup)


def test_receiver_enforces_separate_traffic_and_bounds_loss(inbox, monkeypatch):
    monkeypatch.setattr(stream, "time", SimpleNamespace(time_ns=lambda: int(AT+4)*10**9))
    receiver = stream.Receiver(inbox)
    for symbol in (*feed.BASKET, "QQQ", "OTHER"):
        receiver.receive(None, None, tick(symbol))
    receiver.receive(None, None, tick("SPY", dup=True))
    receiver.receive(None, None, SimpleNamespace(topic="quote", payload=b"\xff"))
    receiver.receive(None, None, SimpleNamespace(topic="notice", payload=b'{"type":1001,"drop":2}'))
    receiver.receive(None, None, SimpleNamespace(topic="notice", payload=b'{"type":"status","drop":0}'))
    assert receiver.rejected == 3 and receiver.heartbeat == AT+4
    assert receiver.reported_drops == 2 and receiver.dropped == 0
    assert receiver.latency.snapshot()["tick"] == dict(count=9, late=9, max_ms=4000, last_ms=4000)
    assert [s for _, s, _, _ in inbox.drain()] == list(feed.BASKET)
    assert not receiver.quote and receiver.tick == AT+4
    for _ in range(inbox.basket.maxsize+1):
        inbox.push(("tick", "NVDA", AT, ()), auxiliary=True)
    inbox.push(("quote", "QQQ", AT, ()))
    assert inbox.dropped == 1
    inbox.reset_basket()
    assert inbox.dropped == inbox.basket.maxsize+1
    assert list(inbox.drain()) == [("quote", "QQQ", AT, ())]


def test_regional_silence_and_individual_repair(inbox, monkeypatch):
    receiver = stream.Receiver(inbox)
    receiver.since = OPEN-300
    receiver.heartbeat = OPEN
    assert receiver.missing(OPEN-1) == receiver.missing(OPEN+29) == []
    with pytest.raises(tape.FeedFailure, match="stream_silent"):
        receiver.missing(OPEN+30)
    receiver.quote = receiver.tick = AT
    receiver.activity = {(s, k): AT for s in feed.BASKET for k in ("quote", "tick")}
    receiver.activity["NVDA", "tick"] = AT-45
    assert receiver.missing(AT) == ["NVDA"]
    receiver.heartbeat = CLOSE
    assert receiver.missing(CLOSE+120) == []
    with pytest.raises(tape.FeedFailure, match="heartbeat_timeout"):
        receiver.missing(CLOSE+151)
    calls = []
    monkeypatch.setattr(tape, "enroll", lambda *args, **kwargs: calls.append(args[2:]) or True)
    stream._subscribe(Event(), {}, "new", PRIMARY, ["NVDA"])
    assert calls == [("new", ["NVDA"], "US_STOCK")]
    monkeypatch.setattr(feed, "connection", (OWNER, "replacement"))
    with pytest.raises(tape.FeedFailure, match="primary_changed"):
        stream._subscribe(Event(), {}, "new", PRIMARY, feed.BASKET)
    assert len(calls) == 1


def test_connect_retry_has_unique_sessions_and_never_modifies_qqq(inbox, monkeypatch, tmp_path):
    gate = Endpoint(300, 48)
    monkeypatch.setattr(tape, "subscribe", gate)
    # No wall-clock delay between fixture starts.
    monkeypatch.setattr(gate, "clock", iter(range(100)).__next__)
    clients, calls, waits = [], [], []
    ready = Event()
    deadline = time.monotonic()+5
    stop = Event()

    class Client:
        def __init__(self, version, **kw):
            assert kw["transport"] == "websockets" and not kw["reconnect_on_failure"]
            self.id = kw["client_id"]
            self.connected = False
            self.pumped = Event()
            clients.append(self)
        def username_pw_set(self, key, password):
            assert key == "fixture"
        def tls_set(self):
            self.secure = True
        def ws_set_options(self, path):
            assert path == "/mqtt"
        def connect(self, host, port, keepalive):
            assert self.secure and (host, port, keepalive) == ("data-api.webull.com", 8883, 30)
            self.connected = True
        def is_connected(self):
            return self.connected
        def loop(self, timeout):
            self.pumped.set()
            if time.monotonic() >= deadline:
                pytest.fail("Auxiliary enrollment did not complete")
            ready.wait(.01)
            if feed.auxiliary["state"] == "subscribed":
                self.on_message(self, None, tick("AAPL"))
                if len(clients) == 1:
                    return 1
                stop.set()
            return 0
        def disconnect(self):
            self.connected = False

    def request(cfg, path, body):
        assert path == tape.SUBSCRIBE and clients[-1].pumped.wait(1)
        assert body["session_id"] == clients[-1].id != PRIMARY[1]
        calls.append(body)
        if body["category"] == "US_ETF":
            ready.set()

    def wait(delay):
        assert feed.auxiliary["state"] == "degraded"
        assert not list(inbox.drain())
        ready.clear()
        waits.append(delay)
        if len(waits) > 1:
            pytest.fail("Expected only one disconnect")

    monkeypatch.setattr(tape.mqtt, "Client", Client)
    monkeypatch.setattr(tape, "request", request)
    monkeypatch.setattr(stop, "wait", wait)
    stream.run(stop, tmp_path, tmp_path, inbox)
    assert len({client.id for client in clients}) == 2
    assert gate.total == len(calls) == 4 and not gate.errors
    for i in (0, 2):
        assert calls[i]["symbols"] == list(stream.STOCKS) and calls[i]["category"] == "US_STOCK"
        assert calls[i+1]["symbols"] == ["SPY"] and calls[i+1]["category"] == "US_ETF"
    assert all(c["sub_types"] == ["QUOTE", "TICK"] for c in calls)
    assert waits == [5] and not any(c.connected for c in clients)
    assert feed.connection == PRIMARY
    assert feed.auxiliary["generation"] == feed.auxiliary["failures"] == 1
    assert feed.auxiliary["state"] == "stopped"
    assert "fixture" not in json.dumps(feed.auxiliary) and OWNER not in json.dumps(feed.auxiliary)


def test_qqq_priority_owner_binding_and_rejected_socket_backoff(inbox, monkeypatch, tmp_path):
    stop = Event()
    waits = []
    attempts = []
    monkeypatch.setattr(feed, "connection", None)

    def attempt(*args):
        attempts.append(args[3])
        if len(attempts) <= 2:
            raise RuntimeError("private body")
        raise tape.FeedFailure("http_429", 90)

    def wait(delay):
        waits.append(delay)
        if len(waits) <= 2:
            assert not attempts and feed.auxiliary["state"] == "waiting"
            feed.connection = ("other", "socket") if len(waits) == 1 else PRIMARY
        else:
            assert feed.auxiliary["state"] == "degraded" and "private" not in json.dumps(feed.auxiliary)
            if len(waits) >= 5:
                stop.set()

    monkeypatch.setattr(stream, "_stream", attempt)
    monkeypatch.setattr(stop, "wait", wait)
    stream.run(stop, tmp_path, tmp_path, inbox)
    assert attempts == [PRIMARY]*3 and waits == [1, 1, 5, 10, 90]
    assert feed.auxiliary["generation"] == 0 and feed.auxiliary["failures"] == 3
    assert feed.connection == PRIMARY


def test_primary_watch_ignores_heartbeat_and_yields_after_one_repair(inbox):
    receiver = stream.Receiver(inbox)
    tape.telemetry.stream = dict(quote=OPEN-120, tick=OPEN-240, heartbeat=OPEN+5)
    assert not receiver.protect_primary(PRIMARY, OPEN-1)
    assert not receiver.protect_primary(PRIMARY, OPEN+4.9)
    assert receiver.protect_primary(PRIMARY, OPEN+5)
    assert not receiver.protect_primary(PRIMARY, OPEN+8.9)
    with pytest.raises(tape.FeedFailure, match="primary_silent"):
        receiver.protect_primary(PRIMARY, OPEN+9)
    tape.telemetry.stream["tick"] = OPEN+6
    assert not receiver.protect_primary(PRIMARY, OPEN+10)
    with pytest.raises(tape.FeedFailure, match="primary_silent"):
        receiver.protect_primary(PRIMARY, OPEN+11)
    tape.telemetry.stream["quote"] = OPEN+14
    with pytest.raises(tape.FeedFailure, match="basket_displaced"):
        receiver.protect_primary(PRIMARY, OPEN+14)
    receiver.activity = {("NVDA", "quote"): OPEN+10, ("SPY", "tick"): OPEN+11}
    assert not receiver.protect_primary(PRIMARY, OPEN+14)
    tape.telemetry.stream["quote"] = OPEN+20
    with pytest.raises(tape.FeedFailure, match="basket_displaced"):
        receiver.protect_primary(PRIMARY, OPEN+20)
    assert not receiver.protect_primary(PRIMARY, CLOSE+300)


def test_session_rechecked_after_subscription_gate(inbox, monkeypatch):
    gate = Endpoint(300, 48)
    monkeypatch.setattr(tape, "subscribe", gate)
    def change(stop):
        feed.connection = (OWNER, "new")
        return True
    monkeypatch.setattr(gate, "admit", change)
    with pytest.raises(tape.FeedFailure, match="primary_changed"):
        tape.enroll(Event(), {}, PRIMARY[1], ["QQQ"], "US_ETF", primary=PRIMARY)


def test_auxiliary_checks_owner_and_honors_shared_retry_fence(inbox, monkeypatch, tmp_path):
    monkeypatch.setattr(tape, "owner_hash", lambda root: "different")
    with pytest.raises(tape.FeedFailure, match="owner_changed"):
        stream._stream(Event(), tmp_path, tmp_path, PRIMARY, stream.Receiver(inbox), {})
    gate = Endpoint(300, 48)
    monkeypatch.setattr(tape, "subscribe", gate)
    monkeypatch.setattr(gate, "clock", lambda: AT)
    def limited(cfg, path, body):
        raise tape.FeedFailure("http_429", 70)
    monkeypatch.setattr(tape, "request", limited)
    with pytest.raises(tape.FeedFailure, match="http_429"):
        stream._subscribe(Event(), {}, "other", PRIMARY, feed.BASKET)
    assert gate.total == gate.throttles == gate.errors == 1
    assert gate.paused_until == AT+70 and feed.connection == PRIMARY


def test_silenced_primary_gets_its_own_one_shot_repair_and_long_cooldown(inbox, monkeypatch, tmp_path):
    stop = Event()
    now = AT
    tape.telemetry.stream = dict(quote=AT-4)
    monkeypatch.setattr(stream.time, "time", lambda: now)
    attempts, calls, waits = [], [], []
    repaired = Event()
    deadline = time.monotonic()+5
    gate = Endpoint(300, 48)
    monkeypatch.setattr(gate, "clock", iter(range(1000)).__next__)
    monkeypatch.setattr(tape, "subscribe", gate)

    class Client:
        def __init__(self, cfg, sid, receive):
            self.id, self.closed = sid, False
            attempts.append(self)
        def is_connected(self):
            return not self.closed
        def loop(self, timeout):
            nonlocal now
            if time.monotonic() >= deadline:
                pytest.fail("Timed out waiting for guard")
            if feed.auxiliary.get("since") and not repaired.is_set():
                now = tape.telemetry.stream["quote"]+5
            if repaired.wait(.005):
                now = tape.telemetry.stream["quote"]+9
            return 0
        def disconnect(self):
            self.closed = True

    def request(cfg, path, body):
        calls.append(body)
        if body["symbols"] == ["QQQ"]:
            assert body["session_id"] == PRIMARY[1] and body["category"] == "US_ETF"
            repaired.set()
        else:
            assert body["session_id"] == attempts[-1].id

    def wait(delay):
        nonlocal now
        waits.append(delay)
        if len(waits) == 1:
            assert not attempts and feed.auxiliary["state"] == "waiting"
        else:
            assert attempts[-1].closed and feed.auxiliary["reason"] == "primary_silent"
        now += delay
        tape.telemetry.stream["quote"] = now
        repaired.clear()
        if len(waits) == 4:
            stop.set()

    monkeypatch.setattr(stop, "wait", wait)
    monkeypatch.setattr(tape, "connect", lambda client, stop: True)
    monkeypatch.setattr(tape, "stream_client", Client)
    monkeypatch.setattr(tape, "request", request)
    stream.run(stop, tmp_path, tmp_path, inbox)
    assert gate.total == len(calls) == 9
    assert sum(c["symbols"] == ["QQQ"] for c in calls) == 3
    assert waits == [1, 900, 1800, 3600]
    assert feed.connection == PRIMARY
    assert feed.auxiliary["primary_repairs"] == feed.auxiliary["cooldowns"] == 3
