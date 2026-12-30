"""One-shot continuation of a pinned Practice run after a verified full switch.

The release administrator supplies the prior live review through a short-lived,
read-only file beside the host pin. Neither API input nor a persisted run can
supply dates. The receiving worker must itself have disarmed that exact run.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re

from ..models import BotConfig, BotDecision, BotRun, BotRuntimeLease
from . import bot_service, practice_accounts as practice, practice_session as session
from . import topbot_profit_guard as profit, topbot_reclaim
from .topbot import resolve_topbot_contract
from .topbot_strategy import daily_entry_limit_enabled
from .topbot_time_exit import pending_exits
from .topbot_wall_loss import WallLoss
from .trading_day import as_utc, trading_day_key


def require(condition):
    if not condition:
        raise ValueError(practice.DENIED)


def remaining(config, ends, now):
    """Only drop elapsed dates. Never refill an owner-approved schedule."""
    require(0 < len(ends) <= session.MAX_SESSIONS and tuple(sorted(set(ends))) == ends)
    last = now + timedelta(seconds=topbot_reclaim.LAST_ENTRY_BUFFER)
    dates = tuple(end for end in ends if end >= last)
    require(dates and dates == session._sessions(config, now)[:len(dates)])
    return dates


def claim(nonce, runtime):
    require(runtime and re.fullmatch(r"[0-9a-f]{32}", nonce))
    root = Path(os.environ["TOPSIGNAL_DEPTH_RECORDER_STATUS"]).parents[2]
    path = root / f"practice-deployment-{nonce}.json"
    require(not path.is_symlink() and path.stat().st_size <= 65536)
    data = json.loads(path.read_bytes())
    release = Path(__file__).resolve().parents[3]
    require(root / "releases" / release.name == release and data["release"] == release.name)
    with session._lock:
        stopped = runtime.deployment_stop
        require(stopped and stopped[:2] == (data["run_id"], data["config_id"]))
        runtime.deployment_stop = None
    return Deployment(data, stopped[2], stopped[3], root, runtime)


@dataclass
class Deployment:
    data: dict
    stopped_at: datetime
    version: str
    root: Path
    runtime: object
    observed: float | None = None
    guard_day: str | None = None
    lease_until: datetime | None = None

    @property
    def previous_id(self):
        return self.data["run_id"]

    def current(self, now):
        captured = datetime.fromisoformat(self.data["captured"])
        elapsed = session.monotonic() - self.data["tick"]
        require(captured <= self.stopped_at <= now and 0 <= elapsed <= 300
                and abs((now - captured).total_seconds() - elapsed) < 5
                and not (self.root / "runtime/STOP").exists()
                and not (self.root / "runtime/shutdown.request").exists()
                and self.runtime.task_healthy() and self.runtime.snapshot().owns_lease
                and not self.runtime._shutdown_requested.is_set() and not self.runtime._lease_lost.is_set())

    def check_binding(self, review, now, version, current):
        self.current(now)
        require(version == self.version and current is None and review.scope.pinned()
                and self.lease_until and now < self.lease_until
                and self.guard_day == trading_day_key(now)
                and now + timedelta(seconds=topbot_reclaim.LAST_ENTRY_BUFFER) <= review.sessions[0])

    def validate(self, db, config, *, lock=False):
        self.current(session._now())
        scope = session._candidate(db, config, lock=lock)
        require(scope and scope.config_id == self.data["config_id"]
                and scope.account_id == self.data["account_id"] and scope.name == self.data["name"]
                and config.strategy_params.get("practice_auto_resume") is True)
        settings = {c.name: str(getattr(config, c.name)) for c in BotConfig.__table__.columns
                    if c.name not in {"enabled", "updated_at"}}
        require(settings == self.data["settings"])
        session._stopped(db, scope.owner, scope.account_id, config.id, lock=lock)
        run = db.query(BotRun).filter_by(bot_config_id=config.id).order_by(BotRun.id.desc()).first()
        require(run and run.id == self.previous_id and run.status == "stopped" and not run.dry_run
                and str(run.user_id) == scope.owner and run.account_id == scope.account_id
                and run.stop_reason == "worker_restart_requires_rearm" and not run.last_error
                and as_utc(run.stopped_at) == self.stopped_at == as_utc(config.updated_at)
                and not db.query(BotDecision.id).filter_by(bot_run_id=run.id, action="STOP").first()
                and not pending_exits(db).filter_by(account_id=scope.account_id).first()
                and not bot_service._recent_live_submission_count(db, user_id=scope.owner, account_id=scope.account_id))
        bot_service._require_account_emergency_latch_clear(db, user_id=scope.owner, account_id=scope.account_id)
        ends = tuple(datetime.fromisoformat(d) for d in self.data["ends"])
        scheduled = run.raw_state.get("practice_schedule") is True
        require(scheduled is self.data["scheduled"])
        if not scheduled:
            require(ends == (session._cutoff(config, datetime.fromisoformat(self.data["captured"])),))
        dates = remaining(config, ends, session._now())
        return scope, dates

    def probe(self, db, client):
        """Do network reads before taking start locks. Recheck local state under lock."""
        config = db.get(BotConfig, self.data["config_id"])
        scope, _ = self.validate(db, config)
        owner, account = scope.owner, scope.account_id
        contract, cap = config.contract_id, config.max_trades_per_day if daily_entry_limit_enabled(config) else None
        limits = profit.configured_limits(config.strategy_params)
        now = session._now()
        loss = WallLoss.load(db, owner, account, config.id, now)
        db.rollback()
        require(resolve_topbot_contract(client) == contract)
        guard = profit.poll(owner, account, contract, client, limits, load_loss_scope=lambda at: loss)
        require(not guard["trigger"] and not guard["error"] and guard["has_open_position"] is False
                and guard["trading_day"] == trading_day_key(now))
        self.guard_day = guard["trading_day"]
        if cap is not None:
            _, count, _ = bot_service._fetch_account_daily_pnl(client, account_id=account, observed_at=session._now())
            require(count < cap)
        self.observed = session.monotonic()
        session._verify_flat(client, scope, client.list_accounts(only_active_accounts=False), self.observed)

    def prepare(self, db, config):
        from ..bot_worker import _LEASE_NAME
        scope, dates = self.validate(db, config, lock=True)
        # Keep this worker's ownership stable through the short binding transaction.
        lease = (db.query(BotRuntimeLease).filter_by(lease_name=_LEASE_NAME)
                 .populate_existing().with_for_update().one_or_none())
        now = session._now()
        require(lease and lease.owner_id == self.runtime.owner_id and as_utc(lease.acquired_at) <= self.stopped_at)
        self.lease_until = as_utc(lease.expires_at)
        require(self.observed is not None and 0 <= session.monotonic() - self.observed <= 10)
        guard = profit.read(scope.owner, scope.account_id, limit=profit.configured_limits(config.strategy_params))
        require(not guard["trigger"] and not guard["error"] and self.guard_day == guard["trading_day"])
        review = session.Review(scope, datetime.fromisoformat(self.data["captured"]), dates[-1],
                                session.monotonic() + (dates[-1] - now).total_seconds(),
                                dates, session._settings(config))
        return review, self.observed
