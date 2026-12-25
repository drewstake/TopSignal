"""Dedicated QQQ Level 1 capture. Basket traffic stays on its own connection."""
import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from uuid import uuid4

from cryptography.fernet import Fernet
from google.protobuf import descriptor_pb2, message_factory
from google.protobuf.message import DecodeError
import paho.mqtt.client as mqtt
import requests

from . import context_feed
from .collection_diagnostics import error_fields
from .probabilistic_shadow import cache_root
from .public_qqq import retry_delay
from .qqq_health import health as telemetry, status_json, subscribe
from .qqq_levels import EQUITY_CLOSE_LEAD, TRADING_TZ, session
from .webull_qqq import HOST, headers

SUBSCRIBE = "/market-data/streaming/subscribe"
PURPOSE = "webull-qqq-tape-v1"
MAX_BYTES = 8 * 1024**3
MIN_FREE = 10 * 1024**3


def http_delay(status, headers):
    value = headers.get("Retry-After")
    delay = retry_delay(value) if value is not None else 0
    if status == 429:
        return max(60, delay)
    if status == 403:
        return max(300, delay)
    return max(.5, delay) if status >= 500 or status in (401, 408) else delay


def request(config, path, payload=None):
    if path not in {SUBSCRIBE, "/openapi/config", "/auth/tokens/create", "/auth/tokens/check"}:
        raise ValueError("Unsupported Webull operation")
    raw = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else None
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    signed = headers(config, {}, stamp, uuid4().hex, path=path, body=raw)
    signed["Content-Type"] = "application/json"
    with requests.Session() as http:
        http.trust_env = False
        with http.request("GET" if raw is None else "POST", "https://"+HOST+path,
                          headers=signed, data=raw, allow_redirects=False, timeout=(3, 5)) as reply:
            if reply.status_code != 200:
                if path == SUBSCRIBE:
                    raise FeedFailure("http_"+str(int(reply.status_code)),
                                      http_delay(reply.status_code, getattr(reply, "headers", {})),
                                      **error_fields(reply))
                raise FeedFailure("http_"+str(int(reply.status_code)))
            return None if path == SUBSCRIBE else reply.json()


class FeedFailure(Exception):
    """Only internal labels and HTTP status codes are suitable for health output."""
    def __init__(self, label, retry=0, **fields):
        super().__init__(label)
        self.retry = retry
        self.fields = fields


def owner_hash(root):
    health = root/"depth-recordings-v1"/"recording-health.json"
    owner = status_json(health)["owner_hash"]
    if not re.fullmatch("[a-f0-9]{64}", owner):
        raise ValueError("Invalid recorder owner")
    return owner


def load_config(path, owner):
    cipher = Fernet(os.environ["CREDENTIALS_ENCRYPTION_KEY"].encode("ascii"))
    cfg = json.loads(cipher.decrypt(path.read_bytes()))
    if (cfg["purpose"] != PURPOSE or cfg["owner"] != owner
            or not all(isinstance(cfg[k], str) and cfg[k].strip() for k in ("app_key", "app_secret"))):
        raise ValueError("Invalid tape credential")
    return cfg


def _schema():
    # Wire field numbers from Webull Market Data API / Data Streaming API.
    # Declare only the Level 1 projection. Protobuf skips unknown fields.
    file = descriptor_pb2.FileDescriptorProto(name="webull_l1.proto", syntax="proto3")
    for name, fields in (
        ("Basic", "symbol instrument_id timestamp trading_session"),
        ("Level", "price size"),
        ("Quote", "basic:Basic asks:Level bids:Level"),
        ("Tick", "basic:Basic time price volume side"),
    ):
        msg = file.message_type.add(name=name)
        for number, spec in enumerate(fields.split(), 1):
            field, _, kind = spec.partition(":")
            f = msg.field.add(name=field, number=number)
            f.label = f.LABEL_REPEATED if kind == "Level" else f.LABEL_OPTIONAL
            f.type = f.TYPE_MESSAGE if kind else f.TYPE_STRING
            if kind:
                f.type_name = "."+kind
    return message_factory.GetMessages([file])


MESSAGES = _schema()


def numeric(value, *, zero=False):
    if not re.fullmatch(r"[0-9]{1,14}(\.[0-9]{1,12})?", value) or (not zero and float(value) == 0):
        raise ValueError("Invalid market value")
    return value


