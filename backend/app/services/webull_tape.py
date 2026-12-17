"""Private QQQ Level 1 capture. No trading, option, or billing endpoints."""
import asyncio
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

from .probabilistic_shadow import cache_root
from .qqq_levels import EQUITY_CLOSE_LEAD, TRADING_TZ, session
from .webull_qqq import HOST, headers

SUBSCRIBE = "/market-data/streaming/subscribe"
PURPOSE = "webull-qqq-tape-v1"
MAX_BYTES = 8 * 1024**3
MIN_FREE = 10 * 1024**3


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
                raise FeedFailure("http_"+str(int(reply.status_code)))
            return None if path == SUBSCRIBE else reply.json()


class FeedFailure(Exception):
    """Only internal labels and HTTP status codes are suitable for health output."""


def owner_hash(root):
    health = root/"depth-recordings-v1"/"recording-health.json"
    owner = json.loads(health.read_bytes())["owner_hash"]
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


class Batch:
    def __init__(self, health):
        self.rows = []
        self.health = health
        self.capture = uuid4().hex

    def receive(self, client, userdata, msg):
        received = time.time_ns()
        try:
            if msg.topic == "notice":
                notice = json.loads(msg.payload)
                if notice.get("type") == "status":
                    self.health["provider_drop"] = int(notice.get("drop", 0))
                return
            if msg.topic == "echo":
                return
            self.rows.append((self.capture, *decode(msg.topic, msg.payload, received)))
        except (ValueError, TypeError, DecodeError, AttributeError, OverflowError):
            self.health["rejected"] += 1

    def flush(self, db):
        if not self.rows:
            return
        with db:
            db.executemany("""INSERT INTO events(capture,received_ns,kind,provider_time,instrument,
                session,trade_time,price,volume,side,bid,bid_size,ask,ask_size)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", self.rows)
        for _, at, kind, *_ in self.rows:
            self.health[kind] += 1
            self.health["last_"+kind+"_ns"] = at
        self.rows.clear()


def report(folder, health, state):
    tmp = folder/"status.json.tmp"
    tmp.write_text(json.dumps(dict(health, at=time.time(), state=state)), encoding="utf8")
    tmp.replace(folder/"status.json")


def check_activity(health, subscribed, now):
    # MQTT keepalives can continue after both data topics go silent. Only
    # expect steady ETF traffic during the regular equity session.
    hours = session(datetime.fromtimestamp(now, TRADING_TZ).date())
    if hours and hours[0] <= now < hours[1]-EQUITY_CLOSE_LEAD:
        last = max(health.get("last_quote_ns", 0), health.get("last_tick_ns", 0))/1e9
        if now - max(subscribed, last) >= 30:
            raise FeedFailure("stream_silent")


def stream(stop, path, owner, folder, health):
    revision = path.stat().st_mtime_ns
    cfg = load_config(path, owner)
    batch = Batch(health)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=batch.capture,
                         transport="websockets", reconnect_on_failure=False)
    client.username_pw_set(cfg["app_key"], uuid4().hex)
    client.tls_set()
    client.ws_set_options(path="/mqtt")
    client.connect_timeout = 4
    client.on_message = batch.receive
    health.update(capture=batch.capture, provider_drop=None)
    with closing(sqlite3.connect(folder/"qqq.sqlite3", timeout=1)) as db:
        prepare(db, folder)
        try:
            report(folder, health, "connecting")
            client.connect("data-api.webull.com", 8883, keepalive=30)
            deadline = time.monotonic()+10
            while not client.is_connected():
                if stop.is_set():
                    return
                if client.loop(timeout=.25) or time.monotonic() >= deadline:
                    raise FeedFailure("mqtt_refused")
            request(cfg, SUBSCRIBE, dict(session_id=batch.capture, symbols=["QQQ"], category="US_ETF",
                                         sub_types=["QUOTE", "TICK"]))
            subscribed = time.time()
            report(folder, health, "subscribed")
            flush_at, check_at = time.monotonic()+1, time.monotonic()+5
            while not stop.is_set():
                if client.loop(timeout=.25) or not client.is_connected():
                    raise FeedFailure("disconnected")
                now = time.monotonic()
                if now >= flush_at or len(batch.rows) >= 256:
                    batch.flush(db)
                    flush_at = now+1
                if now >= check_at:
                    capacity(folder)
                    if path.stat().st_mtime_ns != revision or owner_hash(folder.parent.parent) != owner:
                        raise FeedFailure("configuration_changed")
                    check_activity(health, subscribed, time.time())
                    report(folder, health, "subscribed")
                    check_at = now+5
        finally:
            try:
                client.disconnect()
            finally:
                try:
                    batch.flush(db)
                finally:
                    health["uncommitted"] += len(batch.rows)


def record(stop, path, root):
    health = dict(quote=0, tick=0, rejected=0, uncommitted=0, failures=0)
    previous = None
    while not stop.is_set():
        folder = None
        try:
            if not path.is_file():
                stop.wait(10)
                continue
            owner = owner_hash(root)
            if previous and owner != previous:
                return  # fail closed until operator reviews the owner change
            previous = owner
            folder = root/PURPOSE/owner
            folder.mkdir(parents=True, exist_ok=True)
            stream(stop, path, owner, folder, health)
            report(folder, health, "stopped")
        except Exception as exc:
            health["failures"] += 1
            state = str(exc) if isinstance(exc, FeedFailure) else "unavailable"
            if isinstance(exc, sqlite3.Error):
                state = "storage_error"
            if folder:
                try:
                    report(folder, health, state)
                except OSError:
                    pass
            stop.wait(60 if state.startswith("http_") or state in {"storage_error", "low_disk"} else 15)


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
