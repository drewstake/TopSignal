"""First confirmed MNQ reclaim of each published QQQ 0DTE primary wall.

Only the worker registers a detector. Book callbacks are in-memory only and
run under the existing depth lock. The worker commits reservations before
exposing an episode to the ordinary entry, risk and dispatch checks.
"""
from datetime import datetime, timezone
from hashlib import sha256

from .trading_day import TRADING_TZ

REVISION = "qqq_wall_reclaim_v2"
HOLD_SECONDS = 120
RESERVE = HOLD_SECONDS + 6


def selected(params):
    return isinstance(params, dict) and params.get("revision") == REVISION


def equity_window(now):
    from .qqq_levels import session, EQUITY_CLOSE_LEAD
    hours = session(now.astimezone(TRADING_TZ).date())
    if hours:
        return hours[0], hours[1] - EQUITY_CLOSE_LEAD


def entry_open(now):
    from .topbot_session import runner_window
    hours = equity_window(now)
    if not hours:
        return False
    _, cutoff = runner_window(now)
    return hours[0] <= now.timestamp() <= min(hours[1], cutoff.timestamp()) - RESERVE


def primary_walls(owner_hash, contract, now):
    # Consume only a successfully archived current publication. A retained
    # prior filter, a different owner or delivery, or a failed refresh must wait.
    from .qqq_collector import collector
    data = collector.latest.get("today")
    at = now.timestamp()
    if (not data or collector.owner != owner_hash or collector.problem
            or data is not collector.committed or "today" not in collector.fresh_scopes
            or data["contract"] != contract or not data["has_today"]):
        return None
    scope = data["scopes"]["today"]
    if (scope["expirations"] != [now.astimezone(TRADING_TZ).date().isoformat()]
            or not data["valued"] <= data["available"] <= at
            or not all(at - 20 < data[k] <= data["valued"] for k in ("qqq_at", "future_at"))
            or not at - 30 < scope["oldest"] <= data["valued"]):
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


class Detector:
    def __init__(self, owner, contract, run_id, saved, wake):
        self.owner_hash = sha256(str(owner).encode()).hexdigest()
        self.contract = contract
        self.run_id = run_id
        self.wake = wake
        self.day = saved.get("day")
        self.used = set(saved.get("used", []))
        self.until = saved.get("until", 0)
        self.last = self.touched = 0
        self.signal = self.released = None
        self.reset("Waiting for MNQ and same-day QQQ levels")

    def reset(self, reason):
        self.previous = self.setup = self.signal = self.released = None
        self.reason = reason

    def ledger(self):
        return dict(day=self.day, used=sorted(self.used), until=self.until)

    def observe(self, book, now, *, discontinuity=False):
        at = now.timestamp()
        if discontinuity or at < self.last:
            self.reset("Book reset")
        if at - self.last < .25 and not discontinuity:
            return
        if int(at) > int(self.last) + 1:
            self.reset("Gap in the MNQ book")
        self.last = at
        if at - self.touched > 30 or not entry_open(now):
            self.reset("Outside the QQQ entry window")
            return
        day = now.astimezone(TRADING_TZ).date().isoformat()
        if day != self.day:
            self.reset("Waiting for a new approach")
            self.day, self.used, self.until = day, set(), 0
        if at < self.until:
            if self.signal and not self.valid(book, now):
                self.reset("Reclaim expired")
            return
        quote = top_ten(book, now)
        view = primary_walls(self.owner_hash, self.contract, now)
        if not quote or not view:
            self.reset("Waiting for fresh QQQ walls and ten MNQ levels per side")
            return
        mid = (quote["bid"] + quote["ask"]) / 2
        if not self.setup and self.previous:
            prior, (published, walls) = self.previous
            choices = [(abs(mid-px), px, key) for key, px in walls.items()
                       if abs(prior-px) > 5 and abs(mid-px) <= 5]
            if choices:
                _, wall, key = min(choices)
                self.setup = dict(side=key[0], strike=key[1], price=wall, publication=published,
                                  approach=at, direction=1 if prior > wall else -1, touch=None)
        self.previous = mid, view
        self.reason = "Waiting for an approach within five points"
        s = self.setup
        if not s:
            return
        distance = s["direction"] * (mid-s["price"])
        if (at - s["approach"] > 30 or abs(distance) > 5
                or (s["side"], s["strike"]) not in view[1]):
            self.setup = None
            return
        if s["touch"] is None and distance <= 0:
            s["touch"] = at
        self.reason = "Waiting for a wall touch" if s["touch"] is None else "Waiting for a two-point reclaim"
        if s["touch"] is None or distance < 2:
            return
        self.setup = None
        if quote["ask"] - quote["bid"] > 1:
            self.reason = "Spread exceeds one point"
            return
        self.previous = None
        self.until = at + RESERVE
        key = f"{s['side']}:{s['strike']:g}"
        if key in self.used:
            self.reason = "Level already used today"
        elif s["direction"] * quote["imbalance"] < .10:
            self.reason = "First reclaim lacked depth confirmation"
        else:
            self.used.add(key)
            self.reason = "First confirmed reclaim"
            self.signal = dict(**quote, reclaim=s, ready=True, reason=self.reason, evidence=book.evidence_snapshot(),
                               episode_at=now.isoformat(), persistence_seconds=0)
        self.wake()

    def valid(self, book, now):
        if not self.signal or not 0 <= now.timestamp() - (self.until - RESERVE) <= 2 or not entry_open(now):
            return None
        s = self.signal["reclaim"]
        view = primary_walls(self.owner_hash, self.contract, now)
        q = top_ten(book, now)
        if not q or not view or (s["side"], s["strike"]) not in view[1]:
            return None
        mid = (q["bid"] + q["ask"]) / 2
        if (q["ask"]-q["bid"] > 1 or not 2 <= s["direction"] * (mid-s["price"]) <= 5
                or q["imbalance"] * s["direction"] < .10):
            return None
        return q


def checkpoint(run, config, wake, now):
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
            detector = Detector(run.user_id, config.contract_id, run.id, saved, wake)
            detectors[run.account_id] = detector
        detector.touched = now.timestamp()
        detector.wake = wake
        detector.released = None
        if saved == detector.ledger():
            return None
        run.raw_state = {**state, "wall_reclaim": detector.ledger()}
        return detector, detector.signal


def release(token):
    from .topbot_depth import feed
    if token:
        detector, signal = token
        with feed.lock:
            if signal is not None and signal is detector.signal:
                detector.released = signal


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
            return {**empty, "reason": detector.reason if not detector.released else "Reclaim expired"}
        if original:
            return dict(detector.released)
        return {**detector.released, **quote, "evidence": book.evidence_snapshot()}
