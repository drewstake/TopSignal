"""Owner reviews for the pinned Practice bot. Only a verified release may
transfer the unexpired dates of an already-running, opted-in review.
"""
from dataclasses import dataclass, replace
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
from .trading_day import TRADING_TZ, futures_session_is_open

MAX_SESSIONS = 5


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
    sessions: tuple[datetime, ...] = ()
    settings: tuple = ()
    run_id: int | None = None
    verified_until: datetime | None = None


_lock = RLock()
_review: Review | None = None
_version = uuid4().hex


def _now():
    return datetime.now(timezone.utc)


def _current(scope, now):
    """The owner's review can cover several dates. It is never an entry credential."""
    review = _review
    if (review and review.scope == scope and review.reviewed_at <= now < review.expires_at
            and monotonic() < review.deadline and scope.pinned()):
        if not review.sessions:
            return review if review.expires_at <= topbot_reclaim.session_cutoff(now) else None
        if review.run_id is None and now + timedelta(seconds=topbot_reclaim.LAST_ENTRY_BUFFER) > review.sessions[0]:
            return None
        # Don't move between reviewed dates on a jump of the host clock.
        if abs((review.expires_at - now).total_seconds() - (review.deadline - monotonic())) < 30:
            return review
    return None


def _entry_end(review, now):
    if not review.sessions:
        return review.expires_at
    end = review.verified_until
    if (review.run_id and end in review.sessions and now < end <= topbot_reclaim.session_cutoff(now)
            and topbot_reclaim.entry_open(now, reviewed_until=end)
            and futures_session_is_open(now, symbol="MNQ")):
        return end
    return None


def active_name(owner, account_id, config_id):
    with _lock:
        review = _review
        if not review:
            return None
        scope = review.scope
        now = _now()
        if ((owner, account_id, config_id) == (scope.owner, scope.account_id, scope.config_id)
                and _current(scope, now) and _entry_end(review, now)):
            return scope.name
        return None


def reviewed_until(config):
    """A session-specific limit for the one reviewed runner, never a saved preference."""
    with _lock:
        if (_review and practice.review_config(config)
                and active_name(str(config.user_id), config.account_id, config.id)):
            return _entry_end(_review, _now())
        return None


def _candidate(db, config, *, lock=False, allow_running=False):
    user = get_authenticated_user()
    if (not user or user.claims.get("amr") != ["trusted_device"] or not config
            or str(config.user_id) != user.user_id or (config.enabled and not allow_running)
            or not practice.review_config(config)):
        return None
    return _account_scope(db, config, lock=lock)


def _account_scope(db, config, *, lock):
    from .bot_service import _looks_like_live_funded_account
    query = db.query(Account).filter_by(user_id=config.user_id, provider="projectx", external_id=str(config.account_id))
    account = (query.populate_existing().with_for_update() if lock else query).one_or_none()
    if (not account or account.archived_at is not None or account.trade_data_source != "projectx"
            or account.account_state != "ACTIVE" or account.can_trade is not True or account.is_visible is not True
            or account.provider_simulated is not True or _looks_like_live_funded_account(account)
            or not re.fullmatch(r"PRAC-V2-[0-9]+-[0-9]+", account.name or "")):
        return None
    scope = Scope(str(config.user_id), config.account_id, account.name, config.id)
    return scope if scope.pinned() else None


def _cutoff(config, now):
    """Offer one entry expiry, only while an entry can still pass the buffer."""
    try:
        end = time.fromisoformat(config.trading_end_time)
    except (TypeError, ValueError):
        return None
    local_end = datetime.combine(now.astimezone(TRADING_TZ).date(), end, TRADING_TZ)
    cutoff = topbot_reclaim.session_cutoff(now, reviewed_until=local_end.astimezone(timezone.utc))
    return cutoff if now + timedelta(seconds=topbot_reclaim.LAST_ENTRY_BUFFER) <= cutoff else None


def _sessions(config, now):
    """Offer explicit New York dates, skipping closed and already finished sessions."""
    from .topbot_session import RUNNER_OPEN
    if config.trading_start_time != RUNNER_OPEN.strftime("%H:%M"):
        return ()
    first = now.astimezone(TRADING_TZ).date()
    result = []
    for offset in range(14):
        opens = datetime.combine(first + timedelta(days=offset), RUNNER_OPEN, TRADING_TZ).astimezone(timezone.utc)
        if not futures_session_is_open(opens, symbol="MNQ"):
            continue
        end = _cutoff(config, opens)
        if end and now + timedelta(seconds=topbot_reclaim.LAST_ENTRY_BUFFER) <= end:
            result.append(end)
            if len(result) == MAX_SESSIONS:
                break
    return tuple(result)


