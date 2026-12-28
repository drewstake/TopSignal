"""One filled MNQ entry per published QQQ 0DTE primary wall each day.

Only the worker registers a detector. Book callbacks are in-memory only and
run under the existing depth lock. The worker checkpoints each confirmation before
exposing an episode to the ordinary entry, risk and dispatch checks.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import math
from time import time

from .trading_day import TRADING_TZ
from .topbot_reclaim_review import Review, observe as log_review, writer

REVISION = "qqq_wall_reclaim_v2"
FILL_COOLDOWN = 126
LAST_ENTRY_BUFFER = 126
POSITION_POLICY = "protected_1607_et"


def selected(params):
    return isinstance(params, dict) and params.get("revision") == REVISION


def day_attempts(db, scope, day):
    """All runs and deliveries of one wall bot on one New York calendar day."""
    from ..models import BotOrderAttempt
    owner, account, config = scope
    start = datetime.combine(day, datetime.min.time(), TRADING_TZ)
    end = start + timedelta(days=1)
    return db.query(BotOrderAttempt).filter_by(user_id=owner, account_id=account, bot_config_id=config).filter(
        BotOrderAttempt.created_at >= start.astimezone(timezone.utc),
        BotOrderAttempt.created_at < end.astimezone(timezone.utc),
        BotOrderAttempt.raw_request["strategySnapshot"]["rules"]["entry"]["revision"].as_string() == REVISION
    )


def level_key(setup):
    strike = setup.get("strike") if isinstance(setup, dict) else None
    if (type(strike) not in (int, float) or not math.isfinite(strike) or strike <= 0
            or setup.get("side") not in ("C", "P")):
        raise ValueError("Cannot identify the QQQ wall for this entry")
    return f"{setup['side']}:{strike:g}"


def filled_levels(db, run, now):
    """Last verified entry time per wall, including still-open trades, before the depth lock."""
    from ..models import BotOrderAttempt
    scope = run.user_id, run.account_id, run.bot_config_id
    orders = day_attempts(db, scope, now.astimezone(TRADING_TZ).date())
    request = BotOrderAttempt.raw_request
    # The runner stamps entry_at only after matching broker executions. A
    # cancelled parent can have a fill. An acknowledged order may have none.
    entry_at = request["timeExit"]["runner"]["entry_at"].as_string()
    fills = orders.filter(
        BotOrderAttempt.execution_mode == "live",
        BotOrderAttempt.status.in_(("submitted", "cancelled")),
        entry_at.isnot(None),
    ).with_entities(request["entryEvidence"]["signal"]["reclaim"], entry_at)
    latest = {}
    for setup, timestamp in fills:
        key = level_key(setup)
        fill = datetime.fromisoformat(timestamp)
        if fill.tzinfo is None:
            raise ValueError("Missing time zone on verified QQQ entry fill")
        latest[key] = max(latest.get(key, 0), fill.timestamp())
    return latest


def equity_window(now):
    from .qqq_levels import session, EQUITY_CLOSE_LEAD
    hours = session(now.astimezone(TRADING_TZ).date())
    if hours:
        return hours[0], hours[1] - EQUITY_CLOSE_LEAD


def session_cutoff(now, hours=None, *, reviewed_until=None):
    """Entry and practice approval boundary, also the legacy position deadline."""
    from .topbot_session import runner_window
    if hours is None:
        hours = equity_window(now)
    if not hours:
        return now
    _, cutoff = runner_window(now)
    cutoff = min(cutoff, datetime.fromtimestamp(hours[1], timezone.utc))
    # A review can shorten the runner window. A position deadline cannot extend it.
    return min(cutoff, reviewed_until) if reviewed_until is not None else cutoff


def position_cutoff(prepared, *, policy=POSITION_POLICY):
    """Safety close for a protected wall position, anchored to the entry date."""
    from .topbot_session import CLOSE_BUFFER, flat_deadline
    hours = equity_window(prepared)
    if not hours:
        return prepared
    equity_close = datetime.fromtimestamp(hours[1], TRADING_TZ)
    regular = equity_close.replace(hour=16, minute=0, second=0, microsecond=0)
    # Only new plans on a full session may run past the equity close.
    # Keep the earlier close on short days and for saved equity_close plans.
    close = min(equity_close, regular)
    if policy == POSITION_POLICY and equity_close == regular:
        close = regular.replace(minute=7)
    return min(close.astimezone(timezone.utc), flat_deadline(prepared) - CLOSE_BUFFER)


def entry_open(now, *, reviewed_until=None):
    hours = equity_window(now)
    if not hours:
        return False
    cutoff = session_cutoff(now, hours, reviewed_until=reviewed_until)
    return hours[0] <= now.timestamp() <= cutoff.timestamp() - LAST_ENTRY_BUFFER


def primary_walls(owner_hash, contract, now, setup=None):
    from .qqq_collector import collector
    if collector.owner != owner_hash or collector.problem or "today" not in collector.fresh_scopes:
        return None
    current = collector.latest.get("today")
    committed = collector.committed
    view = _walls(committed, contract, now)
    if not view or current is committed:
        return view
    # While SQLite is committing the next sweep, the previous publication
    # keeps its original deadline and prices. Both publications must be valid.
    if current and current is collector.archiving and current["available"] > committed["available"]:
        pending = _walls(current, contract, now)
        if pending and pending[1].keys() == view[1].keys():
            return view
        if pending and setup:
            # Only an existing setup can bridge a change on the opposite side.
            # Never expose the replaced wall or trade from an uncommitted price.
            key = setup["side"], setup["strike"]
            if key in view[1] and key in pending[1]:
                return view[0], {key: view[1][key]}


def _walls(data, contract, now):
    at = now.timestamp()
    hours = equity_window(now)
    if (not hours or not hours[0] <= at < hours[1] or not data or data.get("premarket")
            or data["contract"] != contract or not data["has_today"] or "today" not in data["scopes"]):
        return None
    scope = data["scopes"]["today"]
    if (scope["expirations"] != [now.astimezone(TRADING_TZ).date().isoformat()]
            or not data["valued"] <= data["available"] <= at
            or not all(hours[0] <= data[k] <= data["valued"] and at - 20 < data[k] for k in ("qqq_at", "future_at"))
            or not hours[0] <= scope["oldest"] <= data["valued"] or not at - 30 < scope["oldest"]):
        return None
    walls = {(w["side"], w["strike"]): w["price"] for w in scope["walls"] if w["rank"] == 1}
    if len(walls) != 2 or {key[0] for key in walls} != {"C", "P"}:
        return None
    return data["available"], walls


def top_ten(book, now):
    if (not book.connected or not book.last_at or not 0 <= (now-book.last_at).total_seconds() <= 2
            or not book.oldest_bbo_at or not 0 <= (now-book.oldest_bbo_at).total_seconds() <= 2
            or len(book.bids) < 10 or len(book.asks) < 10):
        return None
    bids, asks = sorted(book.bids, reverse=True)[:10], sorted(book.asks)[:10]
    if bids[0] >= asks[0]:
        return None
    b = sum(book.bids[p] for p in bids)
    a = sum(book.asks[p] for p in asks)
    return dict(bid=bids[0], ask=asks[0], bid_levels=10, ask_levels=10,
                bid_total=b, ask_total=a, imbalance=(b-a)/(b+a),
                observed_at=book.last_at.isoformat(), oldest_bbo_at=book.oldest_bbo_at.isoformat(),
                checked_at=now.isoformat())


def approach(previous, mid, at):
    if previous:
        prior, (published, walls) = previous
        choices = [(abs(mid-px), px, key) for key, px in walls.items()
                   if abs(prior-px) > 5 and abs(mid-px) <= 5]
        if choices:
            _, wall, key = min(choices)
            return dict(side=key[0], strike=key[1], price=wall, publication=published,
                        approach=at, direction=1 if prior > wall else -1, touch=None,
                        imbalance_required=False)


def advance(s, mid, view, at):
    distance = s["direction"] * (mid-s["price"])
    if at - s["approach"] > 30:
        return "timeout"
    if abs(distance) > 5:
        return "left_band"
    if (s["side"], s["strike"]) not in view[1]:
        return "strike_changed"
    if s["touch"] is None and distance <= 0:
        s["touch"] = at
        return "touch"
    if s["touch"] is not None and distance >= 2:
        return "recovered"


class Detector:
    def __init__(self, owner, contract, run_id, saved, wake):
        self.owner_hash = sha256(str(owner).encode()).hexdigest()
        self.contract = contract
        self.run_id = run_id
        self.wake = wake
        self.day = saved.get("day")
        # Older ledgers timed the wait from confirmation. Rebuild both limits
        # from broker fills on every checkpoint, including after a restart.
        self.used = set()
        self.until = 0
        self.confirmed_at = saved.get("confirmed_at", 0)
        self.last = self.touched = 0
        self.signal = self.released = None
        self.setup = self.review = None
        self.reviewed_until = None
        self.reset("Waiting for MNQ and same-day QQQ levels")

    def reset(self, reason, at=None, *, gap=False):
        at = at if at is not None else time()
        log_review(self.review, "record", "decision", self.setup, at, reason=reason)
        if self.signal:
            log_review(self.review, "event", "expiry", at, self.signal["reclaim"], reason=reason)
        if gap:
            log_review(self.review, "tick", at, None, "book_gap")
            log_review(self.review, "reserved", at, None, None, None, True)
            if self.last and self.review and self.review.in_window:
                log_review(self.review, "availability", at, reason)
        self.previous = self.setup = self.signal = self.released = None
        self.reason = reason

    def ledger(self):
        return dict(day=self.day, used=sorted(self.used), until=self.until, confirmed_at=self.confirmed_at)

    def start_day(self, now):
        day = now.astimezone(TRADING_TZ).date().isoformat()
        if day != self.day:
            self.reset("Waiting for a new approach", now.timestamp())
            self.day, self.used, self.until, self.confirmed_at = day, set(), 0, 0

    def observe(self, book, now, *, discontinuity=False):
        at = now.timestamp()
        if discontinuity or at < self.last:
            self.reset("Book reset", at, gap=True)
        if at - self.last < .25 and not discontinuity:
            return
        if int(at) > int(self.last) + 1:
            self.reset("Gap in the MNQ book", at, gap=True)
        self.last = at
        active = at - self.touched <= 30 and entry_open(now, reviewed_until=self.reviewed_until)
        if self.review:
            self.review.in_window = active
        if self.review and (self.review.paths or (active and at < self.until)):
            log_review(self.review, "sample_book", at, now, book, self.owner_hash, active and at < self.until)
        if not active:
            if self.review and self.review.setup:
                log_review(self.review, "reserved", at, None, None, book, False)
            self.reset("Worker inactive" if at - self.touched > 30 else "Outside the QQQ entry window", at)
            return
        self.start_day(now)
        if at < self.until:
            return
        if self.signal:
            if self.valid(book, now):
                return
            self.reset("Reclaim expired", at)
        quote = top_ten(book, now)
        view = primary_walls(self.owner_hash, self.contract, now, self.setup)
        if self.review and (self.review.previous or self.review.setup):
            # Finish a suppressed approach on its original 30-second clock.
            # Never seed a tradable approach from the observer's history.
            log_review(self.review, "reserved", at, quote, view, book, False)
        fault = "MNQ depth unavailable" if not quote else "QQQ walls unavailable" if not view else None
        log_review(self.review, "availability", at, fault)
        if not quote or not view:
            self.reset(fault, at)
            return
        mid = (quote["bid"] + quote["ask"]) / 2
        if not self.setup and self.previous:
            self.setup = approach(self.previous, mid, at)
            log_review(self.review, "record", "approach", self.setup, at, quote, book=book)
        # A view limited to the active strike cannot seed the next approach.
        self.previous = (mid, view) if len(view[1]) == 2 else None
        self.reason = "Waiting for an approach within five points"
        s = self.setup
        if not s:
            return
        result = advance(s, mid, view, at)
        self.reason = "Waiting for a wall touch" if s["touch"] is None else "Waiting for a two-point reclaim"
        if not result or result == "touch":
            if result:
                log_review(self.review, "record", "touch", s, at, quote, book=book)
            return
        self.setup = None
        if result != "recovered":
            log_review(self.review, "record", "decision", s, at, quote, result, book)
            return
        if quote["ask"] - quote["bid"] > 1:
            self.reason = "Spread exceeds one point"
            log_review(self.review, "record", "decision", s, at, quote, "wide_spread", book, recovered=True)
            return
        self.previous = None
        if level_key(s) in self.used:
            self.reason = "Level already used today"
            reason = "level_used"
        else:
            self.confirmed_at = at
            self.reason = "Confirmed reclaim"
            reason = "confirmed"
            self.signal = dict(**quote, reclaim=s, ready=True, reason=self.reason, evidence=book.evidence_snapshot(),
                               episode_at=now.isoformat(), persistence_seconds=0)
        log_review(self.review, "record", "decision", s, at, quote, reason, book, recovered=True)
        if self.signal:
            self.wake()

    def valid(self, book, now):
        if (not self.signal or now.timestamp() < self.until
                or not 0 <= now.timestamp() - self.confirmed_at <= 2
                or not entry_open(now, reviewed_until=self.reviewed_until)):
            return None
        s = self.signal["reclaim"]
        view = primary_walls(self.owner_hash, self.contract, now, s)
        q = top_ten(book, now)
        if not q or not view or (s["side"], s["strike"]) not in view[1]:
            return None
        mid = (q["bid"] + q["ask"]) / 2
        if q["ask"]-q["bid"] > 1 or not 2 <= s["direction"] * (mid-s["price"]) <= 5:
            return None
        return q


def checkpoint(run, config, wake, now, filled, *, reviewed_until=None):
    """Called with runner and config locked. Return a token for post-commit release."""
    from .topbot_depth import feed
    with feed.lock:
        stream = feed.streams.get((str(run.user_id), config.contract_id))
        if not stream:
            return None
        detectors = stream.setdefault("reclaims", {})
        state = dict(run.raw_state or {})
        saved = state.get("wall_reclaim", {})
        detector = detectors.get(run.account_id)
        if not detector or detector.run_id != run.id:
            if detector:
                detector.reset("Run changed", gap=True)
            detector = Detector(run.user_id, config.contract_id, run.id, saved, wake)
            detectors[run.account_id] = detector
        detector.reviewed_until = reviewed_until
        if writer.running() and getattr(config, "id", None):
            try:
                if detector.review is None:
                    detector.review = Review(run, config, now)
                detector.review.params = dict(config.strategy_params)
                detector.review.reviewed_until = reviewed_until
            except Exception as exc:
                writer.loss((str(run.user_id), run.account_id, config.id), type(exc).__name__)
        detector.touched = now.timestamp()
        detector.wake = wake
        detector.released = None
        detector.start_day(now)
        detector.used = set(filled)
        until = max(filled.values()) + FILL_COOLDOWN if filled else 0
        # A fill can be reconciled while another approach or ticket is pending.
        # Discard anything that began before the wait ended, even on late discovery.
        setup = detector.signal["reclaim"] if detector.signal else detector.setup
        if until > detector.until and (detector.last < until or (setup and setup["approach"] < until)):
            detector.reset("Waiting after entry fill", now.timestamp())
        elif detector.signal and level_key(setup) in filled:
            detector.reset("Level already used today", now.timestamp())
        detector.until = until
        if saved == detector.ledger():
            return None
        run.raw_state = {**state, "wall_reclaim": detector.ledger()}
        # A fill update alone must never release an old signal again.
        if not detector.signal or saved.get("confirmed_at") == detector.confirmed_at:
            return None
        return detector, detector.signal


def release(token):
    from .topbot_depth import feed
    if token:
        detector, signal = token
        with feed.lock:
            if signal is not None and signal is detector.signal:
                detector.released = signal


def finish_reviews():
    """Detach observers before draining the queue on worker shutdown."""
    from .topbot_depth import feed
    with feed.lock:
        for stream in feed.streams.values():
            for detector in stream.get("reclaims", {}).values():
                review = detector.review
                detector.review = None
                at = time()
                log_review(review, "record", "decision", detector.setup, at, reason="worker_shutdown")
                log_review(review, "reserved", at, None, None, None, True)
                log_review(review, "tick", at, None, "worker_shutdown")


def snapshot(owner, account, contract, *, now=None, original=False):
    from .topbot_depth import feed
    with feed.lock:
        now = now or datetime.now(timezone.utc)
        stream = feed.streams.get((str(owner), contract)) or {}
        detector = stream.get("reclaims", {}).get(account)
        empty = dict(ready=False, checked_at=now.isoformat(), reason="Waiting for the practice worker")
        if not detector:
            return empty
        book = stream["state"]
        quote = detector.valid(book, now)
        if not quote or not detector.released:
            # Capture health is independent of entry readiness. Keep the
            # current worker evidence visible between setups and after hours.
            return {**empty, "reason": detector.reason if not detector.released else "Reclaim expired",
                    "evidence": book.evidence_snapshot()}
        if original:
            return dict(detector.released)
        return {**detector.released, **quote, "evidence": book.evidence_snapshot()}
