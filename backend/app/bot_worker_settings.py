"""Strict worker configuration shared by the supervisor, broker gate and worker."""
from __future__ import annotations

from dataclasses import dataclass
import math
import os

_TRUE_VALUES = frozenset({"1", "true", "yes", "y", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "n", "off"})


@dataclass(frozen=True)
class BotWorkerSettings:
    enabled: bool = False
    poll_seconds: float = 5.0
    candle_close_grace_seconds: float = 2.0
    lease_ttl_seconds: float = 45.0
    lease_heartbeat_seconds: float = 10.0
    provider_probe_seconds: float = 60.0
    max_schedule_jitter_seconds: float = 3.0
    max_retry_backoff_seconds: float = 300.0
    shutdown_timeout_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> "BotWorkerSettings":
        settings = cls(
            enabled=worker_bool_env("TOPSIGNAL_BOT_WORKER_ENABLED", False),
            poll_seconds=_float_env("TOPSIGNAL_BOT_WORKER_POLL_SECONDS", 5.0, minimum=1.0),
            candle_close_grace_seconds=_float_env(
                "TOPSIGNAL_BOT_CANDLE_CLOSE_GRACE_SECONDS", 2.0, minimum=0.0
            ),
            lease_ttl_seconds=_float_env(
                "TOPSIGNAL_BOT_WORKER_LEASE_TTL_SECONDS", 45.0, minimum=15.0
            ),
            lease_heartbeat_seconds=_float_env(
                "TOPSIGNAL_BOT_WORKER_HEARTBEAT_SECONDS", 10.0, minimum=2.0
            ),
            provider_probe_seconds=_float_env(
                "TOPSIGNAL_BOT_PROVIDER_PROBE_SECONDS", 60.0, minimum=15.0
            ),
            max_schedule_jitter_seconds=_float_env(
                "TOPSIGNAL_BOT_MAX_SCHEDULE_JITTER_SECONDS", 3.0, minimum=0.0
            ),
            max_retry_backoff_seconds=_float_env(
                "TOPSIGNAL_BOT_MAX_RETRY_BACKOFF_SECONDS", 300.0, minimum=30.0
            ),
            shutdown_timeout_seconds=_float_env(
                "TOPSIGNAL_BOT_WORKER_SHUTDOWN_TIMEOUT_SECONDS", 30.0, minimum=1.0
            ),
        )
        if settings.lease_ttl_seconds <= settings.lease_heartbeat_seconds * 2:
            raise RuntimeError(
                "TOPSIGNAL_BOT_WORKER_LEASE_TTL_SECONDS must be more than twice "
                "TOPSIGNAL_BOT_WORKER_HEARTBEAT_SECONDS"
            )
        return settings


def worker_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise RuntimeError(f"{name} must be a boolean value")


def _float_env(name: str, default: float, *, minimum: float) -> float:
    raw = os.getenv(name)
    try:
        value = default if raw is None else float(raw.strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value < minimum:
        raise RuntimeError(f"{name} must be at least {minimum:g}")
    return value