def status(db, config):
    """Local activity poll only. No login, stream, provider refresh or state change."""
    scope = _candidate(db, config, allow_running=True)
    if not scope:
        return None
    with _lock:
        now = _now()
        review = _current(scope, now)
        if config.enabled and not (review and review.run_id):
            return None
        return dict(version=_version, provider_name=scope.name, approved=bool(review),
                    expires_at=review.expires_at if review else _cutoff(config, now),
                    session_ends=review.sessions if review else _sessions(config, now),
                    session_verified=bool(review and review.sessions and _entry_end(review, now)))


def _settings(config):
    from .bot_service import _bot_config_evaluation_snapshot
    # The existing delivery monitor can roll a flat MNQ account with explicit opt-in.
    omit = {"enabled", "updated_at", "created_at"}
    if ((config.strategy_params or {}).get("auto_roll_mnq") is True
            and re.fullmatch(r"CON\.F\.US\.MNQ\.[HMUZ][0-9]{2}", config.contract_id or "")):
        omit.add("contract_id")
    return tuple(item for item in _bot_config_evaluation_snapshot(config) if item[0] not in omit)


def _requested_sessions(config, now, payload):
    if not payload.session_ends:
        if payload.expires_at != _cutoff(config, now):
            raise ValueError(practice.DENIED)
        return ()
    dates = _sessions(config, now)[:len(payload.session_ends)]
    if not payload.confirmed_automatic_entries or dates != tuple(payload.session_ends):
        raise ValueError(practice.DENIED)
    return dates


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
        if _current(scope, now):
            raise ValueError(practice.DENIED)
        sessions = _requested_sessions(config, now, payload)
        settings = _settings(config) if sessions else ()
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
        current = _current(scope, now)
        if payload.version != _version or bool(current) == approve:
            raise ValueError(practice.DENIED)
        if approve:
            end = payload.expires_at.astimezone(timezone.utc)
            row = practice.check_observation(account_id, scope.name, accounts, started)
            if (row.get("is_visible") is not True or sessions != _requested_sessions(config, now, payload)
                    or sessions and settings != _settings(config)):
                raise ValueError(practice.DENIED)
            review = Review(scope, now, end, monotonic() + (end - now).total_seconds(), sessions, settings)
            topbot_audit.record(owner, account_id, "practice_review_confirmed", config_id=config.id,
                                personal_device=True, account_type="practice", copy_role="none",
                                reviewed_at=now, expires_at=end, automatic_sessions=sessions)
            _review = review
        else:
            _review = None
            topbot_audit.record(owner, account_id, "practice_review_revoked", config_id=config.id)
        _version = uuid4().hex
        return dict(account_id=account_id, config_id=config.id, approved=approve,
                    expires_at=_review.expires_at if _review else None)


def _verify_flat(client, scope, accounts, started):
    row = practice.check_observation(scope.account_id, scope.name, accounts, started)
    if (row.get("is_visible") is not True
            or client.search_open_orders(account_id=scope.account_id) != []
            or client.search_open_positions(account_id=scope.account_id) != []
            or not 0 <= monotonic() - started <= 10):
        raise ValueError(practice.DENIED)


def prepare_start(db, config, client, version):
    """Only a second, explicit owner action can start one continuous scheduled run."""
    from .topbot_time_exit import pending_exits
    scope = _candidate(db, config)
    if not scope or pending_exits(db).filter_by(account_id=config.account_id).first():
        raise ValueError(practice.DENIED)
    _stopped(db, scope.owner, scope.account_id, config.id)
    with _lock:
        now = _now()
        review = _current(scope, now)
        if (not review or version != _version or not review.sessions or review.run_id
                or review.settings != _settings(config)):
            raise ValueError(practice.DENIED)
    started = monotonic()
    try:
        _verify_flat(client, scope, client.list_accounts(only_active_accounts=False), started)
    except Exception:
        _discard(review)
        raise
    return review, started


def has_schedule(config):
    with _lock:
        return bool(_review and _review.sessions and _review.scope.config_id == config.id)


