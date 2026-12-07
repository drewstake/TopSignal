"""As-of MNQ trade highs for the research recorders. No execution client or candle reads."""
import asyncio
from bisect import bisect_right
from collections import deque
from datetime import UTC, datetime
import logging
import math
import os
import re
from threading import Lock
from time import time

from .projectx_market_trades import MarketTradeQueue

MNQ = re.compile(r"CON\.F\.US\.MNQ\.[A-Z]\d{2}")
MAX_PRINT_SILENCE = 10  # Seconds. A quiet or stalled trade subscription is uncertain.
MAX_PROVIDER_LAG = 2
TAPES = {}
QUALIFICATION_SETTINGS = {}
LOG = logging.getLogger(__name__)


def unknown(reason):
    return dict(earlier_high=None, recent_high=None, difference_points=None,
                classification="unknown", coverage_reason=reason)


class PrintWindow(MarketTradeQueue):
    """A subscriber on the shared print hub. Only coverage intervals and new minute highs survive.

    offer runs synchronously at receipt, independent of the DOM worker. The decision
    recorder can query a slightly older cutoff after routing without using later prints.
    """
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.lock = Lock()
        self.intervals = deque(maxlen=2048)
        self.highs = {}
        self.last_minute = None
        self.last_received = None
        self.connected = None

    def offer(self, event):
        self.receive(event, time())

    def receive(self, event, received):
        with self.lock:
            minute = int(received // 60)
            if minute != self.last_minute:
                self.highs = {m: h for m, h in self.highs.items() if minute-15 <= m <= minute}
                self.last_minute = minute
            kind, data = event["event"], event["data"]
            if self.last_received is not None and received < self.last_received:
                self.intervals.clear()
                self.highs.clear()
                self.connected = False
            self.last_received = received
            if kind == "state":
                connected = data.get("state") == "connected"
                if not connected:
                    self._break(received)
                self.connected = connected
                return
            if kind != "trade" or not self.connected:
                self._break(received)
                return
            try:
                provider = datetime.fromisoformat(data["timestamp"]).timestamp()
                price = data["price"]
                valid = (0 <= received-provider <= MAX_PROVIDER_LAG and math.isfinite(price)
                         and price > 0 and price*4 % 1 == 0)
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                valid = False
            if not valid:
                self._break(received)
                return
            if (not self.intervals or self.intervals[-1][2] is not None
                    or received-self.intervals[-1][1] > MAX_PRINT_SILENCE):
                self.intervals.append([received, received, None])
            else:
                self.intervals[-1][1] = received
            revisions = self.highs.setdefault(int(provider // 60), [])
            if not revisions or price > revisions[-1][1]:
                revisions.append((received, price))

    def _break(self, received):
        if self.intervals and self.intervals[-1][2] is None:
            self.intervals[-1][2] = received

    def as_of(self, at):
        cutoff = at.timestamp()
        minute = int(cutoff // 60)
        with self.lock:
            span = next((s for s in reversed(self.intervals) if s[0] <= cutoff), None)
            if (not span or span[0] > (minute-10)*60 or cutoff-span[1] > MAX_PRINT_SILENCE
                    or (span[2] is not None and span[2] <= cutoff)):
                return unknown("interrupted_or_stale_print_coverage")
            highs = []
            for m in range(minute-10, minute):
                history = self.highs.get(m, ())
                i = bisect_right(history, cutoff, key=lambda p: p[0])
                highs.append(history[i-1][1] if i else None)
        earlier = max(highs[:5]) if None not in highs[:5] else None
        recent = max(highs[5:]) if None not in highs[5:] else None
        if earlier is None or recent is None:
            return dict(unknown("missing_trade_minute"), earlier_high=earlier, recent_high=recent)
        delta = recent-earlier
        return dict(earlier_high=earlier, recent_high=recent, difference_points=delta,
                    classification="lower" if delta < 0 else "higher" if delta > 0 else "equal",
                    coverage_reason=None)


def signal_receipt(config, decision, *, attempt=None, skip_reason=None):
    data = decision.raw_payload or {}
    depth = data.get("depth_entry") or {}
    if (decision.action != "SELL" or data.get("signal_category") != "entry"
            or data.get("strategy_revision") != "dom_contrarian_v1" or not depth.get("episode_at")
            or not depth.get("checked_at") or not MNQ.fullmatch(config.contract_id or "")):
        return None
    try:
        at = datetime.fromisoformat(depth["checked_at"]).astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None
    request = (attempt.raw_request or {}) if attempt is not None else {}
    version = (request.get("strategySnapshot") or {}).get("strategy_version_id")
    if not version:
        from .topbot_runner import runner_plan
        from .topbot_study import entry_snapshot
        try:
            plan = runner_plan(at, exit_mode=data["exit_mode"], params=config.strategy_params)
            version = entry_snapshot(config, account=int(config.account_id), contract=config.contract_id,
                                     side="SELL", quantity=config.strategy_params.get("entry_contracts", 1), plan=plan,
                                     now=at)["strategy_version_id"]
        except (KeyError, TypeError, ValueError, OSError) as exc:
            LOG.warning("short_signal_version_unavailable error_type=%s", type(exc).__name__)
    tape = TAPES.get((str(config.user_id), config.contract_id))
    feature = tape.as_of(at) if tape is not None else unknown("print_subscription_unavailable")
    return dict(feature, schema="mnq-short-signal-v1", source="GatewayTrade", at=at.isoformat(),
                contract=config.contract_id, capture=(depth.get("evidence") or {}).get("capture_id"),
                episode=depth["episode_at"], version=version, decision_id=decision.id,
                attempt_id=attempt.id if attempt is not None else None, skip_reason=skip_reason)


def worker_qualification(capture, at, episode):
    """Freeze the research recorder's first qualification, including during an open position."""
    from .topbot_depth import feed
    from .topbot_session import runner_entry_pause_reason
    from .topbot_strategy import qualifying_action
    key = capture.owner, capture.contract
    settings = QUALIFICATION_SETTINGS.get(key, ())
    if not settings:
        return []
    # Called by the capture producer with its worker book lock already held.
    stream = feed.streams.get(key)
    if not stream or stream["state"].capture is not capture:
        return []
    state = stream["state"]
    book = state.snapshot(at)
    matches = []
    for account, config, params, hours, version, observed in settings:
        if (0 <= at.timestamp()-observed <= 30 and state.threshold == params["imbalance_threshold"]
                and state.persistence_required == params["persistence_seconds"]
                and qualifying_action(book, params) == "SELL"
                and not runner_entry_pause_reason(at, symbol=capture.contract, trading_hours=hours)):
            tape = TAPES.get(key)
            feature = tape.as_of(at) if tape else unknown("print_subscription_unavailable")
            matches.append(dict(feature, origin="worker_qualification", source="GatewayTrade", at=at.isoformat(),
                                contract=capture.contract, capture=capture.capture_id, episode=episode,
                                account=account, config=config, version=version, settings_observed_at=observed))
    return matches


def print_health(owner, now):
    result = {}
    for (user, contract), tape in TAPES.copy().items():
        if user == str(owner):
            with tape.lock:
                last = tape.intervals[-1][1] if tape.intervals else None
                connected = tape.connected
            result[contract] = dict(connected=connected, last_valid_print_at=(
                datetime.fromtimestamp(last, UTC).isoformat() if last is not None else None),
                coverage=tape.as_of(now)["coverage_reason"] or "complete")
    return result


async def collect(sessions, client_factory, registry):
    """Discover configured contracts even while disarmed. Never subscribe to account events."""
    global QUALIFICATION_SETTINGS
    if os.getenv("TOPSIGNAL_BOT_WORKER_ENABLED", "false").lower() != "true":
        return
    from ..models import BotConfig
    from .topbot_runner import runner_plan
    from .topbot_strategy import selected, normalize_params, exit_mode
    from .topbot_study import entry_snapshot

    def scopes():
        now = datetime.now(UTC)
        settings = {}
        with sessions() as db:
            rows = db.query(BotConfig).filter(BotConfig.strategy_type == "topbot_adaptive").all()
            for c in rows:
                if not selected(c.strategy_params) or not MNQ.fullmatch(c.contract_id or "") or c.execution_mode != "live":
                    continue
                params = normalize_params(c.strategy_params)
                plan = runner_plan(now, exit_mode=exit_mode(params, now), params=params)
                snap = entry_snapshot(c, account=int(c.account_id), contract=c.contract_id, side="SELL",
                                      quantity=params.get("entry_contracts", 1), plan=plan, now=now)
                settings.setdefault((str(c.user_id), c.contract_id), []).append((
                    int(c.account_id), int(c.id), params, (c.trading_start_time, c.trading_end_time),
                    snap["strategy_version_id"], now.timestamp()))
        return settings

    def client_for(owner):
        with sessions() as db:
            return client_factory(db, user_id=owner)

    subscriptions = {}
    try:
        while True:
            try:
                QUALIFICATION_SETTINGS = await asyncio.to_thread(scopes)
                wanted = QUALIFICATION_SETTINGS.keys()
                for key in subscriptions.keys() - wanted:
                    TAPES.pop(key, None)
                    await subscriptions.pop(key).close()
                for owner, contract in wanted - subscriptions.keys():
                    client = await asyncio.to_thread(client_for, owner)
                    sub = await registry.subscribe(user_id=owner, contract_id=contract,
                                                   client=client, queue_factory=PrintWindow)
                    tape = sub.queue
                    if tape.connected is None:
                        for event in sub.initial_events:
                            if event["event"] == "state":
                                tape.offer(event)
                    subscriptions[owner, contract] = sub
                    TAPES[owner, contract] = tape
            except Exception as exc:
                LOG.warning("short_signal_print_subscription_failed error_type=%s", type(exc).__name__)
            await asyncio.sleep(15)
    finally:
        QUALIFICATION_SETTINGS = {}
        for key in subscriptions:
            TAPES.pop(key, None)
        await asyncio.gather(*(s.close() for s in subscriptions.values()), return_exceptions=True)
