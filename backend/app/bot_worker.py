from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from time import monotonic, perf_counter
from typing import Any, Callable
from uuid import uuid4

from .bot_worker_settings import BotWorkerSettings, worker_bool_env
from .bot_diagnostics import error_frames, event as diagnostic_event
from .services import practice_accounts, practice_session

from sqlalchemy import case, func, or_
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, load_only

from .models import (
    Account,
    AccountEmergencyAction,
    BotConfig,
    BotOrderAttempt,
    BotRun,
    BotRuntimeLease,
)
from .services.bot_execution_safety import (
    live_execution_environment_enabled,
    transition_bot_run,
)
from .services.bot_service import (
    BotWorkerLeaseToken,
    evaluate_bot_config,
    reconcile_unresolved_order_attempts,
)
from .services.bot_provider_health import BotProviderHealth, provider_health_message
from .services.projectx_client import PROJECTX_ERROR_NETWORK, ProjectXClient
from .services.projectx_transport import WorkerReadConnection
from .services.projectx_streaming_runtime import StreamingRuntime, create_streaming_runtime
from .services.topbot_rollover import DeliveryMonitor, RollTarget
from .services.topbot_time_exit import WorkerExitScan
from .services.trading_day import (
    futures_session_is_open,
    trading_day_bounds_utc,
    trading_day_date,
)


logger = logging.getLogger(__name__)

_LEASE_NAME = "recurring-bot-evaluator-v1"
_INTRADAY_TIMEFRAME_SECONDS = {
    "second": 1,
    "minute": 60,
    "hour": 60 * 60,
}


@dataclass(frozen=True)
class BotWorkerSnapshot:
    enabled: bool
    state: str
    owns_lease: bool
    started_at: datetime | None
    last_heartbeat_at: datetime | None
    last_cycle_completed_at: datetime | None
    last_success_at: datetime | None
    last_provider_success_at: datetime | None
    last_provider_check_at: datetime | None
    last_error_code: str | None
    provider_status: str
    active_runs: int
    evaluated_runs: int
    retrying_runs: int
    unresolved_live_submissions: int

    def public_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        for key in (
            "started_at",
            "last_heartbeat_at",
            "last_cycle_completed_at",
            "last_success_at",
            "last_provider_success_at",
            "last_provider_check_at",
        ):
            value = payload[key]
            payload[key] = _as_utc(value).isoformat() if value is not None else None
        return payload


@dataclass(frozen=True)
class BotRuntimeReadiness:
    ready: bool
    checks: dict[str, bool]
    counts: dict[str, int]
    state: str
    provider_status: str
    failed_checks: tuple[str, ...] = ()
    provider_health: dict[str, Any] | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "state": self.state,
            "provider_status": self.provider_status,
            "checks": dict(self.checks),
            "counts": dict(self.counts),
            "failed_checks": list(self.failed_checks),
            "provider_health": self.provider_health,
            "start_admission": {
                "dry_run": _start_admission(self, requested_live=False),
                "live": _start_admission(self, requested_live=True),
            },
        }


ClientFactory = Callable[..., ProjectXClient]