def bind_start(prepared, run, *, deployment=None):
    """Consume the review once. The database marker alone never permits an entry."""
    global _review, _version
    review, started = prepared
    with _lock:
        now = _now()
        if (not 0 <= monotonic() - started <= 10
                or run.dry_run or not run.id or (str(run.user_id), run.account_id, run.bot_config_id)
                != (review.scope.owner, review.scope.account_id, review.scope.config_id)):
            raise ValueError(practice.DENIED)
        if deployment is None:
            if _current(review.scope, now) is not review:
                raise ValueError(practice.DENIED)
        else:
            # Never publish a transferable approval to the ordinary Start route.
            deployment.check_binding(review, now, _version, _review)
            topbot_audit.record(review.scope.owner, run.account_id, "practice_deployment_binding",
                                run_id=run.id, previous_run_id=deployment.previous_id,
                                config_id=run.bot_config_id, sessions=review.sessions)
            run.raw_state = {**run.raw_state, "deployment_from_run": deployment.previous_id}
            _version = uuid4().hex
        run.raw_state = {**run.raw_state, "practice_schedule": True}
        topbot_audit.record(review.scope.owner, run.account_id, "practice_schedule_started",
                            config_id=run.bot_config_id, run_id=run.id, sessions=review.sessions)
        _review = replace(review, run_id=run.id)


def _discard(review):
    global _review, _version
    with _lock:
        if _review is review:
            _review = None
            _version = uuid4().hex


def end_schedule(run_id):
    """A stopped, failed or blocked scheduled run can never be resumed."""
    with _lock:
        if _review and _review.run_id and _review.run_id == run_id:
            _discard(_review)


def settings_match(config):
    with _lock:
        return not has_schedule(config) or (config.enabled and _review.settings == _settings(config))


def permits_run(config_id, run_id):
    """A proof for a scheduled config must also match the one owner-started run."""
    with _lock:
        if _review and _review.sessions and _review.scope.config_id == config_id:
            return bool(_review.run_id and run_id == _review.run_id)
        return True


def schedule_state(run, config):
    """Called by the worker under the existing run lock before reading any signals."""
    with _lock:
        now = _now()
        review = _review
        if (not review or review.run_id != run.id or run.dry_run or not config.enabled
                or (str(run.user_id), run.account_id, run.bot_config_id)
                != (review.scope.owner, review.scope.account_id, review.scope.config_id)
                or review.settings != _settings(config) or not practice.review_config(config)):
            return "blocked"
        if now >= review.expires_at:
            return "expired"
        if not _current(review.scope, now):
            return "blocked"
        end = _cutoff(config, now)
        if (end is None or not topbot_reclaim.entry_open(now, reviewed_until=end)
                or not futures_session_is_open(now, symbol="MNQ")):
            return "waiting"
        if end not in review.sessions:
            return "blocked"
        return "ready" if review.verified_until == end else "verify"


def check_provider(run_id, client, accounts, started, *, opening):
    with _lock:
        if not _review or _review.run_id != run_id:
            raise ValueError(practice.DENIED)
        scope = _review.scope
    if opening:
        _verify_flat(client, scope, accounts, started)
    elif practice.check_observation(scope.account_id, scope.name, accounts, started).get("is_visible") is not True:
        raise ValueError(practice.DENIED)


def verify_open(db, run, config, accounts, started):
    """Recheck local eligibility after fresh broker reads. Only unlock today's window."""
    global _review
    from .bot_service import (_require_account_emergency_latch_clear, _shared_broker_account_block,
                              AccountEmergencyLatchActiveError)
    from .topbot_time_exit import pending_exits
    scope = _account_scope(db, config, lock=True)
    if (not scope or run.status != "running"
            or _shared_broker_account_block(db, user_id=scope.owner, account_id=scope.account_id)
            or pending_exits(db).filter_by(account_id=scope.account_id).first()
            or db.query(BotOrderAttempt.id).filter_by(account_id=scope.account_id)
            .filter(BotOrderAttempt.status.in_(("pending", "submission_unknown"))).first()):
        raise ValueError(practice.DENIED)
    try:
        _require_account_emergency_latch_clear(db, user_id=scope.owner, account_id=scope.account_id)
    except AccountEmergencyLatchActiveError as exc:
        raise ValueError(practice.DENIED) from exc
    with _lock:
        if (schedule_state(run, config) != "verify" or _review.scope != scope
                or practice.check_observation(scope.account_id, scope.name, accounts, started).get("is_visible") is not True):
            raise ValueError(practice.DENIED)
        end = _cutoff(config, _now())
        if end not in _review.sessions:
            raise ValueError(practice.DENIED)
        topbot_audit.record(scope.owner, scope.account_id, "practice_session_verified",
                            config_id=config.id, run_id=run.id, expires_at=end)
        _review = replace(_review, verified_until=end)
