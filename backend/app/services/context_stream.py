"""One optional Webull equity connection. Yield to the dedicated QQQ tape."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event
import time
from uuid import uuid4

from google.protobuf.message import DecodeError

from . import context_feed, webull_tape as tape
from .context_participation import STOCKS, equity_session
from .qqq_levels import TRADING_TZ, session


def _primary_receipt(now):
    if equity_session(now) == "regular":
        # Batch.receive updates these on each QQQ message, before a disk commit.
        stream = tape.telemetry.stream
        return max(stream.get("quote") or 0, stream.get("tick") or 0)


class Receiver:
    def __init__(self, inbox):
        self.inbox = inbox
        self.latency = tape.Latency()
        self.since = self.heartbeat = self.quote = self.tick = self.repair_at = 0.
        self.dropped = None
        self.reported_drops = self.rejected = 0
        self.activity = {}

    def receive(self, client, userdata, msg):
        received = time.time_ns()
        now = received/1e9
        try:
            if msg.topic == "notice":
                dropped = tape.notice_drops(msg.payload)
                if dropped is not None:
                    self.dropped = dropped
                    self.reported_drops += dropped
                    self.heartbeat = now
                return
            if msg.topic == "echo" or getattr(msg, "dup", False):
                return
            symbol, row = tape.decode(msg.topic, msg.payload, received, auxiliary=True)
            self.latency.observe(row)
            if msg.topic == "quote":
                self.quote = now
            else:
                self.tick = now
            self.activity[symbol, msg.topic] = now
            self.inbox.push((msg.topic, symbol, now, row), auxiliary=True)
        except (ValueError, TypeError, DecodeError, AttributeError, OverflowError):
            self.rejected += 1

    def missing(self, now):
        # A missing keepalive with continuing traffic is distinct from a dead socket.
        if now-max(self.since, self.heartbeat, self.quote, self.tick) > 150:
            raise tape.FeedFailure("heartbeat_timeout")
        if equity_session(now) != "regular":
            return []
        start = max(self.since, session(datetime.fromtimestamp(now, TRADING_TZ).date())[0])
        if now-max(start, min(self.quote, self.tick)) >= 30:
            raise tape.FeedFailure("stream_silent")
        # Repair individual missing subscriptions without recycling healthy names.
        return [s for s in context_feed.BASKET if any(
            now-max(start, self.activity.get((s, kind), 0)) >= 45 for kind in ("quote", "tick"))]

    def protect_primary(self, primary, now):
        """At most one in-place QQQ repair. Give up this socket on renewed silence."""
        if context_feed.connection != primary:
            raise tape.FeedFailure("primary_changed", 60)
        receipt = _primary_receipt(now)
        if receipt is None:
            return False
        opening = session(datetime.fromtimestamp(now, TRADING_TZ).date())[0]
        silence = now-max(receipt, opening)
        if not self.repair_at:
            if silence >= 5:
                self.repair_at = now
                return True
        elif silence >= 9 or (silence >= 5 and receipt > self.repair_at):
            raise tape.FeedFailure("primary_silent")
        elif now-max(self.repair_at, opening) >= 9:
            # Some providers can accept both requests yet move data to just
            # the most recently enrolled socket. Never fight for the slot.
            for group in (STOCKS, ("SPY",)):
                if not any(now-t < 9 for (s, _), t in self.activity.items() if s in group):
                    raise tape.FeedFailure("basket_displaced")
        return False

    def publish(self, state, totals, **extra):
        context_feed.auxiliary = dict(
            state=state, since=self.since, heartbeat=self.heartbeat, quote=self.quote, tick=self.tick,
            dropped=self.dropped, reported_drops=totals["reported_drops"]+self.reported_drops,
            failures=totals["failures"], rejected=totals["rejected"]+self.rejected,
            primary_repairs=totals["primary_repairs"], repair_at=self.repair_at, cooldowns=totals["cooldowns"],
            generation=totals["generation"], latency=self.latency.snapshot(), **extra)


def _subscribe(cancel, cfg, session_id, primary, symbols):
    for group, category in ((STOCKS, "US_STOCK"), (("SPY",), "US_ETF")):
        targets = [s for s in group if s in symbols]
        if targets:
            if context_feed.connection != primary:
                raise tape.FeedFailure("primary_changed", 60)
            if not tape.enroll(cancel, cfg, session_id, targets, category, primary=primary):
                return


def _stream(stop, root, path, primary, receiver, totals):
    owner = receiver.inbox.owner
    if tape.owner_hash(root) != owner:
        raise tape.FeedFailure("owner_changed")
    revision = path.stat().st_mtime_ns
    cfg = tape.load_config(path, owner)
    session_id = uuid4().hex
    client = tape.stream_client(cfg, session_id, receiver.receive)
    basket_stop, repair_stop = Event(), Event()
    worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix="basket-subscribe")
    try:
        if not tape.connect(client, stop):
            return
        # Pump MQTT while HTTP subscriptions wait on the shared start gate.
        pending = worker.submit(_subscribe, basket_stop, cfg, session_id, primary, context_feed.BASKET)
        repair = None
        verify = report = refresh = watch = 0.
        while not stop.is_set():
            if client.loop(timeout=.25) or not client.is_connected():
                raise tape.FeedFailure("disconnected")
            now = time.time()
            if pending and pending.done():
                pending.result()
                pending = None
                if not receiver.since:
                    receiver.since = now
                    report = 0.
            if repair and repair.done():
                repair.result()
                repair = None
            if now >= verify:
                if path.stat().st_mtime_ns != revision or tape.owner_hash(root) != owner:
                    raise tape.FeedFailure("configuration_changed")
                verify = now+5
            if now >= watch:
                if receiver.protect_primary(primary, now):
                    basket_stop.set()
                    totals["primary_repairs"] += 1
                    repair = worker.submit(tape.enroll, repair_stop, cfg, primary[1], ["QQQ"], "US_ETF",
                                           primary=primary)
                watch = now+.25
            if now >= report and receiver.since:
                missing = receiver.missing(now)
                if missing and receiver.repair_at and now-receiver.repair_at >= 45:
                    # A repair deliberately stops further enrollment on this
                    # socket. Don't leave a partially displaced basket stuck.
                    raise tape.FeedFailure("basket_displaced")
                if missing and now >= refresh and not pending and not receiver.repair_at:
                    pending = worker.submit(_subscribe, basket_stop, cfg, session_id, primary, missing)
                    refresh = now+180
                receiver.publish("degraded" if missing or repair else "subscribed", totals, missing=missing)
                report = now+1
    finally:
        basket_stop.set()
        repair_stop.set()
        try:
            client.disconnect()
        except OSError:
            # A broken socket must not hide the reason or the cooldown for this disconnect.
            pass
        finally:
            worker.shutdown(wait=True, cancel_futures=True)


def run(stop, root, path, inbox):
    """Retry the basket independently. Wait for a successful QQQ acknowledgment first."""
    totals = dict(failures=0, generation=0, rejected=0, reported_drops=0, primary_repairs=0, cooldowns=0)
    streak = 0
    while not stop.is_set():
        primary = context_feed.connection
        receiver = Receiver(inbox)
        now = time.time()
        receipt = _primary_receipt(now)
        if not primary or primary[0] != inbox.owner or (receipt is not None and not 0 <= now-receipt < 3):
            receiver.publish("waiting", totals)
            stop.wait(1)
            continue
        receiver.publish("connecting", totals)
        try:
            _stream(stop, root, path, primary, receiver, totals)
        except Exception as exc:
            if stop.is_set():
                break
            totals["failures"] += 1
            if receiver.since or receiver.activity:
                inbox.reset_basket()
                totals["generation"] += 1
            streak = 1 if receiver.since and time.time()-receiver.since > 120 else min(streak+1, 7)
            reason = str(exc) if isinstance(exc, tape.FeedFailure) else "unavailable"
            delay = max(min(300, 5*2**(streak-1)), 60 if reason.startswith("http_") else 0,
                        getattr(exc, "retry", 0))
            if receiver.repair_at:
                delay = max(delay, 900*2**min(2, totals["cooldowns"]))
                totals["cooldowns"] += 1
            receiver.publish("degraded", totals, reason=reason, retry_at=time.time()+delay)
            totals["rejected"] += receiver.rejected
            totals["reported_drops"] += receiver.reported_drops
            stop.wait(delay)
    context_feed.auxiliary = dict(context_feed.auxiliary, state="stopped")