class BotWorkerRuntime:
    """Single-owner, closed-candle evaluator coordinated through the database.

    Configuration never authorizes routing. Dry runs may resume after restart;
    every provider-routing run is disarmed when a worker assumes ownership.
    """

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session],
        client_factory: ClientFactory,
        settings: BotWorkerSettings | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._execution_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bot-execution")
        from .services.market_archive_recovery import DecisionCommitRecovery
        self._archive_recovery = DecisionCommitRecovery(session_factory)
        self._recording_checked_at = 0.0
        self._recording_busy = False
        self._recording_lock = Lock()
        self._recording_state: dict[str, tuple[str, ...]] = {}
        self._recording_logged_at: dict[str, float] = {}
        self.client_factory = client_factory
        self.settings = settings or BotWorkerSettings.from_env()
        host = socket.gethostname()[:64] or "unknown-host"
        self.owner_id = f"{host}:{os.getpid()}:{uuid4()}"
        self.deployment_stop = None
        self._stop_event = asyncio.Event()
        self._entry_event = asyncio.Event()
        self._wall_reads = WorkerReadConnection()
        self._exit_scan = WorkerExitScan()
        self._entry_loop = None
        self._shutdown_requested = Event()
        self._lease_lost = Event()
        self._runner_task: asyncio.Task[None] | None = None
        self._shutdown_drain: asyncio.Task[bool] | None = None
        self._lease_task: asyncio.Task[None] | None = None
        self._state_lock = Lock()
        self._diagnostic_last_at = float("-inf")
        self._diagnostic_state = None
        self._runner_heartbeat_at: datetime | None = None
        self._snapshot = BotWorkerSnapshot(
            enabled=self.settings.enabled,
            state="disabled" if not self.settings.enabled else "starting",
            owns_lease=False,
            started_at=None,
            last_heartbeat_at=None,
            last_cycle_completed_at=None,
            last_success_at=None,
            last_provider_success_at=None,
            last_provider_check_at=None,
            last_error_code=None,
            provider_status="idle",
            active_runs=0,
            evaluated_runs=0,
            retrying_runs=0,
            unresolved_live_submissions=0,
        )
        # The first probe is due even during the machine's first minute of uptime.
        self._last_provider_probe = float("-inf")
        self._retry_not_before_by_run: dict[int, float] = {}
        self._retry_failures_by_run: dict[int, int] = {}
        self._blocked_episodes: dict[int, str] = {}
        self._delivery_monitors: dict[int, DeliveryMonitor] = {}
        self._provider_retry_not_before_by_user: dict[str, float] = {}
        self._provider_retry_failures_by_user: dict[str, int] = {}
        self._reconcile_retry_not_before = 0.0
        self._reconcile_retry_failures = 0
        self._account_streams: dict[tuple[str, int], StreamingRuntime] = {}
        self._archive_scopes = []
        self._archive_scope_check_at = 0.0
        self.provider_health = BotProviderHealth(
            self._client_for_user, interval=self.settings.provider_probe_seconds,
        )

    async def start(self) -> None:
        if (
            not self.settings.enabled or self._runner_task is not None
            or self._shutdown_drain is not None
            or (self._shutdown_requested.is_set() and self._account_streams)
        ):
            return
        self._stop_event.clear()
        if self._execution_pool is None:
            self._execution_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bot-execution")
        self._shutdown_requested.clear()
        from .services.topbot_reclaim_log import writer as reclaim_writer
        reclaim_writer.start()
        self._replace_snapshot(started_at=datetime.now(timezone.utc), state="electing")
        diagnostic_event(logger, "bot_worker_started", worker_id=self.owner_id,
                         poll_seconds=self.settings.poll_seconds,
                         lease_ttl_seconds=self.settings.lease_ttl_seconds)
        self._runner_task = asyncio.create_task(
            self._run_forever(), name="topsignal-recurring-bot-worker"
        )
        self._runner_task.add_done_callback(self._runner_finished)

    def request_stop(self) -> None:
        """Fence mutations immediately, even while Uvicorn drains requests."""
        self._shutdown_requested.set()
        self._stop_event.set()
        self._entry_event.set()

    def begin_shutdown(self) -> None:
        """Use the HTTP grace period for cleanup. Only lifespan stop may release the lease."""
        self.request_stop()
        if self.settings.enabled and self._shutdown_drain is None:
            self._shutdown_drain = asyncio.create_task(
                self._drain_before_release(), name="topsignal-worker-drain"
            )

    async def stop(self) -> bool:
        if not self.settings.enabled:
            self._replace_snapshot(state="disabled", owns_lease=False)
            return True
        self.request_stop()
        # A failed early drain is final for this switch. Do not retry it and
        # accidentally turn an incomplete shutdown into a clean handoff.
        if self._shutdown_drain is not None:
            drained = await asyncio.shield(self._shutdown_drain)
        else:
            drained = await self._drain_before_release()
        if not drained:
            return False
        await asyncio.to_thread(self._release_lease)
        if self._execution_pool is not None:
            self._execution_pool.shutdown(wait=False)
            self._execution_pool = None
        self._runner_task = None
        self._shutdown_drain = None
        self._replace_snapshot(state="stopped", owns_lease=False)
        return True

    async def _drain_before_release(self) -> bool:
        self._replace_snapshot(state="stopping")
        task = self._runner_task
        if task is not None:
            try:
                # Cancelling to_thread only cancels the awaiter: the evaluator
                # can still be in a broker call. Retain its task and lease until
                # it drains; the final routing fence observes shutdown now.
                await asyncio.wait_for(asyncio.shield(task), timeout=self.settings.shutdown_timeout_seconds)
            except asyncio.TimeoutError:
                self._replace_snapshot(last_error_code="worker_shutdown_incomplete")
                logger.critical("bot_worker_shutdown_incomplete")
                return False
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
            except Exception as exc:
                self._record_failure("worker_shutdown_task_error", exc)
        self._wall_reads.close()
        await self._stop_lease_heartbeat()
        await asyncio.to_thread(self._stop_account_streams)
        from .services.market_archive_collector import drain as drain_archive_collection
        from .services.market_archive_events import drain as drain_archive_events
        from .services.market_archive_decisions import drain as drain_archive_decisions
        from .services.topbot_reclaim import finish_reviews
        from .services.topbot_reclaim_log import writer as reclaim_writer
        from .shutdown import background_stop

        def drain_reviews():
            finish_reviews()
            return reclaim_writer.close()

        drains = dict(reviews=drain_reviews, decisions=drain_archive_decisions,
                      collection=drain_archive_collection, events=drain_archive_events)
        results = await asyncio.gather(*(background_stop(name, stop) for name, stop in drains.items()),
                                       return_exceptions=True)
        unfinished = [name for name, result in zip(drains, results) if result is not True]
        if unfinished:
            self._replace_snapshot(last_error_code="writer_shutdown_incomplete")
            logger.error("archive_writers_incomplete writers=%s", unfinished)
            logger.error("market_archive_shutdown_incomplete")
            return False
        from .services.market_archive import close_writers as close_archive_writers
        if not await background_stop("archive_connections", close_archive_writers):
            self._replace_snapshot(last_error_code="writer_shutdown_incomplete")
            logger.error("archive_connections_shutdown_incomplete")
            return False
        if self._account_streams:
            self._replace_snapshot(last_error_code="streaming_shutdown_incomplete")
            logger.critical("bot_worker_streaming_shutdown_incomplete")
            return False
        return True

    def snapshot(self) -> BotWorkerSnapshot:
        with self._state_lock:
            return self._snapshot

    def task_healthy(self, *, now: datetime | None = None) -> bool:
        return _local_worker_task_is_healthy(
            self,
            snapshot=self.snapshot(),
            now=_as_utc(now or datetime.now(timezone.utc)),
        )

    def _runner_finished(self, task: asyncio.Task[None]) -> None:
        if self._stop_event.is_set():
            return
        failure = None if task.cancelled() else task.exception()
        if failure is not None or task.cancelled():
            self._shutdown_requested.set()
            if self._lease_task is not None:
                self._lease_task.cancel()
            logger.critical(
                "bot_worker_task_crashed",
                extra={"error_type": "CancelledError" if task.cancelled() else type(failure).__name__},
            )
            self._replace_snapshot(
                state="crashed",
                owns_lease=False,
                last_error_code="worker_task_cancelled" if task.cancelled() else "worker_task_crashed",
            )

    async def _run_forever(self) -> None:
        self._entry_loop = asyncio.get_running_loop()
        recovered_for_ownership = False
        while not self._stop_event.is_set():
            try:
                owns_lease = await self._renew_lease_async()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_failure("lease_database_error", exc)
                owns_lease = False
            # This runner-only heartbeat proves the evaluator loop is still
            # iterating even while the independent lease task stays healthy.
            self._touch_runner_heartbeat()

            if not owns_lease:
                self._wall_reads.close()
                recovered_for_ownership = False
                await self._stop_lease_heartbeat()
                await asyncio.to_thread(self._stop_account_streams)
                self._replace_snapshot(state="standby", owns_lease=False)
                await self._wait(self.settings.poll_seconds)
                continue

            if self._lease_task is None:
                self._lease_lost.clear()
                self._lease_task = asyncio.create_task(
                    self._lease_heartbeat_loop(), name="topsignal-bot-lease-heartbeat"
                )
            self._replace_snapshot(state="recovering" if not recovered_for_ownership else "running", owns_lease=True)
            try:
                cycle = await self._run_cycle_async(not recovered_for_ownership)
                now = datetime.now(timezone.utc)
                recovered_for_ownership = self._replace_snapshot_if_lease_owned(
                    state="running",
                    owns_lease=True,
                    last_cycle_completed_at=now,
                    last_success_at=now if cycle["errors"] == 0 else self.snapshot().last_success_at,
                    last_error_code=None if cycle["errors"] == 0 else cycle["last_error_code"],
                    provider_status=cycle["provider_status"],
                    last_provider_success_at=cycle["last_provider_success_at"],
                    last_provider_check_at=cycle["last_provider_check_at"],
                    active_runs=cycle["active_runs"],
                    evaluated_runs=cycle["evaluated_runs"],
                    retrying_runs=cycle["retrying_runs"],
                    unresolved_live_submissions=cycle["unresolved"],
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._record_failure("worker_cycle_error", exc)
            if not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._entry_event.wait(), timeout=self.settings.poll_seconds)
                except asyncio.TimeoutError:
                    pass
                self._entry_event.clear()

        await self._stop_lease_heartbeat()
        await asyncio.to_thread(self._stop_account_streams)

    async def _run_cycle_async(self, startup_recovery: bool) -> dict[str, Any]:
        operation = asyncio.get_running_loop().run_in_executor(self._execution_pool, self._run_cycle, startup_recovery)
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            self._shutdown_requested.set()
            self._replace_snapshot(state="stopping", owns_lease=False, last_error_code="worker_task_cancelled")
            try:
                await operation
            except Exception as exc:
                self._record_failure("worker_cancelled_cycle_error", exc)
            raise

    async def _lease_heartbeat_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                await self._wait(self.settings.lease_heartbeat_seconds)
                if self._stop_event.is_set():
                    break
                try:
                    renewed = await self._renew_lease_async()
                except Exception as exc:
                    self._record_failure("lease_heartbeat_error", exc)
                    renewed = False
                if not renewed:
                    self._lease_lost.set()
                    self._replace_snapshot(state="lease_lost", owns_lease=False)
                    return
        finally:
            self._lease_task = None

    async def _renew_lease_async(self) -> bool:
        operation = asyncio.get_running_loop().run_in_executor(self._execution_pool, self._acquire_or_renew_lease)
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            # A cancelled await cannot cancel the synchronous DB transaction.
            # Drain it before cleanup can release the lease; otherwise a late
            # renewal can resurrect a stopped owner after the release.
            await operation
            raise

    async def _stop_lease_heartbeat(self) -> None:
        task = self._lease_task
        if task is None or task is asyncio.current_task():
            return
        if not task.cancelling():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._lease_task = None

    def _wake_for_entry(self):
        loop = self._entry_loop
        if loop and not self._shutdown_requested.is_set() and not loop.is_closed():
            loop.call_soon_threadsafe(self._entry_event.set)

    async def _wait(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _run_cycle(self, startup_recovery: bool) -> dict[str, Any]:
        if startup_recovery:
            self._exit_scan = WorkerExitScan()
        now = self._clock()
        queued_at = monotonic()
        errors = 0
        last_error_code: str | None = None
        evaluated_runs = 0
        prior_snapshot = self.snapshot()
        provider_status = _fresh_provider_status(
            prior_snapshot,
            now=now,
            max_age_seconds=self.settings.provider_probe_seconds * 2,
        )
        provider_success_at = prior_snapshot.last_provider_success_at
        provider_check_at = prior_snapshot.last_provider_check_at

        with self.session_factory() as db:
            if startup_recovery:
                self.deployment_stop = None
                stopped = _disarm_recovered_live_runs(db, now=now)
            run_ids = _select_latest_running_run_ids(db, now=now)
            db.commit()
            if startup_recovery:
                # This is evidence of this worker's own stop, never permission to run.
                self.deployment_stop = stopped
            unresolved = _unresolved_live_submission_count(db)
            active_users = {
                str(user_id) for (user_id,) in db.query(BotRun.user_id).filter(
                    BotRun.id.in_(run_ids) if run_ids else False
                ).distinct().all()
            }
        active_run_ids = set(run_ids)
        self._delivery_monitors = {k: v for k, v in self._delivery_monitors.items() if k in active_run_ids}
        self._blocked_episodes = {k: v for k, v in self._blocked_episodes.items() if k in active_run_ids}
        self._retry_not_before_by_run = {
            run_id: retry_at
            for run_id, retry_at in self._retry_not_before_by_run.items()
            if run_id in active_run_ids
        }
        self._retry_failures_by_run = {
            run_id: failures
            for run_id, failures in self._retry_failures_by_run.items()
            if run_id in active_run_ids
        }
        self._provider_retry_failures_by_user = {
            user_id: failures for user_id, failures in self._provider_retry_failures_by_user.items()
            if user_id in active_users
        }
        self._provider_retry_not_before_by_user = {
            user_id: retry_at for user_id, retry_at in self._provider_retry_not_before_by_user.items()
            if user_id in active_users
        }
        self._sync_archive_collection()
        self._sync_account_streams(run_ids)

        blocked_accounts: set[tuple[str, int]] = set()
        if unresolved and monotonic() >= self._reconcile_retry_not_before:
            outcomes = self._reconcile_unresolved_accounts(now=now)
            unresolved = outcomes["unresolved"]
            blocked_accounts = outcomes["blocked_accounts"]
            if outcomes["errors"]:
                errors += outcomes["errors"]
                last_error_code = outcomes["last_error_code"]
                provider_status = outcomes["provider_status"]
                provider_check_at = now
                self._reconcile_retry_failures += 1
                self._reconcile_retry_not_before = monotonic() + _retry_delay_seconds(
                    outcomes["last_exception"],
                    failures=self._reconcile_retry_failures,
                    key="reconciliation",
                    maximum=self.settings.max_retry_backoff_seconds,
                )
            else:
                provider_status = "ok"
                provider_success_at = now
                provider_check_at = now
                self._reconcile_retry_failures = 0
                self._reconcile_retry_not_before = 0.0
        elif unresolved:
            blocked_accounts = self._unresolved_account_keys()

        # Timed exits survive disarmed/stopped runs and run independently of
        # candle boundaries, market-data requests and model availability.
        if _background_live_execution_enabled():
            from .services.topbot_time_exit import process_time_exit
            with self.session_factory() as db:
                exits = [(row.id, row.user_id, row.account_id, row.raw_request["timeExit"]["status"],
                          row.raw_request["timeExit"]["deadline"])
                         for row in self._exit_scan.load(db)]
            for entry_id, user_id, account_id, status, deadline in exits:
                if self._shutdown_requested.is_set() or self._lease_lost.is_set():
                    break
                if status == "review":
                    blocked_accounts.add((user_id, account_id))
                    errors += 1
                    last_error_code = "exit_review_required"
                    continue
                try:
                    with self.session_factory() as db:
                        complete = process_time_exit(
                            db, entry_id=entry_id, client=self._client_for_user(user_id),
                            clock=self._clock, queued_at=queued_at,
                            worker_lease_token=BotWorkerLeaseToken(
                                lease_name=_LEASE_NAME, owner_id=self.owner_id,
                                lease_ttl_seconds=self.settings.lease_ttl_seconds,
                                mutation_allowed=lambda: (
                                    not self._shutdown_requested.is_set() and self.snapshot().owns_lease
                                ),
                            ),
                        )
                        db.commit()
                    if not complete:
                        blocked_accounts.add((user_id, account_id))
                        if self._clock() >= _as_utc(datetime.fromisoformat(deadline)):
                            errors += 1
                            last_error_code = ("exit_accounting_pending" if status == "accounting"
                                               else "mathematical_time_exit_pending")
                            provider_status = "error"
                except Exception as exc:
                    blocked_accounts.add((user_id, account_id))
                    errors += 1
                    last_error_code = "mathematical_time_exit_pending"
                    logger.error("mathematical_time_exit_pending", extra={"error_type": type(exc).__name__})

        probe_due = monotonic() - self._last_provider_probe >= self.settings.provider_probe_seconds
        probed_users: set[str] = set()
        for run_id in run_ids:
            if self._shutdown_requested.is_set() or self._lease_lost.is_set():
                break
            if monotonic() < self._retry_not_before_by_run.get(run_id, 0.0):
                continue
            try:
                result = self._process_run(
                    run_id=run_id,
                    now=now,
                    startup_recovery=startup_recovery,
                    blocked_accounts=blocked_accounts,
                    probe_provider=probe_due,
                    probed_users=probed_users,
                )
                if result["evaluated"]:
                    evaluated_runs += 1
                if result["provider_ok"]:
                    if not errors:
                        provider_status = "ok"
                    provider_success_at = now
                    provider_check_at = now
                self._retry_not_before_by_run.pop(run_id, None)
                self._retry_failures_by_run.pop(run_id, None)
                if result.get("lease_lost"):
                    last_error_code = "worker_lease_lost"
                    break
            except Exception as exc:
                errors += 1
                last_error_code = _safe_error_code(exc)
                provider_status = "throttled" if getattr(exc, "status_code", None) == 429 else "error"
                provider_check_at = now
                failures = self._retry_failures_by_run.get(run_id, 0) + 1
                self._retry_failures_by_run[run_id] = failures
                self._retry_not_before_by_run[run_id] = monotonic() + _retry_delay_seconds(
                    exc,
                    failures=failures,
                    key=str(run_id),
                    maximum=self.settings.max_retry_backoff_seconds,
                )
                logger.error(
                    "bot_worker_run_failed",
                    extra={"bot_run_id": run_id, "error_type": type(exc).__name__,
                           "error_frames": error_frames(exc),
                           "reason_code": last_error_code, "status_code": getattr(exc, "status_code", None),
                           "failure_count": failures,
                           "retry_delay_seconds": max(0, self._retry_not_before_by_run[run_id] - monotonic())},
                )
                try:
                    from .services.topbot_audit import record
                    with self.session_factory() as audit_db:
                        audit_run = audit_db.get(BotRun, run_id)
                        if audit_run:
                            record(str(audit_run.user_id), audit_run.account_id, "worker_run_error",
                                   run_id=run_id, error_type=type(exc).__name__, reason=last_error_code,
                                   retry_seconds=max(0, self._retry_not_before_by_run[run_id]-monotonic()))
                except Exception:
                    logger.critical("topbot_audit_write_failed", extra={"bot_run_id": run_id})
        if probe_due:
            self._last_provider_probe = monotonic()

        with self.session_factory() as db:
            active_runs = _active_armed_run_count(db)
            unresolved = _unresolved_live_submission_count(db)

        if active_runs and provider_status == "idle":
            provider_status = "unknown"
        if provider_status == "ok" and (
            self._retry_failures_by_run or self._provider_retry_failures_by_user
            or (unresolved and self._reconcile_retry_failures)
        ):
            provider_status = "error"
        return {
            "errors": errors,
            "last_error_code": last_error_code,
            "provider_status": provider_status,
            "last_provider_success_at": provider_success_at,
            "last_provider_check_at": provider_check_at,
            "active_runs": active_runs,
            "evaluated_runs": evaluated_runs,
            "retrying_runs": sum(
                monotonic() < retry_at
                for retry_at in self._retry_not_before_by_run.values()
            ),
            "unresolved": unresolved,
        }

    def _observe_daily_block(self, run_id, owner, contract, params, guard, last_live_episode, client):
        """Evaluate an armed, latched run without creating an order or a live decision."""
        from .services import blocked_trades, bot_service, topbot_strategy
        from .services.instruments import load_instrument_specs
        from .services.topbot_depth import feed, utc
        from .services.topbot_instrument_pause import snapshot as instrument_pause
        from .models import BotDecision

        depth = feed.snapshot(owner, contract)
        episode = depth.get("episode_at")
        if (not episode or episode in (last_live_episode, self._blocked_episodes.get(run_id))
                or not depth.get("evidence", {}).get("capture_id")):
            return
        at = utc(depth["checked_at"])
        signal = topbot_strategy.evaluate([], strategy_params=params, observation=depth, now=at, contract_id=contract)
        if (signal.action == "HOLD" or not guard.get("triggered_at")
                or utc(episode) + timedelta(seconds=params.get("persistence_seconds", 30)) < utc(guard["triggered_at"])):
            return
        with self.session_factory() as db:
            run = db.get(BotRun, run_id)
            config = db.get(BotConfig, run.bot_config_id) if run else None
            if (not config or _run_disarm_reason(run, config) or run.dry_run or instrument_pause(run)
                    or config.contract_id != contract or config.strategy_params != params):
                return
            account = bot_service._require_owned_account(db, user_id=owner, account_id=config.account_id)
            spec = load_instrument_specs(db).get("MNQ")
            if bot_service._strategy_protection_block(db, config=config, signal=signal, contract_id=contract,
                                                      symbol="MNQ", instrument_spec=spec):
                return
            version = bot_service._bot_config_evaluation_snapshot(config)
            decision = BotDecision(action=signal.action, price=signal.price, raw_payload=signal.raw_payload,
                                   quantity=params.get("entry_contracts", 1))
            started = monotonic()
            blocks = bot_service.evaluate_risk_gates(
                db, user_id=owner, config=config, account=account, latest_candle=None, contract_id=contract,
                symbol="MNQ", action=signal.action, target_position_qty=signal.raw_payload["target_position_qty"],
                dry_run=False, confirm_live_order_routing=True, client=client, instrument_spec=spec,
                decision=decision, reconcile_live_submissions=False, observe_daily_guard=False)
            if (monotonic() - started > bot_service._LIVE_PREFLIGHT_MAX_DURATION_SECONDS
                    or guard["trigger"] not in {b.code for b in blocks}):
                return
            # Recheck operator and configuration changes after the broker reads.
            db.refresh(run)
            db.refresh(config)
            if (_run_disarm_reason(run, config) or instrument_pause(run)
                    or bot_service._bot_config_evaluation_snapshot(config) != version
                    or db.query(BotOrderAttempt.id).filter_by(user_id=owner, account_id=config.account_id,
                        execution_mode="live").filter(BotOrderAttempt.status.in_(("pending","submission_unknown"))).first()
                    or bot_service._recent_live_submission_count(db, user_id=owner, account_id=config.account_id)):
                return
            receipt = blocked_trades.candidate(config, decision, blocks, run_id=run_id)
        if receipt:
            blocked_trades.enqueue(receipt)
        self._blocked_episodes[run_id] = episode

    def _process_run(
        self,
        *,
        run_id: int,
        now: datetime,
        startup_recovery: bool,
        blocked_accounts: set[tuple[str, int]],
        probe_provider: bool,
        probed_users: set[str],
    ) -> dict[str, bool]:
        with self.session_factory() as db:
            row = (
                db.query(BotRun, BotConfig)
                .join(BotConfig, BotConfig.id == BotRun.bot_config_id)
                .filter(BotRun.id == run_id)
                .with_for_update()
                .one_or_none()
            )
            if row is None:
                return {"evaluated": False, "provider_ok": False}
            run, config = row
            if run.status != "running":  # An operator can stop it after the scheduling query.
                return {"evaluated": False, "provider_ok": False}
            invalid_reason = _run_disarm_reason(run, config)
            if invalid_reason is not None:
                transition_bot_run(run, "blocked", reason=invalid_reason, now=now)
                db.commit()
                logger.error(
                    "bot_worker_disarmed_invalid_run",
                    extra={"bot_run_id": int(run.id), "reason_code": invalid_reason},
                )
                return {"evaluated": False, "provider_ok": False}

            state = dict(run.raw_state) if isinstance(run.raw_state, dict) else {}
            schedule = None
            if state.get("practice_schedule") is True:
                schedule = practice_session.schedule_state(run, config)
                if (not _background_live_execution_enabled() or state.get("practice_auto_resume_pending")
                        or (schedule == "verify" and (str(run.user_id), int(run.account_id)) in blocked_accounts)):
                    schedule = "blocked"
                if schedule in ("expired", "blocked"):
                    config.enabled = False
                    transition_bot_run(run, "stopped" if schedule == "expired" else "blocked",
                                       reason=f"practice_schedule_{schedule}", now=now)
                    db.commit()
                    return {"evaluated": False, "provider_ok": False}
            if startup_recovery:
                state["worker_recovered_at"] = now.isoformat()
                state["worker_recovered_stale_heartbeat"] = _heartbeat_is_stale(
                    run.last_heartbeat_at,
                    now=now,
                    stale_after_seconds=self.settings.lease_ttl_seconds,
                )
            state["phase"] = "instrument_wait" if state.get("instrument_pause") else "idle"
            run.raw_state = state
            run.last_heartbeat_at = now
            user_id = str(run.user_id)
            account_id = int(run.account_id)
            config_id = int(config.id)
            archive_contract = str(config.contract_id) if str(config.strategy_type) == "topbot_adaptive" else None
            scheduled_close = latest_closed_candle_boundary(
                unit=str(config.timeframe_unit),
                unit_number=int(config.timeframe_unit_number),
                symbol=str(config.symbol or config.contract_id or ""),
                now=now,
                grace_seconds=self.settings.candle_close_grace_seconds,
            )
            evaluation_due = _evaluation_is_due(
                run,
                scheduled_close=scheduled_close,
                grace_seconds=self.settings.candle_close_grace_seconds,
            )
            evaluation_due = evaluation_due and now >= scheduled_close + timedelta(
                seconds=self.settings.candle_close_grace_seconds
                + _deterministic_jitter_seconds(
                    f"{user_id}:{config_id}:{scheduled_close.isoformat()}",
                    self.settings.max_schedule_jitter_seconds,
                )
            )
            from .services.topbot_strategy import selected as dom_selected
            dom_run = str(config.strategy_type) == "topbot_adaptive" and dom_selected(config.strategy_params)
            profit_guard_live = dom_run and not bool(run.dry_run)
            dom_params = dict(config.strategy_params or {})
            roll_target = None
            if profit_guard_live and dom_params.get("auto_roll_mnq") is True:
                from .services.bot_service import _bot_config_evaluation_snapshot
                roll_target = RollTarget(run_id, config_id, user_id, account_id, archive_contract,
                                         _bot_config_evaluation_snapshot(config))
            else:
                self._delivery_monitors.pop(run_id, None)
            trading_hours = (config.trading_start_time, config.trading_end_time)
            last_dom_episode = state.get("dom_episode_evaluated")
            resume_pending = state.get("practice_auto_resume_pending") is True
            from .services import topbot_reclaim as reclaim
            from .services.topbot_reclaim_review import observe, route
            wall = dom_run and reclaim.selected(dom_params)
            reviewed_until = None
            ticket = None
            marks = None
            if wall and schedule in (None, "ready"):
                if profit_guard_live:
                    reviewed_until = practice_session.reviewed_until(config)
                    if schedule and not reviewed_until:
                        db.commit()
                        return {"evaluated": False, "provider_ok": False}
                filled = reclaim.filled_levels(db, run, now)
                ticket = reclaim.checkpoint(run, config, self._wake_for_entry, now, filled,
                                            reviewed_until=reviewed_until)
                if ticket and ticket[1]:
                    marks = {"checkpoint": perf_counter()}
            db.commit()
            reclaim.release(ticket)
            if marks:
                marks["reservation_commit"] = perf_counter()
            account_blocked = (user_id, account_id) in blocked_accounts

        if monotonic() < self._provider_retry_not_before_by_user.get(user_id, 0.0):
            route(ticket, "provider_retry")
            return {"evaluated": False, "provider_ok": False}
        try:
            client = self._client_for_user(user_id)
        except Exception as exc:
            route(ticket, "provider_unavailable")
            self._schedule_provider_retry(user_id, exc)
            raise
        provider_ok = False
        if resume_pending and not account_blocked:
            if not self._validate_practice_resume(run_id, user_id, account_id, client, now):
                route(ticket, "practice_verification")
                return {"evaluated": False, "provider_ok": False}
            provider_ok = True
            probed_users.add(user_id)
        # A protected position or scheduled entry pause must not suppress the
        # read-only connectivity probe. Otherwise readiness expires even while
        # independent position management is successfully contacting the broker.
        opening = schedule == "verify" and not account_blocked
        if opening or (probe_provider and user_id not in probed_users):
            probed_users.add(user_id)
            try:
                started = monotonic()
                accounts = client.list_accounts(only_active_accounts=False)
                self._refresh_account_classifications(user_id, accounts, datetime.now(timezone.utc))
                if schedule:
                    practice_session.check_provider(run_id, client, accounts, started, opening=opening)
                    if opening:
                        self._check_scheduled_run(run_id, accounts=accounts, started=started)
            except Exception as exc:
                route(ticket, "provider_check_failed")
                if schedule and (opening or isinstance(exc, ValueError)):
                    self._check_scheduled_run(run_id, block="practice_verification_failed")
                self._schedule_provider_retry(user_id, exc)
                raise
            provider_ok = True
            self._clear_provider_retry(user_id)
        if account_blocked:
            route(ticket, "position_or_reconciliation_pending")
            return {"evaluated": False, "provider_ok": provider_ok}
        if dom_run:
            from .services.topbot_depth import feed
            feed.ensure(user_id, archive_contract, client, dom_params.get("imbalance_threshold", .1),
                        persistence_seconds=30 if wall else dom_params.get("persistence_seconds", 30))
            if schedule in ("waiting", "verify"):
                # Keep the running bot's capture and independent protection alive.
                # Only a verified cycle may attach a detector for a fresh approach.
                return {"evaluated": False, "provider_ok": provider_ok}
            if profit_guard_live and _background_live_execution_enabled():
                from .services import topbot_profit_guard
                if wall and isinstance(client, ProjectXClient):
                    client = client.for_worker_reads(self._wall_reads, user_id, account_id)
                try:
                    def load_loss_scope(at):
                        from .services.topbot_wall_loss import WallLoss
                        with self.session_factory() as session:
                            return WallLoss.load(session, user_id, account_id, config_id, at)
                    scope = {"load_loss_scope": load_loss_scope} if wall else {}
                    if marks:
                        marks["worker_checks"] = perf_counter()
                        scope["marks"] = marks
                        scope["verify_flat"] = True
                    guard = topbot_profit_guard.poll(user_id, account_id, archive_contract, client,
                                                     topbot_profit_guard.configured_limits(dom_params), **scope)
                    if marks:
                        marks["pnl_commit"] = perf_counter()
                except Exception:
                    try:
                        topbot_profit_guard.mark_unavailable(user_id, account_id)
                    except Exception:
                        logger.error("topbot_profit_guard_storage_unavailable", extra={"bot_run_id": run_id})
                    logger.warning("topbot_profit_guard_unavailable", extra={"bot_run_id": run_id})
                    route(ticket, "daily_limits_unavailable")
                    return {"evaluated": False, "provider_ok": False}
                if schedule and guard["trigger"]:
                    self._check_scheduled_run(run_id, block="practice_daily_stop")
                    route(ticket, guard["trigger"])
                    return {"evaluated": False, "provider_ok": True}
                if roll_target and not guard.get("has_open_position"):
                    monitor = self._delivery_monitors.setdefault(run_id, DeliveryMonitor())
                    token = BotWorkerLeaseToken(
                        lease_name=_LEASE_NAME, owner_id=self.owner_id,
                        lease_ttl_seconds=self.settings.lease_ttl_seconds,
                        mutation_allowed=lambda: (not self._shutdown_requested.is_set()
                                                  and self.snapshot().owns_lease
                                                  and _background_live_execution_enabled()),
                    )
                    if not monitor.entry_ready(roll_target, client, self.session_factory, token,
                                               lambda r, c: _run_disarm_reason(r, c) is None):
                        if monitor.status == "rolled":
                            self._blocked_episodes.pop(run_id, None)
                        route(ticket, "delivery_check")
                        return {"evaluated": False, "provider_ok": provider_ok}
                if guard["trigger"]:
                    if wall:
                        route(ticket, guard["trigger"])
                        return {"evaluated": False, "provider_ok": True}
                    try:
                        self._observe_daily_block(run_id, user_id, archive_contract, dom_params,
                                                  guard, last_dom_episode, client)
                    except Exception:
                        logger.exception("blocked_trade_observation_failed", extra={"bot_run_id": run_id})
                    return {"evaluated": False, "provider_ok": True}
                if guard.get("has_open_position"):
                    route(ticket, "position_open")
                    # Keep the run armed. Position management runs independently
                    # and the next worker pass reads the broker again.
                    return {"evaluated": False, "provider_ok": True}
            from .services.topbot_session import runner_entry_pause_reason
            if runner_entry_pause_reason(now, symbol=archive_contract or "MNQ", trading_hours=trading_hours,
                                         reviewed_until=reviewed_until):
                route(ticket, "session_paused")
                # Scheduled downtime is idle, not a rejected BUY/SELL. Keep the
                # run armed and leave qualifying episodes unconsumed. Position
                # reconciliation and profit protection still run independently.
                return {"evaluated": False, "provider_ok": provider_ok}
            from .services.topbot_instrument_pause import entry_pause_reason
            if entry_pause_reason(state.get("instrument_pause"), contract_id=archive_contract,
                                  now=datetime.now(timezone.utc)):
                route(ticket, "instrument_paused")
                return {"evaluated": False, "provider_ok": provider_ok}
            # The cycle timestamp predates database/provider I/O. New ticks can
            # arrive during that work; compare their age with the clock read
            # under the feed lock, not with the earlier scheduling timestamp.
            depth = (reclaim.snapshot(user_id, account_id, archive_contract) if wall
                     else feed.snapshot(user_id, archive_contract))
            if marks:
                marks["delivery_session_and_book"] = perf_counter()
                observe(ticket[0].review, "recheck", ticket[1], depth, marks)
            if wall and not depth.get("ready"):
                route(ticket, "expired_before_evaluation")
            roll = state.get("mnq_rollover")
            if roll and roll["contract_id"] == archive_contract and depth.get("episode_at"):
                # A shared book might already have an episode from before this roll.
                if datetime.fromisoformat(depth["episode_at"]) <= datetime.fromisoformat(roll["at"]):
                    route(ticket, "previous_delivery")
                    return {"evaluated": False, "provider_ok": provider_ok}
            # Record each qualifying episode once. Idle decisions retain the
            # existing candle cadence rather than writing depth ticks to SQL.
            evaluation_due = evaluation_due or bool(depth.get("ready") and depth.get("episode_at")
                and depth["episode_at"] != last_dom_episode
                and (wall or (abs(depth.get("imbalance", 0)) >= dom_params.get("imbalance_threshold", .1)
                              and depth.get("persistence_seconds", 0) >= dom_params.get("persistence_seconds", 30))))
        if not evaluation_due:
            route(ticket, "already_evaluated")
            return {"evaluated": False, "provider_ok": provider_ok}

        with self.session_factory() as db:
            row = (
                db.query(BotRun, BotConfig)
                .join(BotConfig, BotConfig.id == BotRun.bot_config_id)
                .filter(BotRun.id == run_id)
                .one_or_none()
            )
            if row is None:
                route(ticket, "run_removed")
                return {"evaluated": False, "provider_ok": provider_ok}
            current_run, current_config = row
            if roll_target and _bot_config_evaluation_snapshot(current_config) != roll_target.version:
                route(ticket, "settings_changed")
                return {"evaluated": False, "provider_ok": provider_ok}
            invalid_reason = _run_disarm_reason(current_run, current_config)
            if invalid_reason is not None:
                route(ticket, invalid_reason)
                return {"evaluated": False, "provider_ok": provider_ok}
            live_run = not bool(current_run.dry_run)
            if live_run and not _background_live_execution_enabled():
                route(ticket, "worker_disabled")
                transition_bot_run(
                    current_run,
                    "blocked",
                    reason="background_live_execution_not_enabled",
                    now=now,
                )
                db.commit()
                return {"evaluated": False, "provider_ok": provider_ok}

            try:
                result = evaluate_bot_config(
                    db,
                    user_id=str(current_run.user_id),
                    config=current_config,
                    account=None,
                    client=client,
                    run=current_run,
                    dry_run=bool(current_run.dry_run),
                    confirm_live_order_routing=live_run,
                    preserve_run_on_transient_pre_routing_error=True,
                    worker_lease_token=BotWorkerLeaseToken(
                        lease_name=_LEASE_NAME,
                        owner_id=self.owner_id,
                        lease_ttl_seconds=self.settings.lease_ttl_seconds,
                        mutation_allowed=lambda: (
                            not self._shutdown_requested.is_set()
                            and self.snapshot().owns_lease
                        ),
                    ),
                )
                lease_lost = any(
                    str(event.code) == "worker_lease_lost"
                    for event in result.risk_events
                )
                if result.run is not None and str(result.run.status) == "running":
                    state = dict(result.run.raw_state) if isinstance(result.run.raw_state, dict) else {}
                    if lease_lost:
                        state["phase"] = "retry_wait"
                    else:
                        state["worker_last_scheduled_close_at"] = scheduled_close.isoformat()
                        state["phase"] = "instrument_wait" if state.get("instrument_pause") else "idle"
                        if dom_run and depth.get("episode_at") and (
                                wall or depth.get("persistence_seconds", 0) >= dom_params.get("persistence_seconds", 30)):
                            state["dom_episode_evaluated"] = depth["episode_at"]
                    result.run.raw_state = state
                committed_context = {
                    "bot_run_id": run_id, "bot_config_id": current_config.id,
                    "correlation_id": getattr(result, "correlation_id", None),
                    "evaluation_status": getattr(result, "status", None),
                }
                # Snapshot before commit expires ORM attributes. Research still
                # writes only AFTER a successful execution commit and lease check.
                prepared_forward = None
                prepared_archive = None
                blocked_receipt = None
                halt = (current_run.raw_state or {}).get("instrument_pause") if dom_run and live_run else None
                if dom_run and live_run and not lease_lost and not halt and result.status == "risk_blocked":
                    try:
                        from .services.blocked_trades import candidate
                        blocked_receipt = candidate(current_config, result.decision, result.risk_events, run_id=run_id)
                    except Exception:
                        logger.exception("blocked_trade_prepare_failed", extra={"bot_run_id": run_id})
                if not lease_lost:
                    try:
                        from .services.market_archive import prepare_decision, failure
                        # Memory only. Local archive I/O must never run while this
                        # execution transaction is open; the copy is written by a
                        # bounded background writer after the commit below.
                        prepared_archive = prepare_decision(result)
                    except Exception as exc:
                        failure(user_id, "decision_prepare", exc)
                    try:
                        from .services.forward_results import prepare_committed_record
                        prepared_forward = prepare_committed_record(result)
                    except Exception:
                        logger.exception("forward_results_prepare_failed")
                commit_started = monotonic()
                if ticket and ticket[1]:
                    route_codes = [str(event.code) for event in result.risk_events]
                    route_id = getattr(result.decision, "id", None)
                try:
                    db.commit()
                except Exception:
                    # Keep the evidence, explicitly unconfirmed; recovery confirms it
                    # only if the exact decision later proves to be committed.
                    from .services.market_archive_decisions import submit as submit_archive_decision
                    submit_archive_decision(prepared_archive, committed=False)
                    raise
                commit_ms = round((monotonic() - commit_started) * 1000, 3)
                if ticket and ticket[1]:
                    route(ticket, result.status, codes=route_codes, decision_id=route_id)
                if halt and not lease_lost:
                    try:
                        from .services.blocked_trades import record_halt
                        record_halt(user_id, account_id, config_id, halt)
                    except Exception:
                        logger.exception("blocked_trade_halt_record_failed", extra={"bot_run_id": run_id})
                if blocked_receipt:
                    try:
                        from .services.blocked_trades import enqueue
                        enqueue(blocked_receipt)
                    except Exception:
                        logger.exception("blocked_trade_record_failed", extra={"bot_run_id": run_id})
                if dom_run:
                    from .services.topbot_audit import record
                    record(user_id, account_id, "evaluation_committed", **committed_context)
                if prepared_archive is not None:
                    archive_started = monotonic()
                    from .services.market_archive_decisions import submit as submit_archive_decision
                    submit_archive_decision(prepared_archive, committed=True)
                    diagnostic_event(logger, "bot_evaluation_stage_timing", stage="market_archive_enqueue",
                                     duration_ms=round((monotonic() - archive_started) * 1000, 3), **committed_context)
                if prepared_forward is not None and isinstance(prepared_forward.get('timing'), dict):
                    prepared_forward['timing']['execution_commit_ms'] = commit_ms
                diagnostic_event(logger, "bot_evaluation_stage_timing", stage="execution_commit",
                                 duration_ms=commit_ms, **committed_context)
                diagnostic_event(logger, "bot_worker_evaluation_committed",
                                 persistence="committed", **committed_context)
                if not lease_lost and prepared_forward is not None:
                    forward_started = monotonic()
                    try:
                        from .services.forward_results import record_committed
                        record_committed(prepared=prepared_forward)
                    except Exception:
                        logger.exception("forward_results_write_failed; inspect local research storage")
                    finally:
                        diagnostic_event(logger, "bot_evaluation_stage_timing", stage="forward_results_write",
                                         duration_ms=round((monotonic() - forward_started) * 1000, 3),
                                         **committed_context)
            except Exception as exc:
                # The evaluator either records a terminal audit or, for an
                # explicitly classified pre-routing transient, leaves the run
                # armed in retry_wait. Preserve either durable result.
                route(ticket, "evaluation_error")
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                self._schedule_provider_retry(user_id, exc)
                raise
        if lease_lost:
            self._replace_snapshot(
                state="lease_lost",
                owns_lease=False,
                last_error_code="worker_lease_lost",
            )
            return {"evaluated": False, "provider_ok": provider_ok, "lease_lost": True}
        self._clear_provider_retry(user_id)
        return {"evaluated": True, "provider_ok": True, "lease_lost": False}

    def _check_scheduled_run(self, run_id, *, accounts=None, started=None, block=None):
        """A delayed check cannot approve or stop a replacement run."""
        with self.session_factory() as db:
            row = (db.query(BotRun, BotConfig).join(BotConfig, BotConfig.id == BotRun.bot_config_id)
                   .filter(BotRun.id == run_id, BotRun.status == "running").with_for_update().one_or_none())
            if row is None:
                return
            run, config = row
            if not (run.raw_state or {}).get("practice_schedule"):
                return
            reason = block or _run_disarm_reason(run, config)
            if not reason:
                try:
                    practice_session.verify_open(db, run, config, accounts, started)
                except ValueError:
                    reason = "practice_verification_failed"
            if reason:
                config.enabled = False
                transition_bot_run(run, "blocked", reason=reason)
            db.commit()

    def _validate_practice_resume(self, run_id, user_id, account_id, client, now):
        from .services import bot_service
        # Network I/O occurs outside row locks. Unknown/unavailable classification
        # leaves recovery pending for the normal bounded retry path.
        from .services.topbot_audit import record
        record(user_id, account_id, "resume_verification_started", run_id=run_id)
        try:
            approval = practice_accounts.probe(client, user_id, account_id)
        except ValueError as exc:
            record(user_id, account_id, "resume_blocked", run_id=run_id, reason=practice_accounts.DENIED)
            raise ValueError("practice_auto_resume_account_unverified") from exc
        except Exception as exc:
            record(user_id, account_id, "resume_verification_error", run_id=run_id, error_type=type(exc).__name__)
            raise
        with self.session_factory() as db:
            run = db.get(BotRun, run_id)
            if run is None:
                return False
            config = db.query(BotConfig).filter_by(id=run.bot_config_id).with_for_update().one()
            run = db.query(BotRun).filter_by(id=run_id).populate_existing().with_for_update().one()
            # A manual stop/config change while checking the provider always wins.
            if (not _practice_auto_resume_authorized(run, config)
                    or str(run.user_id) != user_id or int(run.account_id) != account_id):
                return False
            account = db.query(Account).filter_by(user_id=user_id, provider="projectx",
                                                 external_id=str(account_id)).with_for_update().one_or_none()
            if (account is None or account.trade_data_source != "projectx" or account.archived_at is not None
                    or account.name != approval.provider_name or not approval.current(user_id, account_id)
                    or bot_service._shared_broker_account_block(db, user_id=user_id, account_id=account_id)):
                raise ValueError("practice_auto_resume_account_unverified")
            bot_service._require_account_emergency_latch_clear(db, user_id=user_id, account_id=account_id)
            account.provider_simulated = True
            account.provider_classification_observed_at = datetime.now(timezone.utc)
            state = dict(run.raw_state)
            state.pop("practice_auto_resume_pending", None)
            state["practice_auto_resumed_at"] = now.isoformat()
            run.raw_state = state
            db.commit()
            record(user_id, account_id, "run_resumed", run_id=run_id, reason="Fresh practice classification verified after restart")
        return True

    def _refresh_account_classifications(self, user_id, provider_accounts, observed_at):
        """Use the existing periodic probe; refresh only owned, armed live accounts.

        Missing/ambiguous/unknown results invalidate prior practice evidence.
        This never creates, enables, or rearms a run, or replaces entry preflight.
        """
        if not isinstance(provider_accounts, list):
            raise ValueError("invalid_provider_account_collection")
        from .services.topbot_audit import record
        with self.session_factory() as db:
            account_ids = [str(account_id) for (account_id,) in db.query(BotRun.account_id)
                           .filter(BotRun.user_id == user_id, BotRun.status == "running",
                                   BotRun.dry_run.is_(False)).distinct().all()]
            if not account_ids:
                return
            accounts = (db.query(Account).options(load_only(
                Account.external_id, Account.provider_simulated, Account.provider_classification_observed_at))
                .filter(Account.user_id == user_id, Account.provider == "projectx",
                        Account.trade_data_source == "projectx", Account.external_id.in_(account_ids))
                .with_for_update().all())
            changes = []
            for account in accounts:
                matches = [row for row in provider_accounts if isinstance(row, dict)
                           and row.get("id") == int(account.external_id)]
                simulated = matches[0].get("simulated") if len(matches) == 1 else None
                simulated = simulated if isinstance(simulated, bool) else None
                changes.append((int(account.external_id), simulated))
                record(user_id, int(account.external_id), "account_classification_observed",
                       simulated=simulated, observed_at=observed_at,
                       reason="Periodic provider probe", cloud_transaction="pending_commit")
                account.provider_simulated = simulated
                account.provider_classification_observed_at = observed_at if simulated is not None else None
            db.commit()
            for account_id, simulated in changes:
                record(user_id, account_id, "account_classification_committed",
                       simulated=simulated, observed_at=observed_at,
                       cloud_transaction="committed", reason="Periodic provider probe")

    def _schedule_provider_retry(self, user_id: str, exc: BaseException) -> None:
        if not _is_retryable_provider_failure(exc):
            return
        failures = self._provider_retry_failures_by_user.get(user_id, 0) + 1
        self._provider_retry_failures_by_user[user_id] = failures
        self._provider_retry_not_before_by_user[user_id] = monotonic() + _retry_delay_seconds(
            exc,
            failures=failures,
            key=f"provider:{user_id}",
            maximum=self.settings.max_retry_backoff_seconds,
        )

    def _clear_provider_retry(self, user_id: str) -> None:
        self._provider_retry_failures_by_user.pop(user_id, None)
        self._provider_retry_not_before_by_user.pop(user_id, None)

    def _reconcile_unresolved_accounts(self, *, now: datetime) -> dict[str, Any]:
        with self.session_factory() as db:
            account_keys = [
                (str(user_id), int(account_id))
                for user_id, account_id in (
                    db.query(BotOrderAttempt.user_id, BotOrderAttempt.account_id)
                    .filter(BotOrderAttempt.execution_mode == "live")
                    .filter(BotOrderAttempt.status.in_(["pending", "submission_unknown"]))
                    .distinct()
                    .all()
                )
            ]

        errors = 0
        last_error_code: str | None = None
        last_exception: BaseException | None = None
        provider_status = "ok"
        blocked_accounts: set[tuple[str, int]] = set()
        for user_id, account_id in account_keys:
            blocked_accounts.add((user_id, account_id))
            try:
                client = self._client_for_user(user_id)
                with self.session_factory() as db:
                    outcome = reconcile_unresolved_order_attempts(
                        db,
                        user_id=user_id,
                        account_id=account_id,
                        client=client,
                        now=now,
                    )
                    db.commit()
                if outcome.error is not None:
                    raise outcome.error
                if outcome.unresolved_count == 0:
                    blocked_accounts.discard((user_id, account_id))
            except Exception as exc:
                errors += 1
                last_exception = exc
                last_error_code = _safe_error_code(exc)
                provider_status = "throttled" if getattr(exc, "status_code", None) == 429 else "error"
                logger.error(
                    "bot_worker_reconciliation_failed",
                    extra={
                        "account_id": account_id,
                        "error_type": type(exc).__name__,
                    },
                )

        with self.session_factory() as db:
            unresolved = _unresolved_live_submission_count(db)
        return {
            "errors": errors,
            "last_error_code": last_error_code,
            "last_exception": last_exception,
            "provider_status": provider_status,
            "blocked_accounts": blocked_accounts,
            "unresolved": unresolved,
        }

    def _unresolved_account_keys(self) -> set[tuple[str, int]]:
        with self.session_factory() as db:
            return {
                (str(user_id), int(account_id))
                for user_id, account_id in (
                    db.query(BotOrderAttempt.user_id, BotOrderAttempt.account_id)
                    .filter(BotOrderAttempt.execution_mode == "live")
                    .filter(BotOrderAttempt.status.in_(["pending", "submission_unknown"]))
                    .distinct()
                    .all()
                )
            }

    def _client_for_user(self, user_id: str) -> ProjectXClient:
        with self.session_factory() as db:
            return self.client_factory(db, user_id=user_id)

    def _sync_archive_collection(self) -> None:
        from .services.market_archive_scope import configured_scopes, delivery, heartbeat
        from .services.market_archive_collector import request_collection
        from .services.market_archive_events import resume
        from .services.market_archive import failure
        allowed = lambda: not self._shutdown_requested.is_set() and self.snapshot().owns_lease
        if not allowed():
            return
        try:
            scopes = configured_scopes()
            if monotonic() >= self._archive_scope_check_at or scopes != self._archive_scopes:
                self._archive_scope_check_at = monotonic() + 60
                valid = []
                with self.session_factory() as db:
                    for scope in scopes:
                        account = db.query(Account.id).filter(
                            Account.user_id == scope['owner'], Account.provider == 'projectx',
                            Account.external_id == str(scope['account']),
                        ).first()
                        if account is None:
                            heartbeat(scope['owner'], error='account_ownership_unverified')
                            continue
                        valid.append(scope)
                self._archive_scopes = valid
            for scope in self._archive_scopes:
                contracts, error = delivery(scope)
                heartbeat(scope['owner'], contracts=contracts, error=error)
                resume(scope['owner'])
                for contract in scope['contracts']:
                    request_collection(scope['owner'], scope['account'], 'scope:'+scope['id'], contract,
                                       lambda owner=scope['owner']: self._client_for_user(owner), allowed)
        except Exception as exc:
            for scope in self._archive_scopes:
                heartbeat(scope['owner'], error=type(exc).__name__)
                failure(scope['owner'], 'collection_scope', exc)
            self._archive_scopes = []
            logger.error('market_archive_scope_failed', extra={'error_type': type(exc).__name__})

    def _sync_account_streams(self, run_ids: list[int]) -> None:
        from .services.market_archive import enabled as archive_enabled
        from .services.market_archive_scope import delivery
        with self.session_factory() as db:
            rows = (
                db.query(BotRun, BotConfig)
                .options(*_run_status_columns())
                .join(BotConfig, BotConfig.id == BotRun.bot_config_id)
                .filter(BotRun.id.in_(run_ids) if run_ids else False)
                .all()
            )
            archive_contracts = {}
            archive_owners = set()
            if archive_enabled():
                archive_owners = {str(run.user_id) for run, _config in rows}
                for scope in self._archive_scopes:
                    contracts, _ = delivery(scope)
                    archive_contracts[(scope['owner'], scope['account'])] = set(contracts)
            desired = {
                (str(run.user_id), int(run.account_id))
                for run, config in rows
                if not bool(run.dry_run) and _run_disarm_reason(run, config) is None
            } | set(archive_contracts)

        # Slow archive disks must neither stall trading nor outlive the database
        # idle-transaction timeout. Recovery owns its own short read session.
        self._archive_recovery.request(archive_owners)
        for key in tuple(self._account_streams):
            runtime = self._account_streams[key]
            expected_contracts = tuple(sorted(archive_contracts.get(key, ())))
            if key in desired and getattr(runtime, 'archive_contracts', ()) == expected_contracts:
                continue
            if runtime.stop():
                self._account_streams.pop(key, None)
        for user_id, account_id in desired:
            key = (user_id, account_id)
            runtime = self._account_streams.get(key)
            if runtime is None:
                contracts = tuple(sorted(archive_contracts.get(key, ())))
                archive_options = {'archive_contracts': contracts} if contracts else {}
                runtime = create_streaming_runtime(
                    user_id=user_id,
                    account_id=account_id,
                    client_factory=lambda scoped_user_id=user_id: self._client_for_user(
                        scoped_user_id
                    ),
                    market_hub_url=None if contracts and account_id == min(a for u, a in archive_contracts if u == user_id) else "",
                    **archive_options,
                )
                self._account_streams[key] = runtime
            runtime.start()

    def _stop_account_streams(self) -> None:
        for key, runtime in tuple(self._account_streams.items()):
            if runtime.stop():
                self._account_streams.pop(key, None)

    def _acquire_or_renew_lease(self) -> bool:
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(seconds=self.settings.lease_ttl_seconds)
        snapshot = self.snapshot()
        details = {
            "state": snapshot.state,
            "provider_status": snapshot.provider_status,
            "active_runs": snapshot.active_runs,
            "retrying_runs": snapshot.retrying_runs,
            "unresolved_live_submissions": snapshot.unresolved_live_submissions,
            "last_error_code": snapshot.last_error_code,
            "last_provider_success_at": (
                _as_utc(snapshot.last_provider_success_at).isoformat()
                if snapshot.last_provider_success_at is not None
                else None
            ),
            "last_provider_check_at": (
                _as_utc(snapshot.last_provider_check_at).isoformat()
                if snapshot.last_provider_check_at is not None
                else None
            ),
        }
        with self.session_factory() as db:
            dialect = db.get_bind().dialect.name
            if dialect == "postgresql":
                insert = postgresql_insert(BotRuntimeLease)
            elif dialect == "sqlite":
                insert = sqlite_insert(BotRuntimeLease)
            else:
                raise RuntimeError(f"Unsupported bot worker lease dialect: {dialect}")
            statement = insert.values(
                lease_name=_LEASE_NAME,
                owner_id=self.owner_id,
                acquired_at=now,
                heartbeat_at=now,
                expires_at=expires_at,
                details=details,
            ).on_conflict_do_update(
                index_elements=[BotRuntimeLease.lease_name],
                set_={
                    "owner_id": self.owner_id,
                    "acquired_at": case(
                        (BotRuntimeLease.owner_id == self.owner_id, BotRuntimeLease.acquired_at),
                        else_=now,
                    ),
                    "heartbeat_at": now,
                    "expires_at": expires_at,
                    "details": details,
                },
                where=or_(
                    BotRuntimeLease.owner_id == self.owner_id,
                    BotRuntimeLease.expires_at <= now,
                ),
            )
            db.execute(statement)
            db.commit()
            owner = (
                db.query(BotRuntimeLease.owner_id)
                .filter(BotRuntimeLease.lease_name == _LEASE_NAME)
                .scalar()
            )
        acquired = owner == self.owner_id
        if acquired:
            self._replace_snapshot(
                owns_lease=True,
                last_heartbeat_at=now,
            )
        return acquired

    def _release_lease(self) -> None:
        try:
            with self.session_factory() as db:
                db.query(BotRuntimeLease).filter(
                    BotRuntimeLease.lease_name == _LEASE_NAME,
                    BotRuntimeLease.owner_id == self.owner_id,
                ).delete(synchronize_session=False)
                db.commit()
        except Exception as exc:
            logger.warning(
                "bot_worker_lease_release_failed",
                extra={"error_type": type(exc).__name__},
            )

    def _record_failure(self, code: str, exc: BaseException) -> None:
        logger.error(code, extra={"error_type": type(exc).__name__, "error_frames": error_frames(exc)})
        self._replace_snapshot(
            state="error",
            last_error_code=code,
            provider_status="error" if "lease" not in code else self.snapshot().provider_status,
        )

    def _replace_snapshot(self, **changes: Any) -> None:
        with self._state_lock:
            current = asdict(self._snapshot)
            current.update(changes)
            self._snapshot = BotWorkerSnapshot(**current)
        self._log_health()

    def _replace_snapshot_if_lease_owned(self, **changes: Any) -> bool:
        """Atomically avoid reviving a cycle after its heartbeat lost ownership."""

        with self._state_lock:
            if not self._snapshot.owns_lease or self._snapshot.state == "lease_lost":
                return False
            current = asdict(self._snapshot)
            current.update(changes)
            self._snapshot = BotWorkerSnapshot(**current)
        self._log_health()
        return True

    def _log_health(self) -> None:
        # Recording has its own 15-second, single-flight background check.
        self._log_recording_health()
        # Changes are immediate; a steady worker emits at most once a minute.
        # Both paths (including standby/error) retain evidence across restarts.
        with self._state_lock:
            snapshot = self._snapshot
            state = (snapshot.state, snapshot.owns_lease, snapshot.provider_status,
                     snapshot.last_error_code, snapshot.unresolved_live_submissions)
            now = monotonic()
            changed = state != self._diagnostic_state
            if not changed and now - self._diagnostic_last_at < 60:
                return
            self._diagnostic_state = state
            self._diagnostic_last_at = now
        diagnostic_event(logger, "bot_worker_state_changed" if changed else "bot_worker_heartbeat",
                         level=logging.WARNING if snapshot.last_error_code or snapshot.unresolved_live_submissions else logging.INFO,
                         worker_id=self.owner_id, **asdict(snapshot))

    def _log_recording_health(self) -> None:
        """Recording is reported apart from trading: once a minute, sooner on change.

        The report reads small status files on the recording disk, so it runs on
        its own single-flight thread and can never delay an evaluation.
        """
        try:
            from .services.market_archive import enabled as archive_enabled
            owners = sorted({str(scope['owner']) for scope in getattr(self, '_archive_scopes', ())})
            if not owners or not archive_enabled():
                return
            with self._recording_lock:
                if self._recording_busy or monotonic() - self._recording_checked_at < 15:
                    return
                self._recording_busy = True
                self._recording_checked_at = monotonic()
            try:
                Thread(target=self._report_recording_health, args=(owners,), daemon=True,
                                 name="recording-health").start()
            except Exception:
                with self._recording_lock:
                    self._recording_busy = False
                raise
        except Exception as exc:
            logger.error("recording_health_report_failed", extra={"error_type": type(exc).__name__})

    def _report_recording_health(self, owners: list[str]) -> None:
        try:
            from .services.recording_health import report
            for owner in owners:
                summary = report(owner)
                codes = tuple(sorted({problem['code'] for problem in summary['problems']}))
                now = monotonic()
                changed = self._recording_state.get(owner) != codes
                if not changed and now - self._recording_logged_at.get(owner, -60.0) < 60:
                    continue
                self._recording_state[owner] = codes
                self._recording_logged_at[owner] = now
                level = logging.WARNING if codes else logging.INFO
                decisions = summary.get('decision_archive') or {}
                recorder = summary.get('depth_recorder') or {}
                diagnostic_event(logger, "recording_health_changed" if changed else "recording_health",
                                 level=level, recording_healthy=not codes, problems=list(codes),
                                 decision_queue=decisions.get('queued'), decision_written=decisions.get('written'),
                                 decision_failed=decisions.get('failed'),
                                 decision_last_write_seconds=decisions.get('last_write_seconds'),
                                 depth_recorder_state=recorder.get('state'),
                                 depth_recorder_age_seconds=recorder.get('age_seconds'),
                                 backup_stale=(summary.get('backup') or {}).get('stale'),
                                 disk_free_bytes=(summary.get('disk') or {}).get('free_bytes'))
                evidence = summary.get('worker_evidence')
                for row in evidence if isinstance(evidence, list) else []:
                    diagnostic_event(logger, "recording_capture_health", level=level,
                                     **{key: row.get(key) for key in (
                                         'contract_id', 'state', 'queued_events', 'oldest_queued_seconds',
                                         'dropped_events', 'durable_events', 'last_durable_at', 'last_commit_seconds',
                                         'max_commit_seconds', 'error_category', 'blocked_reason')})
        except Exception as exc:
            logger.error("recording_health_report_failed", extra={"error_type": type(exc).__name__})
        finally:
            with self._recording_lock:
                self._recording_busy = False

    def _touch_runner_heartbeat(self, *, now: datetime | None = None) -> None:
        with self._state_lock:
            self._runner_heartbeat_at = _as_utc(now or datetime.now(timezone.utc))

    def _runner_heartbeat(self) -> datetime | None:
        with self._state_lock:
            return self._runner_heartbeat_at


def latest_closed_candle_boundary(
    *,
    unit: str,
    unit_number: int,
    symbol: str | None = None,
    now: datetime | None = None,
    grace_seconds: float = 0.0,
) -> datetime:
    observed_at = _as_utc(now or datetime.now(timezone.utc)) - timedelta(
        seconds=max(float(grace_seconds), 0.0)
    )
    normalized_unit = str(unit).strip().lower()
    size = max(int(unit_number), 1)
    if normalized_unit == "month":
        month_index = observed_at.year * 12 + (observed_at.month - 1)
        group_index = (month_index // size) * size
        year, month_zero = divmod(group_index, 12)
        return _first_open_session_boundary(
            datetime(year, month_zero + 1, 1, tzinfo=timezone.utc).date(),
            symbol=symbol,
        )
    if normalized_unit == "week":
        trading_date = trading_day_date(observed_at)
        monday = trading_date - timedelta(days=trading_date.weekday())
        anchor = datetime(1970, 1, 5, tzinfo=timezone.utc).date()
        week_number = (monday - anchor).days // 7
        group_monday = anchor + timedelta(weeks=(week_number // size) * size)
        return _first_open_session_boundary(group_monday, symbol=symbol)
    if normalized_unit == "day":
        if size != 1:
            raise ValueError("Multi-day bot worker scheduling is not supported safely.")
        trading_date = trading_day_date(observed_at)
        return _most_recent_open_session_boundary(trading_date, symbol=symbol)
    seconds = _INTRADAY_TIMEFRAME_SECONDS.get(normalized_unit)
    if seconds is None:
        raise ValueError(f"Unsupported bot timeframe unit: {unit}")
    interval = seconds * size
    epoch_seconds = int(observed_at.timestamp())
    return datetime.fromtimestamp((epoch_seconds // interval) * interval, tz=timezone.utc)


def _local_worker_task_is_healthy(
    runtime: BotWorkerRuntime,
    *,
    snapshot: BotWorkerSnapshot,
    now: datetime,
) -> bool:
    if not runtime.settings.enabled:
        return False
    task = runtime._runner_task
    if task is None or task.done():
        return False
    if snapshot.state in {"crashed", "error", "lease_lost", "stopped", "disabled"}:
        return False
    runner_heartbeat_at = runtime._runner_heartbeat()
    if runner_heartbeat_at is None:
        return False
    age = _as_utc(now) - _as_utc(runner_heartbeat_at)
    return timedelta(seconds=-30) <= age <= timedelta(
        seconds=runtime.settings.lease_ttl_seconds
    )


def inspect_bot_runtime(
    db: Session,
    *,
    runtime: BotWorkerRuntime,
    user_id: str | None = None,
    now: datetime | None = None,
) -> BotRuntimeReadiness:
    observed_at = _as_utc(now or datetime.now(timezone.utc))
    snapshot = runtime.snapshot()
    worker_task_healthy = _local_worker_task_is_healthy(
        runtime,
        snapshot=snapshot,
        now=observed_at,
    )
    config_query = db.query(BotConfig.id).filter(BotConfig.enabled.is_(True))
    run_query = db.query(BotRun, BotConfig).options(*_run_status_columns()).join(BotConfig, BotConfig.id == BotRun.bot_config_id).filter(
        BotRun.status == "running"
    )
    unresolved_query = db.query(func.count(BotOrderAttempt.id)).filter(
        BotOrderAttempt.execution_mode == "live",
        BotOrderAttempt.status.in_(["pending", "submission_unknown"]),
    )
    if user_id is not None:
        config_query = config_query.filter(BotConfig.user_id == user_id)
        run_query = run_query.filter(BotRun.user_id == user_id)
        unresolved_query = unresolved_query.filter(BotOrderAttempt.user_id == user_id)

    enabled_configs = config_query.all()
    running_rows = run_query.all()
    unresolved = int(unresolved_query.scalar() or 0)
    latest_emergency_ids = db.query(
        func.max(AccountEmergencyAction.id).label("action_id")
    )
    if user_id is not None:
        latest_emergency_ids = latest_emergency_ids.filter(
            AccountEmergencyAction.user_id == user_id
        )
    latest_emergency_ids = latest_emergency_ids.group_by(
        AccountEmergencyAction.user_id,
        AccountEmergencyAction.account_id,
    ).subquery()
    unresolved_emergency_latches = int(
        db.query(func.count(AccountEmergencyAction.id))
        .join(
            latest_emergency_ids,
            AccountEmergencyAction.id == latest_emergency_ids.c.action_id,
        )
        .filter(AccountEmergencyAction.status.in_(["pending", "unconfirmed"]))
        .scalar()
        or 0
    )
    armed_config_ids = {
        int(config.id)
        for run, config in running_rows
        if _run_disarm_reason(run, config) is None
    }
    unarmed_enabled = sum(int(config.id) not in armed_config_ids for config in enabled_configs)
    invalid_running = sum(_run_disarm_reason(run, config) is not None for run, config in running_rows)
    live_runs = sum(not bool(run.dry_run) for run, _config in running_rows)
    awaiting_classification = 0
    ineligible_live_accounts = 0
    for run, _config in running_rows:
        if bool(run.dry_run):
            continue
        account = (
            db.query(Account)
            .options(load_only(Account.provider_simulated, Account.provider_classification_observed_at))
            .filter(
                Account.user_id == str(run.user_id),
                Account.provider == "projectx",
                Account.external_id == str(int(run.account_id)),
            )
            .one_or_none()
        )
        classification = _fresh_account_classification(account, now=observed_at)
        if classification is None:
            awaiting_classification += 1
        elif classification is False:
            ineligible_live_accounts += 1

    lease = db.query(BotRuntimeLease).filter(BotRuntimeLease.lease_name == _LEASE_NAME).populate_existing().one_or_none()
    lease_healthy = bool(
        lease is not None and _as_utc(lease.expires_at) > observed_at
    )
    lease_details = lease.details if lease is not None and isinstance(lease.details, dict) else {}
    local_owner = bool(lease is not None and str(lease.owner_id) == runtime.owner_id)
    if local_owner:
        provider_status = _fresh_provider_status(
            snapshot,
            now=observed_at,
            max_age_seconds=runtime.settings.provider_probe_seconds * 2,
        )
    else:
        provider_status = _fresh_lease_provider_status(
            lease_details,
            now=observed_at,
            max_age_seconds=runtime.settings.provider_probe_seconds * 2,
        )
    active_work = bool(running_rows or unresolved)
    provider_health = runtime.provider_health.inspect(user_id) if user_id is not None else None
    if provider_health is not None:
        provider_status = provider_health["status"]
    # These public checks describe the actual runtime capability, even before a
    # run is armed.  Readiness below decides which checks are required for an
    # idle API-only deployment; callers must not mistake an implication such as
    # "no current work needs a lease" for proof that a lease is available.
    checks = {
        "worker_enabled": bool(runtime.settings.enabled),
        "worker_task_healthy": worker_task_healthy,
        "lease_healthy": bool(lease_healthy),
        "runs_armed": unarmed_enabled == 0 and invalid_running == 0,
        "live_gate": _background_live_execution_enabled(),
        "account_classification_fresh": awaiting_classification == 0,
        "accounts_simulated": ineligible_live_accounts == 0,
        "provider_healthy": provider_status == "ok" if active_work or user_id is not None else provider_status not in {"error", "throttled"},
        "submissions_reconciled": unresolved == 0,
        "deployment_submissions_reconciled": (unresolved if user_id is None else _unresolved_live_submission_count(db)) == 0,
        # This is an account admission latch, not worker-process health.  The
        # UI must not arm while false, but /ready should remain healthy so an
        # operator can retry the emergency flatten that clears it.
        "account_emergency_clear": unresolved_emergency_latches == 0,
    }
    required_checks = {
        "runs_armed": checks["runs_armed"],
        "account_classification_fresh": checks["account_classification_fresh"],
        "accounts_simulated": checks["accounts_simulated"],
        "submissions_reconciled": checks["submissions_reconciled"],
    }
    if live_runs:
        required_checks["live_gate"] = checks["live_gate"]
    # Enabling the worker is an operational promise: it must own (or observe)
    # a healthy deployment lease even before the first continuous run is
    # armed.  A deliberately API-only deployment may remain ready while the
    # worker is disabled, provided it has no armed work to service.
    if runtime.settings.enabled or active_work:
        required_checks.update(
            {
                "worker_enabled": checks["worker_enabled"],
                "worker_task_healthy": checks["worker_task_healthy"],
                "lease_healthy": checks["lease_healthy"],
            }
        )
    if active_work:
        required_checks["provider_healthy"] = provider_status == "ok"
    return BotRuntimeReadiness(
        ready=all(required_checks.values()),
        failed_checks=tuple(sorted(key for key, passed in required_checks.items() if not passed)),
        checks=checks,
        counts={
            "enabled_configs": len(enabled_configs),
            "running_runs": len(running_rows),
            "unarmed_enabled_configs": unarmed_enabled,
            "invalid_running_runs": invalid_running,
            "live_runs_awaiting_account_classification": awaiting_classification,
            "ineligible_live_accounts": ineligible_live_accounts,
            "unresolved_live_submissions": unresolved,
            "unresolved_account_emergency_actions": unresolved_emergency_latches,
            "retrying_runs": (
                snapshot.retrying_runs
                if local_owner
                else int(lease_details.get("retrying_runs") or 0)
            ),
        },
        state=(
            snapshot.state
            if local_owner
            else str(lease_details.get("state") or ("standby" if lease_healthy else snapshot.state))
        ),
        provider_status=provider_status,
        provider_health=provider_health,
    )


def _start_admission(status: BotRuntimeReadiness, *, requested_live: bool) -> dict[str, Any]:
    checks = status.checks
    requirements = [
        ("worker_enabled", "bot_worker_disabled", "The continuous worker is disabled on the server."),
        ("worker_task_healthy", "bot_worker_unhealthy", f"The continuous worker task is unhealthy (state: {status.state})."),
        ("lease_healthy", "bot_worker_lease_unavailable", "No healthy worker lease is currently confirmed."),
        ("account_emergency_clear", "bot_account_emergency_unresolved", "An account emergency-flatten outcome remains unresolved. Confirm the affected account is flat before arming automation."),
        ("submissions_reconciled", "bot_submissions_unresolved", f"{status.counts.get('unresolved_live_submissions', 0)} live submission(s) still require reconciliation."),
        ("deployment_submissions_reconciled", "bot_submissions_unresolved", "Live-submission reconciliation is not confirmed for the worker."),
    ]
    if requested_live:
        requirements.insert(1, ("live_gate", "bot_worker_live_execution_disabled", "Both server-side live-routing gates must be enabled."))
        requirements.extend([
            ("account_classification_fresh", "bot_account_classification_stale", "A fresh simulated-account classification is not confirmed for every armed live account."),
            ("accounts_simulated", "bot_account_ineligible", "At least one armed account is not eligible for automated ProjectX routing."),
        ])
    for key, reason, message in requirements:
        if checks.get(key) is not True:
            return {"allowed": False, "reason": reason, "message": message}
    if status.state in {"crashed", "error", "lease_lost", "stopped", "disabled"}:
        return {"allowed": False, "reason": "bot_worker_unhealthy", "message": f"The continuous worker state is {status.state}."}
    if status.provider_status != "ok":
        health = status.provider_health or {"status": status.provider_status}
        return {"allowed": False, "reason": "projectx_provider_unverified", "message": provider_health_message(health)}
    return {"allowed": True, "reason": None, "message": None}


def continuous_start_availability(
    db: Session,
    *,
    runtime: BotWorkerRuntime,
    requested_live: bool = False,
    user_id: str | None = None,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    """Fail-closed admission check performed before a continuous run is armed."""

    # These configuration failures need no database or provider access.
    if not runtime.settings.enabled:
        return False, "bot_worker_disabled"
    if requested_live and not _background_live_execution_enabled():
        return False, "bot_worker_live_execution_disabled"
    status = inspect_bot_runtime(db, runtime=runtime, user_id=user_id, now=now)
    admission = _start_admission(status, requested_live=requested_live)
    return admission["allowed"], admission["reason"]


def _run_disarm_reason(run: BotRun, config: BotConfig) -> str | None:
    if str(run.status) != "running":
        return "run_not_running"
    if not bool(config.enabled):
        return "config_disabled"
    state = run.raw_state if isinstance(run.raw_state, dict) else {}
    if state.get("source") != "manual_start":
        return "run_not_created_by_explicit_start"
    if state.get("continuous") is not True:
        return "run_not_armed_for_continuous_execution"
    expected_mode = "dry_run" if bool(run.dry_run) else "live"
    if str(config.execution_mode) != expected_mode:
        return "run_execution_mode_changed"
    if str(state.get("execution_mode")) != expected_mode:
        return "run_authorization_mode_mismatch"
    if not bool(run.dry_run) and state.get("live_routing_confirmed") is not True:
        return "live_run_missing_durable_confirmation"
    if str(config.timeframe_unit) == "day" and int(config.timeframe_unit_number) != 1:
        return "unsupported_multi_day_worker_schedule"
    return None


def _evaluation_is_due(
    run: BotRun,
    *,
    scheduled_close: datetime,
    grace_seconds: float,
) -> bool:
    state = run.raw_state if isinstance(run.raw_state, dict) else {}
    raw_scheduled = state.get("worker_last_scheduled_close_at")
    if isinstance(raw_scheduled, str):
        try:
            if _as_utc(datetime.fromisoformat(raw_scheduled)) >= scheduled_close:
                return False
        except ValueError:
            pass
    if run.last_evaluated_at is not None:
        evaluated_at = _as_utc(run.last_evaluated_at) - timedelta(
            seconds=max(float(grace_seconds), 0.0)
        )
        if evaluated_at >= scheduled_close:
            return False
    return True


def _heartbeat_is_stale(
    value: datetime | None,
    *,
    now: datetime,
    stale_after_seconds: float,
) -> bool:
    if value is None:
        return True
    return _as_utc(value) < _as_utc(now) - timedelta(seconds=stale_after_seconds)


def _run_status_columns():
    """Fresh authorization fields without unrelated strategy/risk configuration."""
    return (
        load_only(BotRun.id, BotRun.user_id, BotRun.account_id, BotRun.bot_config_id,
                  BotRun.status, BotRun.dry_run, BotRun.raw_state),
        load_only(BotConfig.id, BotConfig.enabled, BotConfig.execution_mode,
                  BotConfig.timeframe_unit, BotConfig.timeframe_unit_number),
    )


def _active_armed_run_count(db: Session) -> int:
    rows = (
        db.query(BotRun, BotConfig)
        .options(*_run_status_columns())
        .join(BotConfig, BotConfig.id == BotRun.bot_config_id)
        .filter(BotRun.status == "running", BotConfig.enabled.is_(True))
        .all()
    )
    return sum(_run_disarm_reason(run, config) is None for run, config in rows)


def _practice_auto_resume_authorized(run: BotRun, config: BotConfig) -> bool:
    from .services.topbot_strategy import selected
    return (not bool(run.dry_run) and _run_disarm_reason(run, config) is None
            and not (run.raw_state or {}).get("practice_schedule")
            and str(run.user_id) == str(config.user_id) and run.account_id == config.account_id
            and config.strategy_type == "topbot_adaptive" and selected(config.strategy_params)
            and config.strategy_params.get("practice_auto_resume") is True
            and practice_accounts.reviewed_name(run.user_id, run.account_id) is not None)


def _disarm_recovered_live_runs(db: Session, *, now: datetime) -> tuple | None:
    """Keep opted-in TopBot runs pending fresh practice verification; disarm others.

    Ordinary live confirmation alone never grants restart authorization.
    Lock configs before runs, matching start/stop,
    so clearing the enabled flag cannot race a newer run. Include prior recovery
    stops to repair the enabled flag left behind by earlier worker versions.
    """

    recovery_reason = "worker_restart_requires_rearm"
    stopped = None
    # Only the live authorizations observed on entry belong to this recovery.
    # A new explicit start may finish while we wait for a config lock below.
    running_live_ids = [
        int(run_id) for (run_id,) in db.query(BotRun.id).filter(
            BotRun.status == "running", BotRun.dry_run.is_(False)
        ).all()
    ]
    has_recovered_live_run = (
        db.query(BotRun.id)
        .filter(
            BotRun.user_id == BotConfig.user_id,
            BotRun.bot_config_id == BotConfig.id,
            BotRun.dry_run.is_(False),
            or_(
                BotRun.id.in_(running_live_ids),
                (BotRun.status == "stopped") & (BotRun.stop_reason == recovery_reason),
            ),
        )
        .exists()
    )
    configs = (
        db.query(BotConfig)
        .filter(has_recovered_live_run)
        .order_by(BotConfig.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    for config in configs:
        runs = db.query(BotRun).filter(
            BotRun.user_id == config.user_id,
            BotRun.bot_config_id == config.id,
        )
        latest_run = (
            runs.order_by(BotRun.started_at.desc(), BotRun.id.desc())
            .populate_existing()
            .with_for_update()
            .first()
        )
        for run in runs.filter(
            BotRun.id.in_(running_live_ids),
            BotRun.status == "running", BotRun.dry_run.is_(False),
        ).with_for_update().all():
            if latest_run.id == run.id and _practice_auto_resume_authorized(run, config):
                from .services.topbot_audit import record
                record(str(run.user_id), run.account_id, "recovery_requested", run_id=run.id,
                       config_id=config.id, reason="Worker restart or lease takeover; practice verification pending")
                state = dict(run.raw_state)
                state["practice_auto_resume_pending"] = True
                state["phase"] = "resume_validation"
                run.raw_state = state
                continue
            if (len(running_live_ids) == 1 and latest_run.id == run.id
                    and practice_accounts.review_config(config)
                    and config.strategy_params.get("practice_auto_resume") is True
                    and _run_disarm_reason(run, config) is None and not run.last_error
                    and not run.raw_state.get("instrument_pause") and not run.raw_state.get("practice_auto_resume_pending")):
                stopped = (run.id, config.id, now, practice_session._version)
            transition_bot_run(run, "stopped", reason=recovery_reason, now=now)
            state = dict(run.raw_state) if isinstance(run.raw_state, dict) else {}
            state["live_routing_confirmed"] = False
            run.raw_state = state
        if (
            bool(config.enabled)
            and latest_run is not None
            and not bool(latest_run.dry_run)
            and latest_run.status == "stopped"
            and latest_run.stop_reason == recovery_reason
        ):
            # A deliberate recovery stop is not an unarmed enabled config.
            # Keep its reason on the run, without failing process readiness or
            # requiring a redundant Stop before the operator can rearm it.
            config.enabled = False
            config.updated_at = now
    db.flush()
    return stopped


def _select_latest_running_run_ids(db: Session, *, now: datetime) -> list[int]:
    """Return one newest run per config and close corrupt legacy duplicates."""

    rows = (
        db.query(BotRun, BotConfig)
        .options(*_run_status_columns())
        .join(BotConfig, BotConfig.id == BotRun.bot_config_id)
        .filter(BotRun.status == "running")
        .order_by(
            BotRun.started_at.desc(),
            BotRun.id.desc(),
        )
        .with_for_update()
        .all()
    )
    seen: set[tuple[str, int]] = set()
    seen_live_accounts: set[tuple[str, int]] = set()
    selected: list[int] = []
    for run, config in rows:
        key = (str(run.user_id), int(run.bot_config_id))
        live_account_key = (str(run.user_id), int(run.account_id))
        duplicate_live_account = not bool(run.dry_run) and live_account_key in seen_live_accounts
        if key in seen or duplicate_live_account:
            transition_bot_run(
                run,
                "stopped",
                reason=(
                    "duplicate_live_account_run_recovered"
                    if duplicate_live_account
                    else "duplicate_running_run_recovered"
                ),
                now=now,
            )
            continue
        seen.add(key)
        if not bool(run.dry_run):
            seen_live_accounts.add(live_account_key)
        if not bool(config.enabled):
            # A config can be disabled by an edit or administrative action that
            # does not pass through the explicit Stop endpoint.  Close its
            # durable authorization here instead of leaving an unadopted
            # `running` row that keeps readiness degraded indefinitely.
            transition_bot_run(run, "stopped", reason="config_disabled", now=now)
            continue
        selected.append(int(run.id))
    return selected


def _unresolved_live_submission_count(db: Session) -> int:
    return int(
        db.query(func.count(BotOrderAttempt.id))
        .filter(
            BotOrderAttempt.execution_mode == "live",
            BotOrderAttempt.status.in_(["pending", "submission_unknown"]),
        )
        .scalar()
        or 0
    )


def _background_live_execution_enabled() -> bool:
    return live_execution_environment_enabled() and worker_bool_env(
        "TOPSIGNAL_BOT_WORKER_ALLOW_LIVE_EXECUTION", False
    )


def _fresh_provider_status(
    snapshot: BotWorkerSnapshot,
    *,
    now: datetime,
    max_age_seconds: float,
) -> str:
    checked_at = snapshot.last_provider_check_at
    if checked_at is None:
        return snapshot.provider_status if snapshot.provider_status == "idle" else "unknown"
    if _as_utc(checked_at) < _as_utc(now) - timedelta(seconds=max_age_seconds):
        return "unknown"
    return snapshot.provider_status


def _fresh_account_classification(
    account: Account | None,
    *,
    now: datetime,
) -> bool | None:
    if account is None or not isinstance(account.provider_simulated, bool):
        return None
    observed_at = account.provider_classification_observed_at
    if observed_at is None:
        return None
    age = _as_utc(now) - _as_utc(observed_at)
    if age < timedelta(seconds=-30) or age > timedelta(minutes=5):
        return None
    return account.provider_simulated


def _fresh_lease_provider_status(
    details: dict[str, Any],
    *,
    now: datetime,
    max_age_seconds: float,
) -> str:
    raw_checked_at = details.get("last_provider_check_at")
    if not isinstance(raw_checked_at, str):
        return "unknown"
    try:
        checked_at = _as_utc(datetime.fromisoformat(raw_checked_at))
    except ValueError:
        return "unknown"
    if checked_at < _as_utc(now) - timedelta(seconds=max_age_seconds):
        return "unknown"
    return str(details.get("provider_status") or "unknown")


def _retry_delay_seconds(
    exc: BaseException | None,
    *,
    failures: int,
    key: str,
    maximum: float,
) -> float:
    status_code = getattr(exc, "status_code", None)
    base = 30.0 if status_code == 429 else 5.0
    # Bound the exponent before computing it: days of outages otherwise grow
    # a giant integer and eventually overflow conversion to float.
    exponent = min(max(failures - 1, 0), 32)
    exponential = min(base * (2 ** exponent), maximum)
    delay = min(exponential + _deterministic_jitter_seconds(key, min(base, 10.0)), maximum)
    retry_after = getattr(exc, "retry_after_seconds", None)
    if isinstance(retry_after, (int, float)) and math.isfinite(retry_after):
        delay = max(delay, float(retry_after))
    return delay


def _is_retryable_provider_failure(exc: BaseException) -> bool:
    status_code = getattr(exc, "status_code", None)
    try:
        normalized_status = int(status_code) if status_code is not None else None
    except (TypeError, ValueError, OverflowError):
        normalized_status = None
    return bool(
        getattr(exc, "reason_code", None) == PROJECTX_ERROR_NETWORK
        or normalized_status in {408, 429}
        or (normalized_status is not None and normalized_status >= 500)
    )


def _deterministic_jitter_seconds(key: str, maximum: float) -> float:
    if maximum <= 0:
        return 0.0
    digest = hashlib.sha256(str(key).encode("utf-8")).digest()
    fraction = int.from_bytes(digest[:8], "big") / float((1 << 64) - 1)
    return fraction * maximum


def _first_open_session_boundary(first_trading_date, *, symbol: str | None = None) -> datetime:
    candidate = first_trading_date
    for _ in range(10):
        boundary, _ = trading_day_bounds_utc(candidate)
        if futures_session_is_open(boundary + timedelta(minutes=1), symbol=symbol):
            return boundary
        candidate += timedelta(days=1)
    raise ValueError("No open futures session found for calendar boundary.")


def _most_recent_open_session_boundary(trading_date, *, symbol: str | None = None) -> datetime:
    candidate = trading_date
    for _ in range(10):
        boundary, _ = trading_day_bounds_utc(candidate)
        if futures_session_is_open(boundary + timedelta(minutes=1), symbol=symbol):
            return boundary
        candidate -= timedelta(days=1)
    raise ValueError("No recent open futures session found for trading day.")


def _safe_error_code(exc: BaseException) -> str:
    reason_code = getattr(exc, "reason_code", None)
    if isinstance(reason_code, str) and reason_code:
        return reason_code
    return f"{type(exc).__name__.lower()}"


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


__all__ = [
    "BotRuntimeReadiness",
    "BotWorkerRuntime",
    "BotWorkerSettings",
    "BotWorkerSnapshot",
    "continuous_start_availability",
    "inspect_bot_runtime",
    "latest_closed_candle_boundary",
]