def decode(topic, raw, received_ns):
    if topic not in ("quote", "tick") or len(raw) > 65536:
        raise ValueError("Unexpected message")
    msg = MESSAGES[topic.title()].FromString(raw)
    info = msg.basic
    if info.symbol != "QQQ" or not info.timestamp:
        raise ValueError("Unmatched message")
    values = [received_ns, topic, info.timestamp, info.instrument_id, info.trading_session]
    if topic == "tick":
        values += [msg.time, numeric(msg.price), numeric(msg.volume), msg.side, None, None, None, None]
    else:
        if not (msg.asks or msg.bids):
            raise ValueError("Empty quote")
        values += [None]*4
        for levels in (msg.bids, msg.asks):
            if levels:
                values += [numeric(levels[0].price, zero=True), numeric(levels[0].size, zero=True)]
            else:
                values += [None, None]
    if any(isinstance(x, str) and len(x) > 64 for x in values):
        raise ValueError("Oversized field")
    return tuple(values)


def notice_drops(raw):
    if len(raw) > 65536:
        raise ValueError("Oversized notice")
    notice = json.loads(raw)
    if str(notice.get("type")) in {"status", "1001"}:
        return max(0, int(notice.get("drop", 0)))


class Latency:
    """Fixed-size provider-to-callback timings for one connection, before disk I/O."""
    def __init__(self):
        self.values = {kind: dict(count=0, late=0, max_ms=0, last_ms=None) for kind in ("quote", "tick")}

    def observe(self, row):
        received, kind, stamp = row[:3]
        # Timing diagnostics must never prevent a message from reaching the tape.
        if not stamp.isascii() or not stamp.isdigit() or len(stamp) != 13:
            return
        age = received-int(stamp)*1_000_000
        if age < 0:
            return
        self.record(kind, age/1e6)

    def record(self, kind, age_ms):
        metrics = self.values[kind]
        metrics["count"] += 1
        metrics["late"] += int(age_ms > 3000)
        metrics["last_ms"] = round(age_ms, 3)
        metrics["max_ms"] = max(metrics["max_ms"], metrics["last_ms"])

    def snapshot(self):
        return {k: v.copy() for k, v in self.values.items()}


def capacity(folder):
    if shutil.disk_usage(folder).free < MIN_FREE:
        raise FeedFailure("low_disk")


