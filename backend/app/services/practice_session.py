"""A stopped TopBot may be reviewed by its trusted owner in the single API process.

The protected host pin identifies a candidate, never a grant. No restart recovery,
manual tests or other strategies can consume this short-lived review.
"""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
from threading import RLock
from time import monotonic
from uuid import uuid4

from ..auth import get_authenticated_user
from ..models import Account, BotConfig, BotOrderAttempt, BotRun
from . import practice_accounts as practice
from . import topbot_audit, topbot_reclaim
from .topbot_session import RUNNER_CLOSE
from .trading_day import TRADING_TZ


@dataclass(frozen=True)
class Scope:
    owner: str
    account_id: int
    name: str
    config_id: int

    def pinned(self):
        try:
            status = Path(os.environ["TOPSIGNAL_DEPTH_RECORDER_STATUS"])
            if (not status.is_absolute() or status.parts[-3:] != ("runtime", "depth-recorder", "status.json")
                    or os.getenv("TOPSIGNAL_EXECUTION_STORAGE") != "local_postgres"
                    or os.getenv("TOPSIGNAL_LOCAL_AUTH_MODE") != "trusted_device"
                    or json.loads(os.getenv(practice.SETTING, "[]")) != []):
                return False
            pin = status.parents[2] / "practice-scope.sha256"
            identity = [self.owner, self.account_id, self.name, socket.gethostname().casefold(), self.config_id]
            digest = sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
            return not pin.is_symlink() and pin.read_bytes() == digest.encode("ascii")
        except (KeyError, OSError, ValueError, IndexError):
            return False


@dataclass(frozen=True)
class Review:
    scope: Scope
    reviewed_at: datetime
    expires_at: datetime
    deadline: float


_lock = RLock()
_review: Review | None = None
_version = uuid4().hex


def _now():
    return datetime.now(timezone.utc)


def active_name(owner, account_id, config_id):
    with _lock:
        review = _review
        if not review:
            return None
        scope = review.scope
        if ((owner, account_id, config_id) == (scope.owner, scope.account_id, scope.config_id)
                and review.reviewed_at <= _now() < review.expires_at and monotonic() < review.deadline
                and scope.pinned()):
            return scope.name
        return None


def reviewed_until(config):
    """A session-specific limit for the one reviewed runner, never a saved preference."""
    with _lock:
        if (_review and practice.review_config(config)
                and active_name(str(config.user_id), config.account_id, config.id)):
            return _review.expires_at
        return None


def _candidate(db, config, *, lock=False):
    from .bot_service import _looks_like_live_funded_account
    user = get_authenticated_user()
    if (not user or user.claims.get("amr") != ["trusted_device"] or not config
            or str(config.user_id) != user.user_id or config.enabled or not practice.review_config(config)):
        return None
    query = db.query(Account).filter_by(user_id=user.user_id, provider="projectx", external_id=str(config.account_id))
    account = (query.populate_existing().with_for_update() if lock else query).one_or_none()
    if (not account or account.archived_at is not None or account.trade_data_source != "projectx"
            or account.account_state != "ACTIVE" or account.can_trade is not True or account.is_visible is not True
            or account.provider_simulated is not True or _looks_like_live_funded_account(account)
            or not re.fullmatch(r"PRAC-V2-[0-9]+-[0-9]+", account.name or "")):
        return None
    scope = Scope(user.user_id, config.account_id, account.name, config.id)
    return scope if scope.pinned() else None


def _cutoffs(config, now):
    """Offer the regular preset first. Only an explicit review can select today's later close."""
    try:
        end = time.fromisoformat(config.trading_end_time)
    except (TypeError, ValueError):
        return ()
    local_end = datetime.combine(now.astimezone(TRADING_TZ).date(), end, TRADING_TZ)
    regular = min(topbot_reclaim.session_cutoff(now), local_end.astimezone(timezone.utc))
    options = [regular]
    if end == RUNNER_CLOSE:
        close = topbot_reclaim.position_cutoff(now)
        if close > regular:
            options.append(close)
    return tuple(t for t in options if now + timedelta(seconds=topbot_reclaim.LAST_ENTRY_BUFFER) <= t)


def status(db, config):
    """Local activity poll only. No login, stream, provider refresh or state change."""
    scope = _candidate(db, config)
    if not scope:
        return None
    with _lock:
        now = _now()
        active = active_name(scope.owner, scope.account_id, scope.config_id) == scope.name
        options = (_review.expires_at,) if active else _cutoffs(config, now)
        return dict(version=_version, provider_name=scope.name, approved=active,
                    expires_at=options[0] if options else None,
                    extended_expires_at=options[1] if len(options) > 1 else None)


def _stopped(db, owner, account_id, config_id, *, lock=False):
    from .bot_service import _shared_broker_account_block
    configs = db.query(BotConfig).filter_by(user_id=owner, account_id=account_id).order_by(BotConfig.id)
    if lock:
        configs = configs.with_for_update()
    rows = configs.populate_existing().all()
    bots = [c for c in rows if c.strategy_type == "topbot_adaptive"]
    if (len(bots) != 1 or bots[0].id != config_id or any(c.enabled for c in rows)
            or db.query(BotRun.id).filter_by(account_id=account_id, status="running").first()
            or db.query(BotOrderAttempt.id).filter_by(account_id=account_id)
            .filter(BotOrderAttempt.status.in_(("pending", "submission_unknown"))).first()
            or _shared_broker_account_block(db, user_id=owner, account_id=account_id)):
        raise ValueError(practice.DENIED)
    return bots[0]


def change(db, owner, account_id, payload, client_factory):
    global _review, _version
    from .bot_service import _require_account_emergency_latch_clear
    config = _stopped(db, owner, account_id, payload.config_id)
    scope = _candidate(db, config)
    if not scope or payload.version != _version:
        raise ValueError(practice.DENIED)
    approve = payload.action == "approve"
    if approve:
        now = _now()
        if active_name(owner, account_id, config.id) or payload.expires_at not in _cutoffs(config, now):
            raise ValueError(practice.DENIED)
        # Factory releases the DB transaction before the single read-only observation.
        client = client_factory(db, user_id=owner)
        started = monotonic()
        accounts = client.list_accounts(only_active_accounts=False)
    else:
        db.rollback()

    config = _stopped(db, owner, account_id, payload.config_id, lock=True)
    if scope != _candidate(db, config, lock=True):
        raise ValueError(practice.DENIED)
    if approve:
        _require_account_emergency_latch_clear(db, user_id=owner, account_id=account_id)
    with _lock:
        now = _now()
        current = active_name(owner, account_id, config.id)
        if payload.version != _version or bool(current) == approve:
            raise ValueError(practice.DENIED)
        if approve:
            end = payload.expires_at.astimezone(timezone.utc)
            row = practice.check_observation(account_id, scope.name, accounts, started)
            if row.get("is_visible") is not True or end not in _cutoffs(config, now):
                raise ValueError(practice.DENIED)
            review = Review(scope, now, end, monotonic() + (end - now).total_seconds())
            topbot_audit.record(owner, account_id, "practice_review_confirmed", config_id=config.id,
                                personal_device=True, account_type="practice", copy_role="none",
                                reviewed_at=now, expires_at=end)
            _review = review
        else:
            _review = None
            topbot_audit.record(owner, account_id, "practice_review_revoked", config_id=config.id)
        _version = uuid4().hex
        return dict(account_id=account_id, config_id=config.id, approved=approve,
                    expires_at=_review.expires_at if _review else None)