def prepare(db, folder):
    capacity(folder)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    page = db.execute("PRAGMA page_size").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={MAX_BYTES//page}")
    db.execute("""CREATE TABLE IF NOT EXISTS events(
        id INTEGER PRIMARY KEY, capture TEXT NOT NULL, received_ns INTEGER NOT NULL,
        kind TEXT NOT NULL, provider_time TEXT, instrument TEXT, session TEXT,
        trade_time TEXT, price TEXT, volume TEXT, side TEXT,
        bid TEXT, bid_size TEXT, ask TEXT, ask_size TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS by_receipt ON events(received_ns)")


class QuoteWindow:
    """Latest decoded quotes in receipt order, isolated by owner and connection."""
    def __init__(self):
        self.lock = threading.Lock()
        self.owner = None
        self.rows = deque(maxlen=64)

    def reset(self, owner):
        with self.lock:
            self.owner = owner
            self.rows.clear()

    def append(self, owner, row):
        with self.lock:
            if owner == self.owner:
                self.rows.appendleft(row)

    def recent(self, owner):
        with self.lock:
            return tuple(self.rows) if self.owner == owner else ()


quotes = QuoteWindow()


class Batch:
    def __init__(self, health, owner=None):
        self.rows = []
        self.health = health
        self.owner = owner
        self.capture = uuid4().hex
        self.activity = {}
        self.pending = deque()
        self.latency = Latency()
        self.retry_at = 0.
        self.db = None

    def receive(self, client, userdata, msg):
        received = time.time_ns()
        try:
            if msg.topic == "notice":
                dropped = notice_drops(msg.payload)
                if dropped is not None:
                    self.health["provider_drop"] = dropped
                    self.health["heartbeat"] = received/1e9
                return
            if msg.topic == "echo":
                return
            row = decode(msg.topic, msg.payload, received)
            self.rows.append((self.capture, *row))
            self.activity["last_"+msg.topic+"_ns"] = received
            self.health["last_data_ns"] = received
            telemetry.stream = {**telemetry.stream, msg.topic: received/1e9}
            if msg.topic == "quote":
                quotes.append(self.owner, (row[9], row[11], row[2], received))
            self.latency.observe(row)
            if not getattr(msg, "dup", False):
                context_feed.offer(self.owner, msg.topic, "QQQ", received/1e9, row)
        except (ValueError, TypeError, DecodeError, AttributeError, OverflowError):
            self.health["rejected"] += 1

    def flush(self, db, rows):
        started = time.monotonic()
        try:
            if isinstance(db, Path):
                if started < self.retry_at:
                    self.health["uncommitted"] += len(rows)
                    return
                if self.db is None:
                    db.mkdir(parents=True, exist_ok=True)
                    self.db = sqlite3.connect(db/"qqq.sqlite3", timeout=1, check_same_thread=False)
                    prepare(self.db, db)
                else:
                    capacity(db)
                db = self.db
            for attempt in range(2):
                try:
                    with db:
                        db.executemany("""INSERT INTO events(capture,received_ns,kind,provider_time,instrument,
                            session,trade_time,price,volume,side,bid,bid_size,ask,ask_size)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
                    break
                except sqlite3.OperationalError as exc:
                    if attempt or (getattr(exc, "sqlite_errorcode", 0) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    time.sleep(.05)
        except Exception as exc:
            self.health["uncommitted"] += len(rows)
            self.health["archive_error"] = type(exc).__name__
            telemetry.archive("tape", time.monotonic()-started, len(self.pending), True)
            self.retry_at = time.monotonic()+30
            self.close()
            return
        self.health.update(archive_error=None, last_commit=time.time())
        for _, at, kind, *_ in rows:
            self.health[kind] += 1
            self.health["last_"+kind+"_ns"] = at
        telemetry.archive("tape", time.monotonic()-started, len(self.pending))

    def close(self):
        if self.db is not None:
            try:
                self.db.close()
            except sqlite3.Error:
                self.health["archive_error"] = "close_failed"
            self.db = None

    def submit(self, db, worker, *, drain=False):
        """One ordered writer, bounded queue. Only committed counts enter status."""
        while self.pending and self.pending[0].done():
            self.pending.popleft().result()
        if self.rows:
            if len(self.pending) >= 16 and not drain:
                self.health["uncommitted"] += len(self.rows)
                self.health["archive_error"] = "backlog"
                telemetry.archive("tape", 0, len(self.pending), True)
            else:
                self.pending.append(worker.submit(self.flush, db, self.rows))
            self.rows = []
        while self.pending and (drain or self.pending[0].done()):
            self.pending.popleft().result()


def report(folder, health, state):
    tmp = folder/"status.json.tmp"
    try:
        tmp.write_text(json.dumps(dict(health, at=time.time(), state=state)), encoding="utf8")
        tmp.replace(folder/"status.json")
    except OSError:
        health["status_failures"] = health.get("status_failures", 0)+1


def check_activity(health, subscribed, now):
    # MQTT keepalives can continue after both data topics go silent. Only
    # expect steady ETF traffic during the regular equity session.
    hours = session(datetime.fromtimestamp(now, TRADING_TZ).date())
    if hours and hours[0] <= now < hours[1]-EQUITY_CLOSE_LEAD:
        last = max(health.get("last_quote_ns", 0), health.get("last_tick_ns", 0))/1e9
        if now - max(subscribed, last) >= 30:
            raise FeedFailure("stream_silent")
        if now-max(subscribed, hours[0], health.get("last_quote_ns", 0)/1e9) >= 15 and now-last < 6:
            raise FeedFailure("quotes_silent")


def stream_client(cfg, session_id, receive):
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=session_id,
                         transport="websockets", reconnect_on_failure=False)
    client.username_pw_set(cfg["app_key"], uuid4().hex)
    client.tls_set()
    client.ws_set_options(path="/mqtt")
    client.connect_timeout = 4
    client.on_message = receive
    return client


def connect(client, stop):
    client.connect("data-api.webull.com", 8883, keepalive=30)
    deadline = time.monotonic()+10
    while not client.is_connected():
        if stop.is_set():
            return False
        if client.loop(timeout=.25) or time.monotonic() >= deadline:
            raise FeedFailure("mqtt_refused")
    return not stop.is_set()


def enroll(stop, cfg, session_id):
    if not subscribe.admit(stop):
        return False
    started = subscribe.clock()
    try:
        request(cfg, SUBSCRIBE, dict(session_id=session_id, symbols=["QQQ"], category="US_ETF",
                                     sub_types=["QUOTE", "TICK"]))
    except Exception as exc:
        subscribe.finish(started, str(exc) if isinstance(exc, FeedFailure) else "unavailable",
                         getattr(exc, "retry", 0), **getattr(exc, "fields", {}))
        raise
    subscribe.finish(started)
    return True


def stream(stop, path, owner, folder, health):
    revision = path.stat().st_mtime_ns
    cfg = load_config(path, owner)
    batch = Batch(health, owner)
    quotes.reset(owner)
    client = stream_client(cfg, batch.capture, batch.receive)
    health.update(capture=batch.capture, provider_drop=None, heartbeat=None, latency=batch.latency.snapshot())
    with closing(batch), ThreadPoolExecutor(max_workers=1, thread_name_prefix="qqq-tape-archive") as worker:
        try:
            report(folder, health, "connecting")
            if not connect(client, stop) or not enroll(stop, cfg, batch.capture):
                return
            subscribed = time.time()
            context_feed.connection = (owner, batch.capture)
            telemetry.stream = dict(state="subscribed", since=subscribed, failures=health.get("failures", 0))
            report(folder, health, "subscribed")
            flush_at, check_at = time.monotonic()+1, time.monotonic()+5
            while not stop.is_set():
                if client.loop(timeout=.25) or not client.is_connected():
                    raise FeedFailure("disconnected")
                now = time.monotonic()
                if now >= flush_at or len(batch.rows) >= 256:
                    batch.submit(folder, worker)
                    flush_at = now+1
                if now >= check_at:
                    if path.stat().st_mtime_ns != revision or owner_hash(folder.parent.parent) != owner:
                        raise FeedFailure("configuration_changed")
                    check_activity(batch.activity, subscribed, time.time())
                    health["latency"] = batch.latency.snapshot()
                    telemetry.stream = dict(telemetry.stream, quote=batch.activity.get("last_quote_ns", 0)/1e9,
                                            tick=batch.activity.get("last_tick_ns", 0)/1e9,
                                            queued=len(batch.pending), uncommitted=health["uncommitted"],
                                            dropped=health.get("provider_drop"), heartbeat=health.get("heartbeat"),
                                            rejected=health["rejected"], latency=health["latency"])
                    report(folder, health, "subscribed")
                    check_at = now+5
        finally:
            context_feed.connection = None
            quotes.reset(None)
            try:
                client.disconnect()
            finally:
                try:
                    batch.submit(folder, worker, drain=True)
                finally:
                    health["uncommitted"] += len(batch.rows)


def record(stop, path, root):
    health = dict(quote=0, tick=0, rejected=0, uncommitted=0, failures=0)
    previous = None
    streak = 0
    while not stop.is_set():
        folder = None
        started = time.monotonic()
        try:
            if not path.is_file():
                stop.wait(10)
                continue
            owner = owner_hash(root)
            if previous and owner != previous:
                return  # fail closed until operator reviews the owner change
            previous = owner
            folder = root/PURPOSE/owner
            stream(stop, path, owner, folder, health)
            report(folder, health, "stopped")
        except Exception as exc:
            health["failures"] += 1
            state = str(exc) if isinstance(exc, FeedFailure) else "unavailable"
            if isinstance(exc, sqlite3.Error):
                state = "storage_error"
            telemetry.stream = dict(state=state, failures=health["failures"], uncommitted=health["uncommitted"])
            if folder:
                try:
                    report(folder, health, state)
                except OSError:
                    pass
            streak = 0 if time.monotonic()-started > 60 else min(5, streak+1)
            delay = min(60, (2 if state == "http_401" else 5)*2**max(0, streak-1))
            if state in {"storage_error", "low_disk", "http_400", "http_404", "http_417"}:
                delay = 60
            stop.wait(max(delay, getattr(exc, "retry", 0)))


async def supervise():
    status = os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS")
    if not status or not Path(status).is_absolute() or os.getenv("TOPSIGNAL_ENV") != "production":
        return
    path = Path(status).parent.parent/(PURPOSE+".fernet")
    while not await asyncio.to_thread(path.is_file):
        await asyncio.sleep(10)
    stop = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(record, stop, path, cache_root()))
    try:
        await asyncio.shield(worker)
    finally:
        stop.set()
        await worker
