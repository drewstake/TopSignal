from __future__ import annotations

import logging
import hashlib
import math
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from numbers import Number
from threading import Event, Lock
from time import monotonic, perf_counter
from typing import Any, Callable, Iterable, Sequence

import numpy as np

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from ..bot_diagnostics import error_frames, event as diagnostic_event
from .. import evaluation_timing
from ..evaluation_timing import stage, timed_stage

from ..models import (
    Account,
    AccountEmergencyAction,
    BotConfig,
    BotDecision,
    BotOrderAttempt,
    BotRiskEvent,
    BotRun,
    BotRuntimeLease,
    InstrumentMetadata,
    PositionLifecycle,
    ProjectXMarketCandle,
    ProjectXTradeEvent,
)
from .instruments import InstrumentSpec, load_instrument_specs, normalize_symbol_key
from .bot_market_analysis import build_market_analysis as build_canonical_market_analysis
from . import bot_exposure, practice_accounts
from .bot_execution_safety import (
    EvaluationStatus,
    build_action_idempotency_key,
    effective_dry_run,
    live_execution_environment_enabled,
    log_bot_event,
    new_correlation_id,
    provider_custom_tag,
    running_under_tests,
    sanitize_error,
    touch_bot_run,
    transition_bot_run,
)
from .projectx_accounts import (
    TRADE_DATA_SOURCE_PROJECTX,
    get_projectx_account_row,
)
from .projectx_client import PROJECTX_ERROR_NETWORK, ProjectXClient, ProjectXClientError
from .projectx_trades import fetch_trade_history_all_pages
from .bot_strategy_registry import (
    SUPPORTED_STRATEGY_IDENTIFIERS,
    dispatch_strategy_evaluator,
    get_strategy_definition,
)
from .bot_risk import RiskBlock, RiskEvaluationContext, evaluate_risk
from . import bot_serialization as _bot_serialization
from .trade_plan_evaluator import TradePlan, TradePlanEvaluator, build_market_context_from_ohlcv
from .topstep_fees import effective_topstep_trade_fee
from .trading_day import (
    TRADING_TZ,
    futures_session_is_open,
    trading_day_bounds_utc,
    trading_day_date,
)


logger = logging.getLogger(__name__)
_LIVE_SUBMISSION_SETTLEMENT_WINDOW = timedelta(seconds=60)
_LIVE_PREFLIGHT_TRADE_PAGE_SIZE = 1_000
_LIVE_PREFLIGHT_TRADE_MAX_PAGES = 200
_LIVE_PREFLIGHT_MAX_DURATION_SECONDS = 15.0
_ACCOUNT_AUTOMATION_CLASSIFICATION_MAX_AGE = timedelta(minutes=5)
# ProjectX REST calls are bounded to 20 seconds by default.  Five minutes is
# deliberately much longer than a single call, while progress renewals between
# every read/mutation make a genuinely active account flatten non-reclaimable.
_ACCOUNT_EMERGENCY_ACTION_LEASE_DURATION = timedelta(minutes=5)
_TRANSIENT_LIVE_RISK_CODES = {
    "daily_profit_target_reached",
    "daily_loss_limit_reached",
    "daily_profit_breakeven_stop",
    "daily_profit_guard_unavailable",
    "dom_signal_expired",
    "dom_entry_requires_flat",
    "mathematical_exit_pending",
    "entry_too_close_to_session_close",
    "outside_research_session",
    "cooldown_after_entry",
    "account_emergency_flatten_unresolved",
    "account_automation_classification_unknown",
    "account_unrealized_pnl_unavailable",
    "authoritative_target_already_reached",
    "cooldown_after_loss",
    "cooldown_after_rejection",
    "exchange_session_closed",
    "live_preflight_unavailable",
    "max_account_gross_position",
    "max_contracts",
    "max_open_position",
    "max_trades_per_day",
    "missing_market_data",
    "order_reconciliation_settling",
    "proposed_stop_risk_exceeds_daily_loss_budget",
    "recent_live_submission_settling",
    "session_loss_limit_reached",
    "stale_market_data",
    "outside_session",
    "verified_flatten_required",
    "working_orders_require_cancel_for_exit",
    "working_order_direction_conflict",
    "working_order_exposure",
    "working_order_reconciliation_unavailable",
    "worker_lease_lost",
}

_PROJECTX_UNIT_BY_NAME = {
    "second": 1,
    "minute": 2,
    "hour": 3,
    "day": 4,
    "week": 5,
    "month": 6,
}
_UNIT_SECONDS_BY_NAME = {
    "second": 1,
    "minute": 60,
    "hour": 60 * 60,
    "day": 24 * 60 * 60,
    "week": 7 * 24 * 60 * 60,
    "month": 31 * 24 * 60 * 60,
}
_MARKET_CANDLE_TAIL_REVALIDATION_BARS = 3
_MARKET_CANDLE_TAIL_REVALIDATION_TTL = timedelta(seconds=15)
_MARKET_CANDLE_UPSERT_BATCH_SIZE = 1_000
_MARKET_CANDLE_SINGLEFLIGHT_WAIT_SECONDS = 75
_EVALUATION_INTRADAY_LOOKBACK_FLOOR = timedelta(days=7)
_ORDER_TYPE_MARKET = 2
_SIDE_BY_ACTION = {"BUY": 0, "SELL": 1}
_LIVE_ACCOUNT_PATTERN = re.compile(r"\b(LIVE|LFA|BROKERAGE|FUNDED\s+LIVE)\b", re.IGNORECASE)
_STRATEGY_SMA_CROSS = "sma_cross"
_SMA_CROSS_DEFAULTS = {
    # Direct tick distances let the execution layer construct an atomic broker
    # bracket without guessing instrument-specific price percentages.
    "protective_stop_ticks": 8,
    "take_profit_ticks": 16,
}
_STRATEGY_SUPPORT_RESISTANCE = "support_resistance"
_STRATEGY_LIQUIDITY_SWEEP_RETEST = "liquidity_sweep_retest"
_STRATEGY_DONCHIAN_BREAKOUT = "donchian_breakout"
_STRATEGY_OPENING_RVOL_BREAKOUT = "opening_rvol_breakout"
_STRATEGY_BOLLINGER_RSI_REVERSAL = "bollinger_rsi_reversal"
_STRATEGY_BOLLINGER_MEAN_REVERSION = "bollinger_mean_reversion"
_STRATEGY_MACD_SUPPORT_RESISTANCE = "macd_support_resistance"
_STRATEGY_DELAYED_ORB_CONFIRMATION = "delayed_orb_confirmation"
_STRATEGY_ORB_FIBONACCI_PULLBACK = "orb_fibonacci_pullback"
_STRATEGY_SUPERTREND_PIVOT = "supertrend_pivot"
_STRATEGY_EMA_TREND_PULLBACK = "ema_trend_pullback"
_STRATEGY_EMA_SCALPING = "ema_scalping"


class _IndicatorValues(list[float]):
    """Numeric candle values that can carry a short-lived replay cache."""


_INDICATOR_CACHE_MISS = object()
_STRATEGY_VWAP_ATR_MEAN_REVERSION = "vwap_atr_mean_reversion"
_STRATEGY_VWAP_GAP_RETRACE = "vwap_gap_retrace"
_STRATEGY_FISHER_MEAN_REVERSION = "fisher_transform_mean_reversion"
_STRATEGY_ATR_ADJUSTED_RELATIVE_STRENGTH = "atr_adjusted_relative_strength"
_STRATEGY_RELATIVE_STRENGTH_SPY = "relative_strength_spy"
_STRATEGY_PULLBACK_TRAP_REVERSAL = "pullback_trap_reversal"
_STRATEGY_FVG_SWEEP_MSS = "fvg_sweep_mss"
_STRATEGY_TOPBOT_ADAPTIVE = "topbot_adaptive"
_SUPPORTED_STRATEGY_TYPES = set(SUPPORTED_STRATEGY_IDENTIFIERS)
_LEVEL_STRATEGY_TYPES = {
    _STRATEGY_SUPPORT_RESISTANCE,
    _STRATEGY_LIQUIDITY_SWEEP_RETEST,
    _STRATEGY_MACD_SUPPORT_RESISTANCE,
}
_SUPPORT_RESISTANCE_DEFAULTS = {
    "bars_per_timeframe": 100,
    "swing_window": 5,
    "level_tolerance_percent": 0.25,
    "stop_beyond_level_percent": 1.0,
    "take_profit_r_multiple": 2.0,
}
_LIQUIDITY_SWEEP_TARGET_MODE_2R = "2r"
_LIQUIDITY_SWEEP_TARGET_MODE_3R = "3r"
_LIQUIDITY_SWEEP_TARGET_MODE_NEXT_POOL = "next_liquidity"
_LIQUIDITY_SWEEP_TARGET_MODES = {
    _LIQUIDITY_SWEEP_TARGET_MODE_2R,
    _LIQUIDITY_SWEEP_TARGET_MODE_3R,
    _LIQUIDITY_SWEEP_TARGET_MODE_NEXT_POOL,
}
_LIQUIDITY_SWEEP_RETEST_DEFAULTS = {
    "bars_per_timeframe": 100,
    "swing_window": 5,
    "level_tolerance_percent": 0.25,
    "reclaim_within_bars": 2,
    "retest_within_bars": 3,
    "stop_beyond_sweep_percent": 0.05,
    "take_profit_mode": _LIQUIDITY_SWEEP_TARGET_MODE_2R,
}
_DONCHIAN_BREAKOUT_DEFAULTS = {
    "entry_period": 20,
    "exit_period": 10,
    "atr_period": 14,
    "atr_stop_multiple": 2.0,
    "take_profit_r_multiple": 2.0,
    "atr_trail_multiple": 2.0,
    "atr_size_reference_percent": 1.5,
    "min_size_scale": 0.5,
}
_EMA_SCALPING_ALLOWED_MINUTE_BUCKETS = {3, 5}
_EMA_SCALPING_REWARD_MULTIPLE = 2.0
_EMA_SCALPING_MIN_GAP_PERCENT = 0.01
_EMA_SCALPING_MIN_SLOPE_PERCENT = 0.005
_SUPERTREND_PIVOT_DEFAULTS = {
    "daily_bars": 10,
    "supertrend_period": 10,
    "supertrend_multiplier": 3.0,
    "pivot_tolerance_percent": 0.05,
    "stop_beyond_level_percent": 0.05,
    "take_profit_r_multiple": 2.0,
    "chop_lookback_bars": 12,
    "chop_max_flips": 3,
    "chop_max_range_percent": 0.5,
}
_EMA_TREND_PULLBACK_DEFAULTS = {
    "rsi_period": 14,
    "volume_average_period": 20,
    "swing_lookback_bars": 5,
    "long_rsi_min": 40.0,
    "long_rsi_max": 55.0,
    "short_rsi_min": 45.0,
    "short_rsi_max": 60.0,
    "partial_take_profit_r_multiple": 1.0,
    "final_take_profit_r_multiple": 2.0,
}
_EMA_TREND_PULLBACK_FAST_PERIOD = 20
_EMA_TREND_PULLBACK_SLOW_PERIOD = 50
_OPENING_RVOL_BREAKOUT_DEFAULTS = {
    "relative_volume_lookback_days": 20,
    "min_relative_volume": 2.0,
    "min_opening_volume": 500.0,
    "min_body_to_range_ratio": 0.5,
    "atr_period": 14,
    "atr_stop_multiple": 1.0,
    "take_profit_r_multiple": 2.0,
}
_TRAILING_STOP_MODE_ATR = "atr"
_TRAILING_STOP_MODE_SWING = "swing"
_TRAILING_STOP_MODE_MOVING_AVERAGE = "moving_average"
_MACD_SUPPORT_RESISTANCE_TRAILING_STOP_MODES = {
    _TRAILING_STOP_MODE_ATR,
    _TRAILING_STOP_MODE_SWING,
    _TRAILING_STOP_MODE_MOVING_AVERAGE,
}
_MACD_SUPPORT_RESISTANCE_DEFAULTS = {
    "bars_per_timeframe": 100,
    "swing_window": 5,
    "level_tolerance_percent": 0.25,
    "signal_period": 9,
    "atr_period": 14,
    "initial_stop_atr_multiplier": 1.5,
    "trailing_stop_mode": _TRAILING_STOP_MODE_ATR,
    "trailing_atr_multiplier": 2.0,
    "trailing_ma_period": 21,
}
_ORB_STOP_MODE_INSIDE_RANGE = "inside_range"
_ORB_STOP_MODE_OPPOSITE_SIDE = "opposite_side"
_ORB_TARGET_MODE_2R = "2r"
_ORB_TARGET_MODE_3R = "3r"
_ORB_TARGET_MODE_MEASURED_MOVE = "measured_move"
_ORB_TARGET_MODE_DAY_EXTREME = "day_extreme"
_DELAYED_ORB_CONFIRMATION_STOP_MODES = {
    _ORB_STOP_MODE_INSIDE_RANGE,
    _ORB_STOP_MODE_OPPOSITE_SIDE,
}
_DELAYED_ORB_CONFIRMATION_TARGET_MODES = {
    _ORB_TARGET_MODE_2R,
    _ORB_TARGET_MODE_3R,
    _ORB_TARGET_MODE_MEASURED_MOVE,
}
_DELAYED_ORB_CONFIRMATION_DEFAULTS = {
    "opening_range_minutes": 15,
    "confirmation_minutes": 5,
    "stop_mode": _ORB_STOP_MODE_INSIDE_RANGE,
    "target_mode": _ORB_TARGET_MODE_2R,
    "stop_after_losses_per_session": 0,
}
_ORB_FIBONACCI_PULLBACK_TAKE_PROFIT_MODES = {
    _ORB_TARGET_MODE_2R,
    _ORB_TARGET_MODE_3R,
    _ORB_TARGET_MODE_DAY_EXTREME,
}
_ORB_FIBONACCI_PULLBACK_DEFAULTS = {
    "opening_range_minutes": 15,
    "swing_lookback_bars": 5,
    "take_profit_mode": _ORB_TARGET_MODE_2R,
}
_VWAP_ATR_MEAN_REVERSION_TAKE_PROFIT_MODES = {"vwap", "half_vwap_distance", "r_multiple"}
_VWAP_ATR_MEAN_REVERSION_DEFAULTS = {
    "atr_period": 14,
    "rsi_period": 14,
    "adx_period": 14,
    "stretch_atr_multiple": 1.0,
    "rsi_oversold": 30.0,
    "rsi_overbought": 70.0,
    "adx_max": 20.0,
    "vwap_slope_bars": 5,
    "flat_vwap_threshold_bps": 8.0,
    "local_extreme_lookback": 5,
    "stop_buffer_atr": 0.1,
    "take_profit_mode": "vwap",
    "take_profit_r_multiple": 1.5,
}
_BOLLINGER_RSI_REVERSAL_TAKE_PROFIT_MODES = {"middle_band", "vwap", "two_r"}
_BOLLINGER_RSI_REVERSAL_DEFAULTS = {
    "rsi_period": 14,
    "rsi_oversold": 30.0,
    "rsi_overbought": 70.0,
    "bollinger_period": 20,
    "bollinger_stddev": 2.0,
    "adx_period": 14,
    "adx_max": 25.0,
    "swing_stop_lookback_bars": 5,
    "stop_buffer_percent": 0.1,
    "take_profit_mode": "middle_band",
    "take_profit_r_multiple": 2.0,
}
_BOLLINGER_MEAN_REVERSION_TAKE_PROFIT_MODES = {"middle_band", "vwap", "fixed_r"}
_BOLLINGER_MEAN_REVERSION_DEFAULTS = {
    "bollinger_period": 120,
    "bollinger_stddev": 4.5,
    "atr_period": 14,
    "atr_stop_buffer": 0.5,
    "take_profit_mode": "middle_band",
    "take_profit_r_multiple": 1.5,
    "news_blackout_windows": ["08:25-08:35", "09:55-10:05", "13:55-14:05"],
}
_FISHER_MEAN_REVERSION_DEFAULTS = {
    "fisher_length": 10,
    "fisher_extreme_threshold": 1.5,
    "price_stretch_percent": 0.2,
    "ema_slope_lookback_bars": 5,
    "ema_slope_max_percent": 0.6,
    "swing_stop_lookback_bars": 5,
    "take_profit_r_multiple": 2.0,
}
_VWAP_GAP_RETRACE_DEFAULTS = {
    "min_gap_percent": 2.0,
    "wait_start_minutes": 5,
    "wait_end_minutes": 15,
    "min_volume_ratio": 1.0,
    "stop_beyond_vwap_percent": 0.1,
    "touch_tolerance_percent": 0.1,
    "bars_to_fetch": 2000,
}
_REGULAR_SESSION_OPEN = time(hour=9, minute=30)
_REGULAR_SESSION_CLOSE = time(hour=16, minute=0)
_FVG_TARGET_MODE_2R = "2r"
_FVG_TARGET_MODE_3R = "3r"
_FVG_TARGET_MODE_NEXT_LIQUIDITY = "next_liquidity"
_FVG_SWEEP_MSS_TARGET_MODES = {
    _FVG_TARGET_MODE_2R,
    _FVG_TARGET_MODE_3R,
    _FVG_TARGET_MODE_NEXT_LIQUIDITY,
}
_FVG_SWEEP_MSS_DEFAULTS = {
    "swing_window": 5,
    "volume_lookback_bars": 20,
    "strong_volume_multiplier": 1.5,
    "stop_buffer_percent": 0.05,
    "target_mode": _FVG_TARGET_MODE_NEXT_LIQUIDITY,
}
_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS = {
    "benchmark_symbol": "MES",
    "move_lookback_bars": 3,
    "atr_period": 14,
    "relative_volume_period": 20,
    "relative_volume_cap": 3.0,
    "long_score_threshold": 1.5,
    "short_score_threshold": -1.5,
    "ema_period": 9,
    "stop_structure_window": 5,
    "stop_atr_multiple": 0.25,
    "take_profit_r_multiple": 2.0,
}
_RELATIVE_STRENGTH_SPY_DEFAULTS = {
    "benchmark_symbol": "MES",
    "comparison_bars": 12,
    "pullback_lookback_bars": 3,
    "relative_volume_period": 20,
    "minimum_relative_volume": 2.0,
    "minimum_relative_strength_percent": 0.25,
    "minimum_benchmark_move_percent": 0.1,
    "ema_period": 9,
    "swing_window": 5,
    "major_level_lookback_bars": 40,
    "entry_level_tolerance_percent": 0.4,
    "stop_buffer_percent": 0.1,
    "take_profit_r_multiple": 2.0,
}
_PULLBACK_TRAP_REVERSAL_DEFAULTS = {
    "pullback_lookback_bars": 4,
    "micro_level_window": 3,
    "volume_baseline_bars": 20,
    "volume_spike_multiple": 1.5,
    "wick_to_body_ratio_min": 1.5,
    "stop_buffer_percent": 0.1,
    "take_profit_r_multiple": 2.0,
    "trend_confirmation_bars": 3,
    "min_countertrend_bars": 2,
    "pullback_range_multiplier": 1.25,
    "prior_swing_window": 10,
}


@dataclass
class _CandleProviderFlight:
    event: Event
    result: list[dict[str, Any]] | None = None
    error: Exception | None = None


_CANDLE_PROVIDER_FLIGHT_LOCK = Lock()
_CANDLE_PROVIDER_FLIGHTS: dict[tuple[Any, ...], _CandleProviderFlight] = {}


@dataclass(frozen=True)
class SignalResult:
    action: str
    reason: str
    candle_timestamp: datetime | None
    price: float | None
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class SupportResistanceLevel:
    side: str
    price: float
    timestamp: datetime
    timeframe: str
    source_index: int
    score: float


@dataclass(frozen=True)
class PivotLevel:
    name: str
    kind: str
    price: float


@dataclass(frozen=True)
class SupertrendState:
    timestamp: datetime
    value: float
    direction: str
    upper_band: float
    lower_band: float


@dataclass(frozen=True)
class FairValueGapZone:
    side: str
    lower_price: float
    upper_price: float
    timestamp: datetime
    source_index: int


@dataclass(frozen=True)
class LevelStrategyContext:
    higher_closed: list[ProjectXMarketCandle]
    lower_closed: list[ProjectXMarketCandle]
    latest: ProjectXMarketCandle | None
    latest_timestamp: datetime | None
    latest_price: float | None
    raw_levels: list[SupportResistanceLevel]
    supports: list[SupportResistanceLevel]
    resistances: list[SupportResistanceLevel]
    support_touch: tuple[SupportResistanceLevel, float] | None
    resistance_touch: tuple[SupportResistanceLevel, float] | None
    nearest_touch: tuple[SupportResistanceLevel, float] | None
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class LiquiditySweepRetestSetup:
    action: str
    trigger_level: SupportResistanceLevel
    sweep_candle: ProjectXMarketCandle
    reclaim_candle: ProjectXMarketCandle
    retest_candle: ProjectXMarketCandle
    stop_loss: float
    take_profit: float
    risk: float
    reward_r: float
    target_mode: str
    target_source: str
    target_level: SupportResistanceLevel | None = None


@dataclass(frozen=True)
class OpenPositionLot:
    qty: float
    timestamp: datetime
    price: float


@dataclass(frozen=True)
class OpenPositionState:
    net_qty: float
    avg_entry_price: float | None
    opened_at: datetime | None

    @property
    def side(self) -> str:
        if self.net_qty > 0:
            return "long"
        if self.net_qty < 0:
            return "short"
        return "flat"

    @property
    def abs_qty(self) -> float:
        return abs(self.net_qty)


@dataclass(frozen=True)
class LiveExecutionPreflight:
    account_state: str
    account_can_trade: bool
    account_automation_eligible: bool | None
    current_position_qty: float
    account_has_open_position: bool
    working_order_signed_sizes: tuple[float, ...]
    working_orders: tuple[dict[str, Any], ...]
    account_gross_position_qty: float
    current_contract_worst_case_gross_qty: float
    account_unrealized_pnl: float
    unrealized_pnl_complete: bool
    daily_pnl: float
    entry_trades_today: int
    prior_delivery_contract_ids: tuple[str, ...]
    observed_at: datetime
    latest_account_loss_at: datetime | None = None
    daily_fills: tuple[tuple[dict[str, Any], float | None], ...] = ()
    positions: tuple[dict[str, Any], ...] = ()
    provider_accounts: tuple[dict[str, Any], ...] = ()
    provider_probe_started: float = 0


@dataclass
class _DispatchAuthority:
    close: bot_exposure.CloseAuthority | None = None
    entry: practice_accounts.PracticeApproval | None = None


@dataclass(frozen=True)
class ReconciliationOutcome:
    unresolved_count: int
    error: Exception | None
    resolved_count: int = 0

    def __iter__(self):
        """Preserve the legacy two-value unpacking contract for callers/tests."""

        yield self.unresolved_count
        yield self.error


@dataclass
class _BrokerActionAuditAttempt:
    raw_request: dict[str, Any]
    status: str = "pending"
    provider_order_id: str | None = None
    rejection_reason: str | None = None
    raw_response: Any = None


@dataclass(frozen=True)
class EmergencyFlattenResult:
    run: BotRun
    confirmed_flat: bool
    status: str
    risk_block: RiskBlock | None
    audit: dict[str, Any]


@dataclass(frozen=True)
class AccountEmergencyFlattenResult:
    account_id: int
    audit_id: int
    confirmed_flat: bool
    status: str
    risk_block: RiskBlock | None
    audit: dict[str, Any]
    disabled_bot_config_ids: tuple[int, ...]
    stopped_bot_run_ids: tuple[int, ...]


def _canonical_snapshot_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return _as_utc(value).isoformat()
    if isinstance(value, dict):
        return tuple(sorted((str(key), _canonical_snapshot_value(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_canonical_snapshot_value(item) for item in value)
    if isinstance(value, Number) and not isinstance(value, bool):
        return float(value)
    return value


def _bot_config_evaluation_snapshot(config: BotConfig) -> tuple[tuple[str, Any], ...]:
    return tuple(
        (column.name, _canonical_snapshot_value(getattr(config, column.name)))
        for column in BotConfig.__table__.columns
    )


def _account_execution_snapshot(account: Account, *, simulation_only: bool = False) -> tuple[tuple[str, Any], ...]:
    fields = (
        "id",
        "user_id",
        "provider",
        "external_id",
        "trade_data_source",
        "name",
        "display_name",
        "account_state",
        "can_trade",
        "archived_at",
    )
    if simulation_only:
        fields = tuple(field for field in fields if field not in {'name', 'display_name', 'account_state', 'can_trade'})
    return tuple((field, _canonical_snapshot_value(getattr(account, field))) for field in fields)


def _bot_run_execution_snapshot(run: BotRun) -> tuple[tuple[str, Any], ...]:
    fields = ("id", "user_id", "bot_config_id", "account_id", "status", "dry_run", "started_at")
    return tuple((field, _canonical_snapshot_value(getattr(run, field))) for field in fields)


def _detached_bot_config_copy(config: BotConfig) -> BotConfig:
    return BotConfig(
        **{
            column.name: deepcopy(getattr(config, column.name))
            for column in BotConfig.__table__.columns
        }
    )


@dataclass(frozen=True)
class EvaluationResult:
    status: EvaluationStatus
    correlation_id: str
    idempotency_key: str | None
    duplicate_of_order_attempt_id: int | None
    config: BotConfig
    run: BotRun | None
    decision: BotDecision
    order_attempt: BotOrderAttempt | None
    risk_events: list[BotRiskEvent]
    analysis: dict[str, Any]
    candles: list[ProjectXMarketCandle]


@dataclass(frozen=True)
class BotWorkerLeaseToken:
    """Unforgeable-for-the-process lease identity carried by worker evaluations.

    ``owner_id`` contains the runtime's per-process UUID.  The evaluator also
    receives the configured TTL so it can renew the already-owned lease while
    holding the lease-row lock across a provider mutation and its audit write.
    Manual evaluations omit this token and remain independent of the worker.
    """

    lease_name: str
    owner_id: str
    lease_ttl_seconds: float
    mutation_allowed: Callable[[], bool] | None = None


class _ProviderMutationBlocked(RuntimeError):
    """Carries a fail-closed risk result from the final mutation boundary."""

    def __init__(self, block: RiskBlock):
        super().__init__(block.code)
        self.block = block


class BotRunEvaluationError(RuntimeError):
    """Carries a durable failed-run audit that the API layer must commit."""

    def __init__(self, *, cause: BaseException, run: BotRun, correlation_id: str):
        super().__init__(sanitize_error(cause))
        self.cause = cause
        self.run = run
        self.correlation_id = correlation_id


class AccountEmergencyLatchActiveError(RuntimeError):
    """Raised when an account is not yet verified clear after a kill switch."""

    code = "account_emergency_flatten_unresolved"

    def __init__(self, *, action_id: int, status: str):
        super().__init__(self.code)
        self.action_id = int(action_id)
        self.status = str(status)


class EmergencyIntentUnavailable(RuntimeError):
    """The shared account lock failed before emergency intent insertion."""


class _AccountEmergencyActionOwnershipLost(RuntimeError):
    """The pending emergency action was reclaimed after this worker stalled."""


def list_bot_configs(
    db: Session,
    *,
    user_id: str,
    account_id: int | None = None,
) -> list[BotConfig]:
    query = db.query(BotConfig).filter(BotConfig.user_id == user_id)
    if account_id is not None:
        query = query.filter(BotConfig.account_id == account_id)
    return query.order_by(BotConfig.created_at.desc(), BotConfig.id.desc()).all()


def get_bot_config(db: Session, *, user_id: str, bot_config_id: int) -> BotConfig | None:
    return (
        db.query(BotConfig)
        .filter(BotConfig.user_id == user_id)
        .filter(BotConfig.id == bot_config_id)
        .one_or_none()
    )


def create_bot_config(db: Session, *, user_id: str, payload: Any) -> BotConfig:
    _require_strategy_available(payload.strategy_type)
    account = _require_owned_account(db, user_id=user_id, account_id=payload.account_id)
    _require_projectx_trade_data_source(account)
    name = _validate_unique_bot_name(db, user_id=user_id, name=payload.name)
    strategy_type = _validate_strategy_type(payload.strategy_type)
    strategy_params = _normalize_strategy_params(strategy_type, payload.strategy_params)
    fast_period, slow_period = _normalized_strategy_period_values(
        strategy_type,
        fast_period=int(payload.fast_period),
        slow_period=int(payload.slow_period),
    )
    _validate_strategy_configuration(
        strategy_type=strategy_type,
        timeframe_unit=str(payload.timeframe_unit),
        timeframe_unit_number=int(payload.timeframe_unit_number),
        fast_period=fast_period,
        slow_period=slow_period,
    )
    _validate_session_time(payload.trading_start_time)
    _validate_session_time(payload.trading_end_time)

    row = BotConfig(
        user_id=user_id,
        account_id=payload.account_id,
        name=name,
        enabled=bool(payload.enabled),
        execution_mode=payload.execution_mode,
        strategy_type=strategy_type,
        strategy_params=strategy_params,
        contract_id=payload.contract_id.strip(),
        symbol=_normalized_optional_text(payload.symbol),
        timeframe_unit=payload.timeframe_unit,
        timeframe_unit_number=payload.timeframe_unit_number,
        lookback_bars=payload.lookback_bars,
        fast_period=fast_period,
        slow_period=slow_period,
        order_size=payload.order_size,
        max_contracts=payload.max_contracts,
        max_daily_loss=payload.max_daily_loss,
        max_trades_per_day=payload.max_trades_per_day,
        max_open_position=payload.max_open_position,
        allowed_contracts=_normalize_allowed_contracts(payload.allowed_contracts),
        trading_start_time=payload.trading_start_time,
        trading_end_time=payload.trading_end_time,
        cooldown_seconds=payload.cooldown_seconds,
        max_data_staleness_seconds=payload.max_data_staleness_seconds,
        allow_market_depth=payload.allow_market_depth,
    )
    db.add(row)
    db.flush()
    return row


def update_bot_config(db: Session, *, user_id: str, bot_config_id: int, payload: Any) -> BotConfig:
    row = _require_bot_config(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        lock_for_update=True,
    )

    current_account = _require_owned_account(db, user_id=user_id, account_id=int(row.account_id))
    _require_projectx_trade_data_source(current_account)

    update_data = payload.model_dump(exclude_unset=True)
    if "strategy_type" in update_data or update_data.get("enabled"):
        _require_strategy_available(update_data.get("strategy_type", row.strategy_type))
    if "account_id" in update_data:
        target_account_id = int(update_data["account_id"])
        if target_account_id != int(row.account_id):
            running_run = (
                db.query(BotRun.id)
                .filter(BotRun.user_id == user_id)
                .filter(BotRun.bot_config_id == int(row.id))
                .filter(BotRun.status == "running")
                .with_for_update()
                .first()
            )
            if bool(row.enabled) or bool(update_data.get("enabled")) or running_run is not None:
                raise ValueError("bot_account_change_requires_disabled_stopped_bot")
        target_account = _require_owned_account(
            db,
            user_id=user_id,
            account_id=target_account_id,
        )
        _require_projectx_trade_data_source(target_account)
    if "name" in update_data and update_data["name"] is not None:
        update_data["name"] = _validate_unique_bot_name(
            db,
            user_id=user_id,
            name=update_data["name"],
            exclude_bot_config_id=bot_config_id,
        )
    if "contract_id" in update_data and update_data["contract_id"] is not None:
        update_data["contract_id"] = str(update_data["contract_id"]).strip()
    if "symbol" in update_data:
        update_data["symbol"] = _normalized_optional_text(update_data["symbol"])
    if "strategy_type" in update_data and update_data["strategy_type"] is not None:
        update_data["strategy_type"] = _validate_strategy_type(update_data["strategy_type"])
    if "allowed_contracts" in update_data and update_data["allowed_contracts"] is not None:
        update_data["allowed_contracts"] = _normalize_allowed_contracts(update_data["allowed_contracts"])
    if "trading_start_time" in update_data and update_data["trading_start_time"] is not None:
        _validate_session_time(update_data["trading_start_time"])
    if "trading_end_time" in update_data and update_data["trading_end_time"] is not None:
        _validate_session_time(update_data["trading_end_time"])

    for key, value in update_data.items():
        setattr(row, key, value)

    row.fast_period, row.slow_period = _normalized_strategy_period_values(
        str(row.strategy_type),
        fast_period=int(row.fast_period),
        slow_period=int(row.slow_period),
    )
    _validate_strategy_configuration(
        strategy_type=str(row.strategy_type),
        timeframe_unit=str(row.timeframe_unit),
        timeframe_unit_number=int(row.timeframe_unit_number),
        fast_period=int(row.fast_period),
        slow_period=int(row.slow_period),
    )
    if "strategy_type" in update_data or "strategy_params" in update_data:
        row.strategy_params = _normalize_strategy_params(str(row.strategy_type), row.strategy_params)
    row.updated_at = datetime.now(timezone.utc)
    db.flush()
    return row


def delete_bot_config(db: Session, *, user_id: str, bot_config_id: int) -> None:
    row = _require_bot_config(db, user_id=user_id, bot_config_id=bot_config_id, lock_for_update=True)
    from .topbot_time_exit import pending_exits
    if pending_exits(db).filter(BotOrderAttempt.bot_config_id == bot_config_id,
                                BotOrderAttempt.user_id == user_id).first() is not None:
        raise ValueError("A timed Practice exit is pending; verify the position flat before deleting this bot.")

    filters = {"user_id": user_id, "bot_config_id": bot_config_id}
    db.query(BotOrderAttempt).filter_by(**filters).update(
        {
            BotOrderAttempt.bot_config_id: None,
            BotOrderAttempt.bot_run_id: None,
            BotOrderAttempt.bot_decision_id: None,
        },
        synchronize_session=False,
    )
    db.query(BotRiskEvent).filter_by(**filters).delete(synchronize_session=False)
    db.query(BotDecision).filter_by(**filters).delete(synchronize_session=False)
    db.query(BotRun).filter_by(**filters).delete(synchronize_session=False)
    db.delete(row)
    db.flush()


def _fail_active_bot_run_after_evaluation_error(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    bot_run_id: int,
    error: Exception,
) -> BotRun | None:
    """Fail only the run that is still active; a superseded run is a no-op."""

    if not db.is_active:
        db.rollback()
    config = _require_bot_config(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        lock_for_update=True,
    )
    current_run = _find_bot_run(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        bot_run_id=bot_run_id,
        lock_for_update=True,
    )
    if current_run is None or str(current_run.status) != "running":
        return current_run

    transition_bot_run(
        current_run,
        "error",
        reason="evaluation_failed",
        error=error,
    )
    config.enabled = False
    state = dict(current_run.raw_state) if isinstance(current_run.raw_state, dict) else {}
    state["phase"] = "error"
    current_run.raw_state = state
    db.flush()
    return current_run


def _preserve_active_run_after_retryable_pre_routing_error(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    bot_run_id: int,
    correlation_id: str,
    error: BaseException,
) -> bool:
    """Keep a continuous run armed only for a proven pre-routing provider outage."""

    if isinstance(error, SQLAlchemyError):
        return False
    retryable_provider_error = isinstance(error, (TimeoutError, ConnectionError))
    if isinstance(error, ProjectXClientError):
        status_code = getattr(error, "status_code", None)
        retryable_provider_error = bool(
            getattr(error, "reason_code", None) == PROJECTX_ERROR_NETWORK
            or status_code in {408, 429}
            or (status_code is not None and int(status_code) >= 500)
        )
    if not retryable_provider_error:
        return False

    # Discard only the failed evaluation transaction, then inspect durable audit
    # rows.  A committed pending/ambiguous mutation means the run must remain
    # terminal; retrying could duplicate exposure.
    db.rollback()
    unresolved_attempt = (
        db.query(BotOrderAttempt.id)
        .filter(BotOrderAttempt.user_id == user_id)
        .filter(BotOrderAttempt.bot_config_id == int(bot_config_id))
        .filter(BotOrderAttempt.bot_run_id == int(bot_run_id))
        .filter(BotOrderAttempt.correlation_id == correlation_id)
        .filter(BotOrderAttempt.status.in_(["pending", "submission_unknown"]))
        .first()
    )
    if unresolved_attempt is not None:
        return False

    current_run = _find_bot_run(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        bot_run_id=bot_run_id,
        lock_for_update=True,
    )
    config = _require_bot_config(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        lock_for_update=True,
    )
    if current_run is None or str(current_run.status) != "running" or not bool(config.enabled):
        return False

    state = dict(current_run.raw_state) if isinstance(current_run.raw_state, dict) else {}
    state["phase"] = "retry_wait"
    state["last_transient_error"] = {
        "correlation_id": correlation_id,
        "error_type": type(error).__name__,
        "message": sanitize_error(error, max_length=180),
        "provider_status_code": getattr(error, "status_code", None),
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }
    current_run.raw_state = state
    current_run.last_heartbeat_at = datetime.now(timezone.utc)
    db.flush()
    return True


def start_bot_run(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    client: ProjectXClient,
    dry_run: bool | None = None,
    confirm_live_order_routing: bool = False,
    continuous: bool = False,
    schedule_version: str | None = None,
    deployment=None,
) -> EvaluationResult:
    from . import practice_session
    correlation_id = new_correlation_id()
    config = _require_bot_config(db, user_id=user_id, bot_config_id=bot_config_id, lock_for_update=True)
    if str(config.strategy_type) == "topbot_adaptive":
        from .topbot_strategy import require_configured, selected as dom_selected, MESSAGE
        require_configured()
        if not dom_selected(config.strategy_params):
            raise ValueError(MESSAGE)
    account = _require_owned_account(
        db,
        user_id=user_id,
        account_id=int(config.account_id),
        lock_for_update=True,
    )
    _require_projectx_trade_data_source(account)
    _require_account_emergency_latch_clear(
        db,
        user_id=user_id,
        account_id=int(config.account_id),
    )
    resolved_dry_run = effective_dry_run(requested_dry_run=dry_run)
    scheduled = None
    if (schedule_version or deployment is not None) and (
        resolved_dry_run or not continuous or not confirm_live_order_routing
    ):
        raise ValueError(practice_accounts.DENIED)
    if not resolved_dry_run:
        _require_strategy_available(str(config.strategy_type))
        from .topbot_mathematical import selected, require_live_worker
        if str(config.strategy_type) == "topbot_adaptive":
            require_live_worker()
            if not continuous or not confirm_live_order_routing:
                raise ValueError("Experimental Practice routing requires an explicitly confirmed continuous run.")
        shared_account_block = _shared_broker_account_block(
            db, user_id=user_id, account_id=int(config.account_id)
        )
        if shared_account_block is not None:
            raise ValueError(shared_account_block.code)
        if account.archived_at is not None or _looks_like_live_funded_account(account):
            raise ValueError(practice_accounts.DENIED)
        if deployment is not None:
            scheduled = deployment.prepare(db, config)
        elif schedule_version:
            scheduled = practice_session.prepare_start(db, config, client, schedule_version)
        else:
            if practice_session.has_schedule(config):
                raise ValueError(practice_accounts.DENIED)
            approval = practice_accounts.probe(client, user_id, int(config.account_id),
                                               config_id=practice_accounts.review_config(config))
            if account.name != approval.provider_name:
                raise ValueError(practice_accounts.DENIED)
    now = datetime.now(timezone.utc)
    config.enabled = True
    config.updated_at = now
    _stop_running_bot_runs(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        reason="superseded_by_manual_start",
        now=now,
    )
    if not resolved_dry_run:
        sibling_live_run = (
            db.query(BotRun.id)
            .filter(BotRun.user_id == user_id)
            .filter(BotRun.account_id == int(config.account_id))
            .filter(BotRun.bot_config_id != int(config.id))
            .filter(BotRun.status == "running")
            .filter(BotRun.dry_run.is_(False))
            .first()
        )
        if sibling_live_run is not None:
            raise ValueError(
                "account_live_bot_already_running: only one live bot may own an account"
            )
    # Release the partial active-run uniqueness slot before inserting the replacement.
    db.flush()
    from . import topbot_reclaim
    previous_reclaim = {}
    if str(config.strategy_type) == "topbot_adaptive" and topbot_reclaim.selected(config.strategy_params):
        previous_run = (db.query(BotRun).filter_by(user_id=user_id, account_id=config.account_id,
                        bot_config_id=config.id, dry_run=resolved_dry_run).order_by(BotRun.id.desc()).first())
        if previous_run and (previous_run.raw_state or {}).get("wall_reclaim"):
            previous_reclaim["wall_reclaim"] = previous_run.raw_state["wall_reclaim"]
    run = BotRun(
        user_id=user_id,
        bot_config_id=int(config.id),
        account_id=int(config.account_id),
        status="running",
        dry_run=resolved_dry_run,
        started_at=now,
        last_heartbeat_at=now,
        raw_state={
            "source": "manual_start",
            **previous_reclaim,
            "phase": "evaluating",
            "correlation_id": correlation_id,
            "execution_mode": "dry_run" if resolved_dry_run else "live",
            # A worker may adopt a persisted live run only when the originating
            # request explicitly armed live routing.  Execution mode alone is
            # not durable proof of that confirmation.
            "live_routing_confirmed": bool(
                confirm_live_order_routing and not resolved_dry_run
            ),
            "continuous": bool(continuous),
        },
    )
    try:
        with db.begin_nested():
            db.add(run)
            db.flush()
    except IntegrityError as exc:
        active_run = (
            db.query(BotRun.id)
            .filter(BotRun.user_id == user_id)
            .filter(BotRun.bot_config_id == int(config.id))
            .filter(BotRun.status == "running")
            .first()
        )
        if active_run is None:
            conflicting_account_run = (
                db.query(BotRun.id)
                .filter(BotRun.user_id == user_id)
                .filter(BotRun.account_id == int(config.account_id))
                .filter(BotRun.status == "running")
                .filter(BotRun.dry_run.is_(False))
                .first()
                if not resolved_dry_run
                else None
            )
            if conflicting_account_run is not None:
                raise ValueError(
                    "account_live_bot_already_running: only one live bot may own an account"
                ) from exc
            raise
        raise ValueError("bot_run_start_conflict: another request already started this bot") from exc
    # The enabled config and running audit row must be durable before evaluation
    # releases its database connection for market-provider I/O.
    if scheduled:
        practice_session.bind_start(scheduled, run, deployment=deployment)
    try:
        db.commit()
    except Exception:
        if scheduled:
            practice_session.end_schedule(run.id)
        raise
    if str(config.strategy_type) == "topbot_adaptive":
        from .topbot_audit import record
        record(user_id, config.account_id, "run_started", config_id=config.id, run_id=run.id,
               execution_mode="dry_run" if resolved_dry_run else "practice_api")
    try:
        result = evaluate_bot_config(
            db,
            user_id=user_id,
            config=config,
            account=account,
            client=client,
            run=run,
            dry_run=resolved_dry_run,
            confirm_live_order_routing=confirm_live_order_routing,
            correlation_id=correlation_id,
            preserve_run_on_transient_pre_routing_error=bool(continuous),
        )
        return result
    except Exception as exc:
        preserved = bool(continuous) and _preserve_active_run_after_retryable_pre_routing_error(
            db,
            user_id=user_id,
            bot_config_id=bot_config_id,
            bot_run_id=int(run.id),
            correlation_id=correlation_id,
            error=exc,
        )
        current_run = (
            _find_bot_run(
                db,
                user_id=user_id,
                bot_config_id=bot_config_id,
                bot_run_id=int(run.id),
            )
            if preserved
            else _fail_active_bot_run_after_evaluation_error(
                db,
                user_id=user_id,
                bot_config_id=bot_config_id,
                bot_run_id=int(run.id),
                error=exc,
            )
        )
        log_bot_event(
            logger,
            "bot_evaluation_failed",
            user_id=user_id,
            bot_config_id=bot_config_id,
            bot_run_id=int(run.id),
            account_id=int(run.account_id),
            correlation_id=correlation_id,
            execution_mode="dry_run" if resolved_dry_run else "live",
            evaluation_status="error",
            error_type=type(exc).__name__,
        )
        raise BotRunEvaluationError(
            cause=exc,
            run=current_run or run,
            correlation_id=correlation_id,
        ) from exc


def evaluate_bot_config(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    account: Account | None,
    client: ProjectXClient,
    run: BotRun | None = None,
    dry_run: bool | None = None,
    confirm_live_order_routing: bool = False,
    correlation_id: str | None = None,
    preserve_run_on_transient_pre_routing_error: bool = False,
    worker_lease_token: BotWorkerLeaseToken | None = None,
) -> EvaluationResult:
    bot_config_id = int(config.id)
    bot_run_id = int(run.id) if run is not None else None
    correlation_id = correlation_id or new_correlation_id()
    started = perf_counter()
    diagnostic_context = {
        "user_id": user_id,
        "bot_config_id": bot_config_id, "bot_run_id": bot_run_id,
        "account_id": config.account_id, "correlation_id": correlation_id,
        "strategy_type": config.strategy_type,
        "config_hash": hashlib.sha256(repr(_bot_config_evaluation_snapshot(config)).encode()).hexdigest(),
    }
    evaluation_started_at = datetime.now(timezone.utc)
    diagnostic_event(logger, "bot_evaluation_started", **diagnostic_context)
    timing, timing_token = evaluation_timing.begin()
    from .topbot_strategy import selected as dom_selected
    from .topbot_audit import record as audit_record, AuditedClient
    audit_context = dict(owner=str(user_id), account_id=int(config.account_id), config_id=bot_config_id,
                         run_id=bot_run_id, contract_id=str(config.contract_id), correlation_id=correlation_id)
    audit_enabled = str(config.strategy_type) == "topbot_adaptive" and dom_selected(config.strategy_params)
    try:
        if audit_enabled:
            audit_record(**audit_context, kind="evaluation_started")
            client = AuditedClient(client, audit_context)
        result = _evaluate_bot_config_impl(
            db,
            user_id=user_id,
            config=config,
            account=account,
            client=client,
            run=run,
            dry_run=dry_run,
            confirm_live_order_routing=confirm_live_order_routing,
            correlation_id=correlation_id,
            worker_lease_token=worker_lease_token,
        )
        duration_ms = round((perf_counter() - started) * 1000, 3)
        result.analysis['evaluation_timing'] = {
            'evaluation_started_at': evaluation_started_at.isoformat(),
            'evaluation_completed_at': datetime.now(timezone.utc).isoformat(),
            'evaluation_duration_ms': duration_ms,
            'stages': timing.snapshot(),
        }
        result.analysis['evaluation_config_hash'] = diagnostic_context['config_hash']
        diagnostic_event(logger, "bot_evaluation_timing", **diagnostic_context,
                         evaluation_status=result.status, duration_ms=duration_ms)
        if audit_enabled:
            payload = result.decision.raw_payload or {}
            audit_record(**audit_context, kind="evaluation_result", action=result.decision.action,
                         reason=result.decision.reason, status=result.status, decision_id=result.decision.id,
                         order_attempt_id=result.order_attempt.id if result.order_attempt else None,
                         risk_codes=[r.code for r in result.risk_events], price=result.decision.price,
                         depth=payload.get("depth_entry"), stop_loss=payload.get("stop_loss"),
                         depth_recheck=payload.get("depth_recheck"), timing=result.analysis.get("evaluation_timing"),
                         config_hash=diagnostic_context["config_hash"],
                         persistence="Evaluation produced; execution transaction may still be pending")
        return result
    except Exception as exc:
        if audit_enabled:
            try:
                audit_record(**audit_context, kind="evaluation_error", error_type=type(exc).__name__)
            except Exception:
                logger.critical("topbot_audit_write_failed", extra={"bot_run_id": bot_run_id})
        diagnostic_event(logger, "bot_evaluation_failed", level=logging.ERROR,
                         **diagnostic_context, error_type=type(exc).__name__,
                         error_frames=error_frames(exc),
                         reason_code=getattr(exc, "reason_code", None),
                         status_code=getattr(exc, "status_code", None),
                         duration_ms=round((perf_counter() - started) * 1000, 3))
        preserved = (
            bot_run_id is not None
            and preserve_run_on_transient_pre_routing_error
            and _preserve_active_run_after_retryable_pre_routing_error(
                db,
                user_id=user_id,
                bot_config_id=bot_config_id,
                bot_run_id=bot_run_id,
                correlation_id=correlation_id,
                error=exc,
            )
        )
        if bot_run_id is not None and db.is_active and not preserved:
            _fail_active_bot_run_after_evaluation_error(
                db,
                user_id=user_id,
                bot_config_id=bot_config_id,
                bot_run_id=bot_run_id,
                error=exc,
            )
        raise
    finally:
        evaluation_timing.end(timing_token)
        for name, metrics in timing.snapshot().items():
            diagnostic_event(logger, "bot_evaluation_stage_timing", **diagnostic_context,
                             stage=name, **metrics)


@timed_stage("evaluation_overhead")
def _evaluate_bot_config_impl(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    account: Account | None,
    client: ProjectXClient,
    run: BotRun | None = None,
    dry_run: bool | None = None,
    confirm_live_order_routing: bool = False,
    correlation_id: str | None = None,
    worker_lease_token: BotWorkerLeaseToken | None = None,
) -> EvaluationResult:
    del account  # Ownership is always re-read under the caller's user scope.
    correlation_id = correlation_id or new_correlation_id()
    bot_config_id = int(config.id)
    bot_run_id = int(run.id) if run is not None else None
    resolved_dry_run = effective_dry_run(requested_dry_run=dry_run)
    execution_mode = "dry_run" if resolved_dry_run else "live"

    with stage("ownership_preflight"):
        config = _require_bot_config(
            db,
            user_id=user_id,
            bot_config_id=bot_config_id,
            lock_for_update=True,
        )
        if not resolved_dry_run:
            _require_strategy_available(str(config.strategy_type))
            from .topbot_mathematical import selected, require_live_worker
            from .topbot_strategy import selected as dom_selected
            if str(config.strategy_type) == "topbot_adaptive" and (selected(config.strategy_params) or dom_selected(config.strategy_params)):
                require_live_worker()
                if run is None or not isinstance(run.raw_state, dict) or not (
                    run.raw_state.get("continuous") is True and run.raw_state.get("live_routing_confirmed") is True
                ):
                    raise ValueError("Experimental Practice routing requires an explicitly confirmed continuous run.")
        resolved_account = _require_owned_account(
            db,
            user_id=user_id,
            account_id=int(config.account_id),
            lock_for_update=True,
        )
        _require_projectx_trade_data_source(resolved_account)
        if bot_run_id is not None:
            run = _require_running_bot_run(
                db,
                user_id=user_id,
                bot_config_id=bot_config_id,
                bot_run_id=bot_run_id,
                lock_for_update=True,
            )

        config_snapshot = _bot_config_evaluation_snapshot(config)
        from .probabilistic_observation import enabled as observation_enabled
        from .topbot_mathematical import selected as mathematical_selected
        simulation_only = (resolved_dry_run and config.execution_mode == 'dry_run'
                           and config.strategy_type == 'topbot_adaptive'
                           and mathematical_selected(config.strategy_params) and observation_enabled())
        account_snapshot = _account_execution_snapshot(resolved_account, simulation_only=simulation_only)
        run_snapshot = _bot_run_execution_snapshot(run) if run is not None else None
        market_config = _detached_bot_config_copy(config)

        # Evaluation is an explicit transaction boundary. The initial ownership and
        # run checks are durable, then their short-lived locks/connections are
        # released before any market-provider network request.
        db.commit()
    candles, signal = fetch_candles_and_evaluate_strategy(
        db,
        user_id=user_id,
        config=market_config,
        client=client,
    )
    with stage("market_cache_commit"):
        _commit_evaluation_market_cache(db, candles)
    with stage("ownership_recheck"):
        decision_candles = _closed_candles(candles)
        latest_candle = decision_candles[-1] if decision_candles else None
        execution_contract_id = _execution_contract_id(market_config, latest_candle)
        execution_symbol = _execution_symbol(market_config, latest_candle)
        from .topbot_mathematical import selected as mathematical_selected
        mathematical = str(market_config.strategy_type) == "topbot_adaptive" and mathematical_selected(market_config.strategy_params)
        contract_rolled = mathematical and latest_candle is not None and str(latest_candle.contract_id) != str(market_config.contract_id)
        hold_reason = None
        if contract_rolled:
            hold_reason = "contract_rolled"
        elif mathematical and not resolved_dry_run and worker_lease_token is None:
            hold_reason = "worker_lease_required"
        elif not resolved_dry_run and mathematical:
            from .topbot_time_exit import pending_exits
            if pending_exits(db).filter(BotOrderAttempt.account_id == int(market_config.account_id)).first() is not None:
                hold_reason = "mathematical_exit_pending"
        if hold_reason:
            signal = SignalResult("HOLD", hold_reason, signal.candle_timestamp, signal.price,
                                  {"strategy_type": market_config.strategy_type, "hold_reason": hold_reason,
                                   "live_routing_allowed": False})
            if contract_rolled:
                signal.raw_payload['market_discontinuity'] = dict(
                    kind='contract_roll', configured_contract=market_config.contract_id,
                    observed_contract=execution_contract_id,
                    observed_close=_market_candle_close_timestamp(latest_candle).isoformat())
        from .topbot_strategy import selected as dom_selected
        if dom_selected(market_config.strategy_params) and not resolved_dry_run and worker_lease_token is None:
            signal = SignalResult("HOLD", "Waiting for the practice execution worker", None, None,
                                  {"strategy_type": "topbot_adaptive", "live_routing_allowed": False})
        instrument_spec = None
        if signal.action in {"BUY", "SELL"}:
            instrument_spec = _load_or_resolve_instrument_spec(
                db,
                client=client,
                contract_id=execution_contract_id,
                symbol=execution_symbol,
            )
        config = _require_bot_config(
            db,
            user_id=user_id,
            bot_config_id=bot_config_id,
            lock_for_update=True,
        )
        if _bot_config_evaluation_snapshot(config) != config_snapshot:
            raise ValueError("bot_config_changed_during_market_fetch")
        resolved_account = _require_owned_account(
            db,
            user_id=user_id,
            account_id=int(config.account_id),
            lock_for_update=True,
        )
        _require_projectx_trade_data_source(resolved_account)
        if _account_execution_snapshot(resolved_account, simulation_only=simulation_only) != account_snapshot:
            raise ValueError("bot_account_changed_during_market_fetch")
        if bot_run_id is not None:
            run = _require_running_bot_run(
                db,
                user_id=user_id,
                bot_config_id=bot_config_id,
                bot_run_id=bot_run_id,
                lock_for_update=True,
            )
            if run_snapshot is None or _bot_run_execution_snapshot(run) != run_snapshot:
                raise ValueError("bot_run_changed_during_market_fetch")

        from .topbot_instrument_pause import entry_pause_reason, snapshot as instrument_pause_snapshot
        if (not resolved_dry_run and str(config.strategy_type) == "topbot_adaptive"
                and dom_selected(config.strategy_params)):
            pause_reason = entry_pause_reason(
                instrument_pause_snapshot(run), contract_id=execution_contract_id, now=datetime.now(timezone.utc),
                observation=(signal.raw_payload or {}).get("depth_entry", {}),
            )
            if pause_reason:
                signal = SignalResult(
                    "HOLD", "Instrument temporarily unavailable; waiting to recheck a fresh setup.",
                    None, None, {**(signal.raw_payload or {}), "hold_reason": pause_reason,
                                 "live_routing_allowed": False, "instrument_pause": instrument_pause_snapshot(run)},
                )

        if contract_rolled:
            config.enabled = False
            if run is not None:
                transition_bot_run(run, "blocked", reason="contract_rolled")
            db.add(BotRiskEvent(user_id=user_id, bot_config_id=config.id,
                               bot_run_id=run.id if run else None, account_id=config.account_id,
                               severity="warning", code="contract_rolled",
                               message="The active delivery contract changed. Review the new contract and restart the run.",
                               raw_payload={"configured_contract": config.contract_id, "active_contract": execution_contract_id}))
    with stage("market_analysis"):
        analysis = build_bot_market_analysis(candles=candles, config=config, signal=signal)
    with stage("collected_context"):
        from .market_context_bundle import build_collected_context, integrate_collected_context
        evaluation_time = datetime.now(timezone.utc)
        if str(config.strategy_type) == "topbot_adaptive" and dom_selected(config.strategy_params):
            # DOM entries use the live, qualified depth episode. Closed-candle
            # explanation queries do not inform this strategy and can outlive
            # the signal while holding execution locks. Keep them off its path;
            # authoritative depth/account/position/risk checks still run below.
            collected_context = {
                "as_of": evaluation_time.isoformat(), "contract_id": execution_contract_id,
                "status": "not_collected",
                "reason": "Optional closed-candle context is not collected during DOM execution.",
                "events": {"news_risk": "unknown"},
                "order_book": {"eligible": False}, "volume_profile": {"eligible": False},
            }
        else:
            collected_context = build_collected_context(
                db, user_id=user_id, contract_id=execution_contract_id, live=bool(getattr(latest_candle, "live", False)),
                as_of=_market_candle_close_timestamp(latest_candle) if latest_candle is not None else evaluation_time,
                captured_at=evaluation_time,
            )
        if latest_candle is None:
            # Quotes cannot create a closed-candle decision when no candle exists.
            for key in ("order_book", "volume_profile"):
                collected_context[key]["eligible"] = False
                collected_context[key]["reason"] = "No closed decision candle; recorded observations remain separate context."
        try:
            integrate_collected_context(analysis, collected_context)
        except Exception:
            # Optional explanation inputs must never retry or prevent an order.
            collected_context = {"as_of": collected_context.get("as_of"), "contract_id": execution_contract_id,
                "events": {"news_risk": "unknown"}, "status": "unavailable",
                "reason": "Optional context could not be aligned with this closed-candle analysis."}
            analysis["collected_context"] = collected_context
    with stage("trade_plan"):
        evaluation_day_pnl = (
            _todays_account_net_pnl(db, user_id=user_id, account_id=int(config.account_id))
            if signal.action in {"BUY", "SELL"}
            else None
        )
        trade_evaluation = build_signal_trade_evaluation(
            candles=candles,
            config=config,
            signal=signal,
            analysis=analysis,
            current_day_pnl=evaluation_day_pnl,
            collected_context=collected_context,
            tick_size=float(instrument_spec.tick_size) if instrument_spec is not None else None,
            tick_value=float(instrument_spec.tick_value) if instrument_spec is not None else None,
            point_value=instrument_spec.point_value if instrument_spec is not None else None,
        )
        if trade_evaluation is not None:
            analysis["trade_evaluation"] = trade_evaluation
        signal_order_size = _signal_order_size(config=config, signal=signal)
        current_position_qty = _signal_current_position_qty(signal)
        target_position_qty = _signal_target_position_qty(signal)
        actionable_candle_timestamp = _actionable_candle_timestamp(
            signal=signal,
            candles=candles,
            latest_candle=latest_candle,
        )
        idempotency_key = (
            build_action_idempotency_key(
                user_id=user_id,
                bot_config_id=int(config.id),
                candle_timestamp=actionable_candle_timestamp,
                action=signal.action,
                execution_mode=execution_mode,
            )
            if signal.action in {"BUY", "SELL"} and actionable_candle_timestamp is not None
            else None
        )
    with stage("decision_snapshot"):
        simulation = None
        if mathematical:
            from .simulation_eligibility import assess, broker_readiness
            forecast = signal.raw_payload.get('probabilistic_research') or {}
            simulation = assess(owner=user_id, config=config, account=resolved_account, run=run,
                                dry_run=resolved_dry_run, candles=candles, forecast=forecast,
                                now=datetime.now(timezone.utc))
            signal.raw_payload['simulation_eligibility'] = simulation
            signal.raw_payload['broker_readiness'] = broker_readiness(
                account=resolved_account, config=config, run=run, forecast=forecast,
                confirm_live=confirm_live_order_routing)
        decision = BotDecision(
            user_id=user_id,
            bot_config_id=int(config.id),
            bot_run_id=int(run.id) if run is not None and run.id is not None else None,
            account_id=int(config.account_id),
            contract_id=execution_contract_id,
            symbol=execution_symbol,
            decision_type="signal",
            action=signal.action,
            reason=signal.reason,
            candle_timestamp=actionable_candle_timestamp or signal.candle_timestamp,
            price=signal.price,
            quantity=(
                _finite_optional_float(signal_order_size)
                if signal.action in {"BUY", "SELL"}
                else None
            ),
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            raw_payload=dict(signal.raw_payload) if isinstance(signal.raw_payload, dict) else signal.raw_payload,
        )
        db.add(decision)
        db.flush()

        # Capture the analysis before risk gates/order submission. The auxiliary
        # writer receives it only after this transaction successfully commits.
        try:
            from .decision_research import stage_decision_snapshot
            stage_decision_snapshot(db, decision=decision, config=config, signal=signal, analysis=analysis, candles=candles)
        except Exception:
            pass

    with stage("risk_and_routing"):
        risk_events: list[BotRiskEvent] = []
        order_attempt: BotOrderAttempt | None = None
        duplicate_of_order_attempt_id: int | None = None
        evaluation_status: EvaluationStatus = "held" if signal.action == "HOLD" else "evaluated"
        if signal.action in {"BUY", "SELL"}:
            existing_attempt = _find_order_attempt_by_idempotency_key(
                db,
                user_id=user_id,
                bot_config_id=int(config.id),
                idempotency_key=idempotency_key,
            )
            if existing_attempt is not None:
                duplicate_of_order_attempt_id = int(existing_attempt.id)
                _mark_duplicate_decision(
                    decision,
                    existing_attempt=existing_attempt,
                    idempotency_key=idempotency_key,
                )
                evaluation_status = "duplicate_skipped"
            else:
                from .probabilistic_observation import requested as observation_requested
                if mathematical and resolved_dry_run and observation_requested():
                    # Explicit observation admission never uses broker tradability or
                    # broker P&L as simulated account state. Missing evidence fails closed.
                    blocks = [RiskBlock(code=code, message=code.replace('_', ' '))
                              for code in simulation['codes']]
                    if simulation['status'] != 'eligible' and not blocks:
                        blocks = [RiskBlock(code='simulation_eligibility_unknown', message='Simulation eligibility is unknown.')]
                else:
                    blocks = evaluate_risk_gates(
                        db,
                        user_id=user_id,
                        config=config,
                        account=resolved_account,
                        latest_candle=latest_candle,
                        contract_id=execution_contract_id,
                        symbol=execution_symbol,
                        action=signal.action,
                        requested_order_size=signal_order_size,
                        current_position_qty=current_position_qty,
                        target_position_qty=target_position_qty,
                        dry_run=resolved_dry_run,
                        confirm_live_order_routing=confirm_live_order_routing,
                        client=client,
                        decision=decision,
                        instrument_spec=instrument_spec,
                        # Only the final account-locked pass may consult authoritative
                        # provider state. An earlier remote pass would be stale before
                        # routing and would double every live preflight request.
                        perform_live_preflight=False,
                        reconcile_live_submissions=False,
                    )
                from .topbot_strategy import CONFIGURED as topbot_configured
                if not resolved_dry_run or str(config.strategy_type) == "topbot_adaptive":
                    protection_block = _strategy_protection_block(
                        db,
                        config=config,
                        signal=signal,
                        contract_id=execution_contract_id,
                        symbol=execution_symbol,
                        instrument_spec=instrument_spec,
                    )
                    if protection_block is not None:
                        blocks.append(protection_block)
                if idempotency_key is None:
                    blocks.append(
                        RiskBlock(
                            code="missing_actionable_candle_timestamp",
                            message=(
                                "The strategy signal timestamp does not match the latest closed decision candle; "
                                "older signals cannot use newer candles or observations for routing."
                                if signal.candle_timestamp is not None and latest_candle is not None
                                and _as_utc(signal.candle_timestamp) != _as_utc(latest_candle.candle_timestamp)
                                else "Actionable signals require an eligible closed candle timestamp."
                            ),
                            severity="critical",
                        )
                    )

            if existing_attempt is None and blocks:
                risk_events = [
                    _create_risk_event(
                        db,
                        user_id=user_id,
                        config=config,
                        run=run,
                        block=block,
                        correlation_id=correlation_id,
                        decision=decision,
                    )
                    for block in blocks
                ]
                db.add(
                    BotDecision(
                        user_id=user_id,
                        bot_config_id=int(config.id),
                        bot_run_id=int(run.id) if run is not None and run.id is not None else None,
                        account_id=int(config.account_id),
                        contract_id=execution_contract_id,
                        symbol=execution_symbol,
                        decision_type="risk_reject",
                        action=signal.action,
                        reason="; ".join(block.message for block in blocks),
                        candle_timestamp=actionable_candle_timestamp or signal.candle_timestamp,
                        price=signal.price,
                        quantity=_finite_optional_float(decision.quantity),
                        correlation_id=correlation_id,
                        idempotency_key=idempotency_key,
                        raw_payload={
                            "risk_blocks": [block.__dict__ for block in blocks],
                            "signal_decision_id": int(decision.id),
                            "signal_order_plan": (
                                dict(decision.raw_payload)
                                if isinstance(decision.raw_payload, dict)
                                else decision.raw_payload
                            ),
                        },
                    )
                )
                evaluation_status = "risk_blocked"
                if run is not None and not _only_transient_live_blocks(blocks):
                    transition_bot_run(run, "blocked", reason="risk_gate_blocked_order")
                    config.enabled = False
            elif existing_attempt is None:
                order_attempt, raced_attempt = _claim_order_attempt(
                    db,
                    user_id=user_id,
                    config=config,
                    run=run,
                    decision=decision,
                    contract_id=execution_contract_id,
                    action=signal.action,
                    order_size=signal_order_size,
                    execution_mode=execution_mode,
                    correlation_id=correlation_id,
                    idempotency_key=idempotency_key,
                )
                if raced_attempt is not None:
                    duplicate_of_order_attempt_id = int(raced_attempt.id)
                    _mark_duplicate_decision(
                        decision,
                        existing_attempt=raced_attempt,
                        idempotency_key=idempotency_key,
                    )
                    evaluation_status = "duplicate_skipped"
                elif order_attempt is not None and resolved_dry_run:
                    order_attempt.status = "dry_run"
                    order_attempt.raw_response = {"dry_run": True, "message": "Order not sent to ProjectX."}
                    evaluation_status = "dry_run_attempt"
                elif order_attempt is not None:
                    # Persist the audit row before any possible external order submission.
                    order_attempt_id = int(order_attempt.id)
                    run_id = int(run.id) if run is not None else None
                    db.commit()
                    config = _require_bot_config(
                        db,
                        user_id=user_id,
                        bot_config_id=int(config.id),
                        lock_for_update=True,
                    )
                    # Manual evaluations retain the account-row serialization used
                    # by the request path.  A worker evaluation must leave the row
                    # unlocked during remote preflight so a streaming disconnect
                    # can invalidate its cached account classification.  The worker
                    # acquires and refreshes this row only at the final mutation
                    # boundary, where its deployment lease supplies serialization.
                    resolved_account = _require_owned_account(
                        db,
                        user_id=user_id,
                        account_id=int(config.account_id),
                        lock_for_update=False,
                        refresh_from_database=True,
                    )
                    order_attempt = _require_order_attempt(
                        db,
                        user_id=user_id,
                        bot_config_id=int(config.id),
                        order_attempt_id=order_attempt_id,
                    )
                    run = (
                        _find_bot_run(
                            db,
                            user_id=user_id,
                            bot_config_id=int(config.id),
                            bot_run_id=run_id,
                            lock_for_update=True,
                        )
                        if run_id is not None
                        else None
                    )
                    execution_snapshot_changed = (
                        _bot_config_evaluation_snapshot(config) != config_snapshot
                        or _account_execution_snapshot(resolved_account) != account_snapshot
                    )
                    if (
                        execution_snapshot_changed
                        or not bool(config.enabled)
                        or (run_id is not None and (run is None or run.status != "running"))
                    ):
                        order_attempt.status = "blocked"
                        order_attempt.rejection_reason = (
                            "Bot configuration or account changed before provider routing."
                            if execution_snapshot_changed
                            else "Bot execution state changed before provider routing."
                        )
                        state_block = RiskBlock(
                            code="execution_state_changed",
                            message=order_attempt.rejection_reason,
                            severity="critical",
                        )
                        risk_events = [
                            _create_risk_event(
                                db,
                                user_id=user_id,
                                config=config,
                                run=run,
                                block=state_block,
                                correlation_id=correlation_id,
                            )
                        ]
                        evaluation_status = "risk_blocked"
                    else:
                        preflight_started_at = monotonic()
                        mutation_fence = _ProviderMutationFence(
                            db=db,
                            token=worker_lease_token,
                            user_id=user_id,
                            account_id=int(config.account_id),
                            preflight_deadline=preflight_started_at + _LIVE_PREFLIGHT_MAX_DURATION_SECONDS,
                        )
                        dispatch = _DispatchAuthority()
                        final_blocks = evaluate_risk_gates(
                            db,
                            dispatch=dispatch,
                            user_id=user_id,
                            config=config,
                            account=resolved_account,
                            latest_candle=latest_candle,
                            contract_id=execution_contract_id,
                            symbol=execution_symbol,
                            action=signal.action,
                            requested_order_size=signal_order_size,
                            current_position_qty=current_position_qty,
                            target_position_qty=target_position_qty,
                            dry_run=resolved_dry_run,
                            confirm_live_order_routing=confirm_live_order_routing,
                            client=client,
                            ignore_order_attempt_id=order_attempt_id,
                            order_attempt=order_attempt,
                            decision=decision,
                            instrument_spec=instrument_spec,
                        )
                        if monotonic() - preflight_started_at > _LIVE_PREFLIGHT_MAX_DURATION_SECONDS:
                            final_blocks.append(
                                RiskBlock(
                                    code="live_preflight_unavailable",
                                    message="Provider reconciliation exceeded the 15-second freshness budget; no order was routed.",
                                    severity="critical",
                                )
                            )
                        broker_flatten_completed = False
                        if (
                            order_attempt is not None
                            and len(final_blocks) == 1
                            and final_blocks[0].code
                            in {"working_orders_require_cancel_for_exit", "verified_flatten_required"}
                        ):
                            try:
                                flatten_block = _execute_verified_reduce_only_flatten(
                                    client=client,
                                    authority=dispatch.close,
                                    account_id=int(config.account_id),
                                    contract_id=execution_contract_id,
                                    order_attempt=order_attempt,
                                    before_provider_mutation=(
                                        mutation_fence.require
                                        if mutation_fence is not None
                                        else None
                                    ),
                                )
                                if flatten_block is None:
                                    final_blocks = []
                                    broker_flatten_completed = True
                                else:
                                    final_blocks = [flatten_block]
                            except _ProviderMutationBlocked as exc:
                                final_blocks = [exc.block]
                        if not final_blocks and not broker_flatten_completed:
                            try:
                                # No provider call may occur between this check and
                                # Order/place.  The lease and freshly-read account
                                # rows remain locked until the caller commits the
                                # provider outcome and audit writeback.
                                mutation_fence.require(entry=dispatch.entry)
                                _submit_order_attempt(client=client, order_attempt=order_attempt, decision=decision,
                                                      approval=dispatch.entry)
                            except _ProviderMutationBlocked as exc:
                                final_blocks = [exc.block]
                        if final_blocks:
                            if order_attempt.status != "submission_unknown":
                                order_attempt.status = "blocked"
                                order_attempt.rejection_reason = "; ".join(
                                    block.message for block in final_blocks
                                )
                            risk_events = [
                                _create_risk_event(
                                    db,
                                    user_id=user_id,
                                    config=config,
                                    run=run,
                                    block=block,
                                    correlation_id=correlation_id,
                                    decision=decision,
                                    order_attempt=order_attempt,
                                )
                                for block in final_blocks
                            ]
                            evaluation_status = "risk_blocked"
                            if not _only_transient_live_blocks(final_blocks):
                                config.enabled = False
                            if (
                                run is not None
                                and run.status == "running"
                                and not _only_transient_live_blocks(final_blocks)
                            ):
                                transition_bot_run(
                                    run,
                                    "blocked",
                                    reason="final_live_preflight_blocked_order",
                                )
                        else:
                            # Config, refreshed account, and worker lease locks are
                            # held through the provider call and audit writeback.
                            if order_attempt.status == "submitted":
                                evaluation_status = "submitted"
                                from .topbot_instrument_pause import clear_pause
                                clear_pause(run)
                            else:
                                evaluation_status = "error"
                                from .topbot_instrument_pause import pause_after_rejection
                                paused = bool(
                                    run is not None and run.status == "running" and config.enabled
                                    and worker_lease_token is not None and not resolved_dry_run
                                    and str(config.strategy_type) == "topbot_adaptive"
                                    and dom_selected(config.strategy_params)
                                    and pause_after_rejection(run, order_attempt, now=datetime.now(timezone.utc))
                                )
                                if not paused:
                                    config.enabled = False
                                if run is not None and run.status == "running" and not paused:
                                    stop_reason = (
                                        "provider_order_submission_unknown"
                                        if order_attempt.status == "submission_unknown"
                                        else "provider_order_submission_failed"
                                    )
                                    transition_bot_run(
                                        run,
                                        "error",
                                        reason=stop_reason,
                                        error=order_attempt.rejection_reason or "Provider order submission failed.",
                                    )
                db.flush()

    with stage("decision_flush"):
        if run is not None and run.status == "running":
            touch_bot_run(run, candle_timestamp=actionable_candle_timestamp)
            state = dict(run.raw_state) if isinstance(run.raw_state, dict) else {}
            state["phase"] = "instrument_wait" if state.get("instrument_pause") else "idle"
            state["last_evaluation_status"] = evaluation_status
            run.raw_state = state
        db.flush()
        decision.raw_payload = {**(decision.raw_payload or {}), "execution_mode": execution_mode,
                                "routing_status": evaluation_status,
                                "decision_interval_seconds": _market_candle_interval(unit=str(config.timeframe_unit), unit_number=int(config.timeframe_unit_number)).total_seconds()}
        log_bot_event(
            logger,
            "bot_evaluation_completed",
            user_id=user_id,
            bot_config_id=int(config.id),
            bot_run_id=int(run.id) if run is not None else None,
            account_id=int(config.account_id),
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            execution_mode=execution_mode,
            action=signal.action,
            evaluation_status=evaluation_status,
            order_attempt_id=int(order_attempt.id) if order_attempt is not None else None,
            duplicate_of_order_attempt_id=duplicate_of_order_attempt_id,
            decision_id=int(decision.id),
            strategy_type=config.strategy_type,
            contract_id=execution_contract_id,
            symbol=execution_symbol,
            candle_timestamp=decision.candle_timestamp,
            candle_close_timestamp=_market_candle_close_timestamp(latest_candle) if latest_candle is not None else None,
            candle_age_seconds=(datetime.now(timezone.utc) - _market_candle_close_timestamp(latest_candle)).total_seconds() if latest_candle is not None else None,
            candle_count=len(candles),
            price=signal.price,
            quantity=decision.quantity,
            reason=signal.reason,
            risk_codes=[risk.code for risk in risk_events],
            order_status=order_attempt.status if order_attempt is not None else None,
            provider_order_id=order_attempt.provider_order_id if order_attempt is not None else None,
            persistence="pending_commit",
        )
    with stage("explanations"):
        try:
            from .bot_decision_explanation import build_bot_decision_explanation
            analysis["bot_decision"] = build_bot_decision_explanation(
                config=config, signal=signal, decision=decision, status=evaluation_status,
                risk_events=risk_events, dry_run=resolved_dry_run, analysis=analysis,
                latest_candle=latest_candle, evaluated_at=datetime.now(timezone.utc), order_attempt=order_attempt,
            )
            if str(config.strategy_type) == "topbot_adaptive" and (
                resolved_dry_run or isinstance(signal.raw_payload.get("probabilistic_research"), dict)
            ):
                from .probabilistic_shadow import explain_shadow
                recorded_forecast = signal.raw_payload.get("probabilistic_research")
                analysis["bot_decision"]["probabilistic_research"] = dict(recorded_forecast) if isinstance(recorded_forecast, dict) else explain_shadow(
                    candles=candles, owner=user_id, contract_id=str(config.contract_id),
                    as_of=datetime.now(timezone.utc),
                )
                from .depth_shadow import explain_depth
                analysis["bot_decision"]["probabilistic_research"]["depth"] = explain_depth(
                    candles=candles, owner=user_id, contract_id=str(config.contract_id), as_of=datetime.now(timezone.utc),
                )
        except Exception:
            analysis.setdefault("bot_decision", {
                "status": evaluation_status, "action": str(decision.action), "execution_mode": execution_mode,
                "strategy_action": str(signal.action),
                "strategy": {"name": str(config.strategy_type).replace("_", " ").title(), "revision": None},
                "contract_id": str(decision.contract_id), "evaluated_at": datetime.now(timezone.utc).isoformat(),
                "candle_timestamp": _as_utc(decision.candle_timestamp).isoformat() if decision.candle_timestamp else None,
                "candle_close_timestamp": _market_candle_close_timestamp(latest_candle).isoformat() if latest_candle is not None else None,
                "summary": f"Recorded outcome: {evaluation_status.replace('_', ' ')}. {decision.reason}",
                "strategy_reason": signal.reason, "checks": [],
                "limits": {"max_contracts": float(config.max_contracts), "max_open_position": float(config.max_open_position),
                           "max_daily_loss": float(config.max_daily_loss), "max_trades_per_day": int(config.max_trades_per_day),
                           "delivery_grace_seconds": int(config.max_data_staleness_seconds)},
                "basis": "Detailed explanation unavailable; the recorded strategy and routing outcome remain authoritative.",
            })
        if mathematical:
            analysis.setdefault('bot_decision', {}).update(
                simulation_eligibility=signal.raw_payload.get('simulation_eligibility'),
                broker_readiness=signal.raw_payload.get('broker_readiness'))
        try:
            from .decision_research import stage_routing_disposition
            stage_routing_disposition(db, decision=decision, evaluation_status=evaluation_status,
                                      order_attempt=order_attempt, risk_events=risk_events,
                                      explanation=analysis["bot_decision"])
        except Exception:
            pass
    return EvaluationResult(
        status=evaluation_status,
        correlation_id=correlation_id,
        idempotency_key=idempotency_key,
        duplicate_of_order_attempt_id=duplicate_of_order_attempt_id,
        config=config,
        run=run,
        decision=decision,
        order_attempt=order_attempt,
        risk_events=risk_events,
        analysis=analysis,
        candles=candles,
    )


def _only_transient_live_blocks(blocks: list[RiskBlock]) -> bool:
    return bool(blocks) and all(block.code in _TRANSIENT_LIVE_RISK_CODES for block in blocks)


def stop_latest_bot_run(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    reason: str = "manual_stop",
) -> BotRun:
    config = _require_bot_config(db, user_id=user_id, bot_config_id=bot_config_id, lock_for_update=True)
    config.enabled = False
    config.updated_at = datetime.now(timezone.utc)
    run = (
        db.query(BotRun)
        .filter(BotRun.user_id == user_id)
        .filter(BotRun.bot_config_id == bot_config_id)
        .filter(BotRun.status == "running")
        .order_by(BotRun.started_at.desc(), BotRun.id.desc())
        .first()
    )
    if run is None:
        run = (
            db.query(BotRun)
            .filter(BotRun.user_id == user_id)
            .filter(BotRun.bot_config_id == bot_config_id)
            .order_by(BotRun.started_at.desc(), BotRun.id.desc())
            .first()
        )
        if run is None:
            now = datetime.now(timezone.utc)
            run = BotRun(
                user_id=user_id,
                bot_config_id=bot_config_id,
                account_id=int(config.account_id),
                status="stopped",
                dry_run=True,
                started_at=now,
                stopped_at=now,
                stop_reason=reason,
            )
            db.add(run)
            db.flush()
    else:
        transition_bot_run(run, "stopped", reason=reason)

    db.add(
        BotDecision(
            user_id=user_id,
            bot_config_id=bot_config_id,
            bot_run_id=int(run.id) if run.id is not None else None,
            account_id=int(config.account_id),
            contract_id=str(config.contract_id),
            symbol=config.symbol,
            decision_type="lifecycle",
            action="STOP",
            reason=reason,
        )
    )
    db.flush()
    if str(config.strategy_type) == "topbot_adaptive":
        from .topbot_audit import record
        try:
            record(user_id, config.account_id, "stop_requested", run_id=run.id, config_id=config.id,
                   reason=reason, persistence="Cloud lifecycle record pending commit")
        except Exception:
            # A logging fault must never undo the user's stop. The cloud
            # lifecycle decision above remains the durable fallback.
            logger.critical("topbot_stop_audit_write_failed", extra={"bot_run_id": run.id})
    return run


def emergency_flatten_account(
    db: Session,
    *,
    user_id: str,
    account_id: int,
    client: ProjectXClient | None = None,
    client_factory: Callable[[], ProjectXClient] | None = None,
    confirm_broker_flatten: bool,
    reason: str = "manual_emergency_flatten",
) -> AccountEmergencyFlattenResult:
    """Disable all account automation, then request and verify broker flatness.

    This kill switch is keyed only by the authenticated user's owned ProjectX
    account.  It therefore remains available without a bot configuration.  A
    pending account audit and every local stop are committed before provider
    client construction or mutation; a provider outage cannot roll automation
    back into an enabled state or erase the attempt.
    """

    if confirm_broker_flatten is not True:
        raise ValueError("emergency_flatten_requires_explicit_confirmation")
    if int(account_id) <= 0:
        raise ValueError("account_id must be a positive integer")

    # Briefly lock the account as the shared final-mutation fence, then commit
    # the pending intent.  Automatic execution takes this same Account -> latch
    # order only at its final mutation boundary, so either its provider call
    # linearizes first or it observes this kill intent; long preflight work does
    # not delay the emergency latch.
    try:
        account = _require_owned_account(
            db,
            user_id=user_id,
            account_id=int(account_id),
            lock_for_update=True,
            refresh_from_database=True,
        )
    except SQLAlchemyError as exc:
        db.rollback()
        raise EmergencyIntentUnavailable("Account lock unavailable. Emergency stop was not recorded.") from exc
    if account.trade_data_source != TRADE_DATA_SOURCE_PROJECTX:
        raise ValueError("csv_import_accounts_cannot_be_emergency_flattened")

    intent_at = datetime.now(timezone.utc)
    correlation_id = new_correlation_id()
    lease_owner_id = correlation_id
    account_bot_config_ids: list[int] = []
    disabled_account_config_ids: list[int] = []
    stopped_account_run_ids: list[int] = []

    def pending_is_fresh(pending_action: AccountEmergencyAction) -> bool:
        return bool(
            pending_action.lease_expires_at is not None
            and _as_utc(pending_action.lease_expires_at) > datetime.now(timezone.utc)
        )

    def duplicate_result(
        pending_action: AccountEmergencyAction,
    ) -> AccountEmergencyFlattenResult:
        pending_action_id = int(pending_action.id)
        pending_lease_expires_at = (
            _as_utc(pending_action.lease_expires_at).isoformat()
            if pending_action.lease_expires_at is not None
            else None
        )
        existing_audit = (
            dict(pending_action.result_payload)
            if isinstance(pending_action.result_payload, dict)
            else (
                dict(pending_action.request_payload)
                if isinstance(pending_action.request_payload, dict)
                else {}
            )
        )
        # Release the action-row lock before taking execution locks.  A
        # duplicate sends no broker request, but it still reasserts every local
        # stop so a crash between the first request's intent and cleanup cannot
        # leave the UI/runtime appearing armed during the fresh-lease window.
        db.commit()
        duplicate_configs = (
            db.query(BotConfig)
            .filter(BotConfig.user_id == user_id)
            .filter(BotConfig.account_id == int(account_id))
            .order_by(BotConfig.id.asc())
            .with_for_update()
            .all()
        )
        duplicate_account = _require_owned_account(
            db,
            user_id=user_id,
            account_id=int(account_id),
            lock_for_update=True,
            refresh_from_database=True,
        )
        if duplicate_account.trade_data_source != TRADE_DATA_SOURCE_PROJECTX:
            raise ValueError("csv_import_accounts_cannot_be_emergency_flattened")
        duplicate_stopped_at = datetime.now(timezone.utc)
        duplicate_disabled_config_ids: list[int] = []
        for duplicate_config in duplicate_configs:
            if bool(duplicate_config.enabled):
                duplicate_disabled_config_ids.append(int(duplicate_config.id))
            duplicate_config.enabled = False
            duplicate_config.updated_at = duplicate_stopped_at
        duplicate_runs = (
            db.query(BotRun)
            .filter(BotRun.user_id == user_id)
            .filter(BotRun.account_id == int(account_id))
            .filter(BotRun.status == "running")
            .order_by(BotRun.id.asc())
            .with_for_update()
            .all()
        )
        duplicate_stopped_run_ids: list[int] = []
        for duplicate_run in duplicate_runs:
            transition_bot_run(
                duplicate_run,
                "stopped",
                reason=f"{reason}_account_wide_duplicate",
            )
            duplicate_stopped_run_ids.append(int(duplicate_run.id))
        db.commit()

        block = RiskBlock(
            code="account_emergency_flatten_in_progress",
            message=(
                "An account-wide emergency flatten is already in progress; "
                "no duplicate broker mutations were sent."
            ),
            severity="critical",
        )
        existing_audit.update(
            {
                "audit_id": pending_action_id,
                "confirmed_flat": False,
                "scope": "entire_account",
                "status": "unconfirmed",
                "risk_block": block.__dict__,
                "duplicate_request_suppressed": True,
                "lease_expires_at": pending_lease_expires_at,
                "disabled_account_config_ids": duplicate_disabled_config_ids,
                "stopped_account_run_ids": duplicate_stopped_run_ids,
            }
        )
        return AccountEmergencyFlattenResult(
            account_id=int(account_id),
            audit_id=pending_action_id,
            confirmed_flat=False,
            status="unconfirmed",
            risk_block=block,
            audit=existing_audit,
            disabled_bot_config_ids=tuple(duplicate_disabled_config_ids),
            stopped_bot_run_ids=tuple(duplicate_stopped_run_ids),
        )

    def request_for_action(
        pending_action: AccountEmergencyAction | None,
    ) -> tuple[dict[str, Any], int, bool]:
        recovered = pending_action is not None
        attempt_number = 1
        previous_correlation_id: str | None = None
        original_correlation_id: str | None = None
        previous_lease_expires_at: str | None = None
        if pending_action is not None:
            prior_request = (
                dict(pending_action.request_payload)
                if isinstance(pending_action.request_payload, dict)
                else {}
            )
            attempt_number = max(1, int(pending_action.attempt_count or 1)) + 1
            previous_correlation_id = _normalized_optional_text(
                prior_request.get("correlationId")
            )
            original_correlation_id = _normalized_optional_text(
                prior_request.get("originalCorrelationId")
            ) or previous_correlation_id
            if pending_action.lease_expires_at is not None:
                previous_lease_expires_at = _as_utc(
                    pending_action.lease_expires_at
                ).isoformat()

        request: dict[str, Any] = {
            "accountId": int(account_id),
            "scope": "entire_account",
            "providerAction": "close_then_reconcile_by_delivery",
            "explicitConfirmation": True,
            "correlationId": correlation_id,
            "attemptNumber": attempt_number,
            "phase": "intent_committed",
            "accountBotConfigIds": [],
            "disabledAccountConfigIds": [],
            "stoppedAccountRunIds": [],
        }
        if recovered:
            previous = pending_action.result_payload or {}
            request.update(
                {
                    "priorCloseAttempts": previous.get("close_attempts", prior_request.get("priorCloseAttempts", [])),
                    "priorCancelAttempts": previous.get("cancel_attempts", prior_request.get("priorCancelAttempts", [])),
                    "previousPhase": previous.get("phase", prior_request.get("phase")),
                    "recoveredStalePending": True,
                    "recoveryClaimedAt": intent_at.isoformat(),
                    "previousCorrelationId": previous_correlation_id,
                    "originalCorrelationId": original_correlation_id,
                    "previousLeaseExpiresAt": previous_lease_expires_at,
                }
            )
        return request, attempt_number, recovered

    existing_pending_action = (
        db.query(AccountEmergencyAction)
        .filter(AccountEmergencyAction.user_id == user_id)
        .filter(AccountEmergencyAction.account_id == int(account_id))
        .filter(AccountEmergencyAction.status == "pending")
        .order_by(AccountEmergencyAction.id.desc())
        .with_for_update()
        .first()
    )
    if existing_pending_action is not None and pending_is_fresh(existing_pending_action):
        return duplicate_result(existing_pending_action)

    raw_request, attempt_count, recovered_stale_pending = request_for_action(
        existing_pending_action
    )
    if existing_pending_action is None:
        action = AccountEmergencyAction(
            user_id=user_id,
            account_id=int(account_id),
            provider="projectx",
            status="pending",
            confirmed_flat=False,
            reason=reason,
            lease_owner_id=lease_owner_id,
            lease_expires_at=intent_at + _ACCOUNT_EMERGENCY_ACTION_LEASE_DURATION,
            attempt_count=attempt_count,
            request_payload=dict(raw_request),
        )
        try:
            # The partial unique pending-action index arbitrates two requests
            # that both observed no action without locking the account row.
            with db.begin_nested():
                db.add(action)
                db.flush()
        except IntegrityError:
            existing_pending_action = (
                db.query(AccountEmergencyAction)
                .filter(AccountEmergencyAction.user_id == user_id)
                .filter(AccountEmergencyAction.account_id == int(account_id))
                .filter(AccountEmergencyAction.status == "pending")
                .order_by(AccountEmergencyAction.id.desc())
                .with_for_update()
                .first()
            )
            if existing_pending_action is None:
                raise
            if pending_is_fresh(existing_pending_action):
                return duplicate_result(existing_pending_action)
            raw_request, attempt_count, recovered_stale_pending = request_for_action(
                existing_pending_action
            )
            action = existing_pending_action
    else:
        action = existing_pending_action

    if existing_pending_action is not None:
        # Reclaim the expired audit under its row lock.  Subsequent broker work
        # begins from new authoritative reads, never from historical mutations.
        action.lease_owner_id = lease_owner_id
        action.lease_expires_at = intent_at + _ACCOUNT_EMERGENCY_ACTION_LEASE_DURATION
        action.attempt_count = attempt_count
        action.request_payload = dict(raw_request)
        action.result_payload = None
        action.updated_at = intent_at
    db.flush()
    audit_id = int(action.id)

    # Primary safety boundary: the kill intent is visible before waiting for
    # any lock held by live evaluation/submission code.
    db.commit()

    def renew_action_lease() -> None:
        progress_at = datetime.now(timezone.utc)
        owned_action = (
            db.query(AccountEmergencyAction)
            .filter(AccountEmergencyAction.id == audit_id)
            .filter(AccountEmergencyAction.user_id == user_id)
            .filter(AccountEmergencyAction.account_id == int(account_id))
            .filter(AccountEmergencyAction.status == "pending")
            .filter(AccountEmergencyAction.lease_owner_id == lease_owner_id)
            .filter(AccountEmergencyAction.lease_expires_at > progress_at)
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
        if owned_action is None:
            db.rollback()
            raise _AccountEmergencyActionOwnershipLost(
                "account_emergency_action_ownership_lost"
            )
        owned_action.lease_expires_at = (
            progress_at + _ACCOUNT_EMERGENCY_ACTION_LEASE_DURATION
        )
        owned_action.updated_at = progress_at
        if attempt.raw_response is not None:
            owned_action.result_payload = deepcopy(attempt.raw_response)
        # Keep the progress lease crash-safe.  There are no broker mutations in
        # this transaction, and the account remains latched by its pending row.
        db.commit()

    def ownership_lost_result() -> AccountEmergencyFlattenResult:
        db.rollback()
        lost_block = RiskBlock(
            code="account_emergency_flatten_ownership_lost",
            message=(
                "Automation remains stopped, but this request lost ownership of "
                "the account emergency action to a recovery request."
            ),
            severity="critical",
        )
        lost_audit = {
            "audit_id": audit_id,
            "account_id": int(account_id),
            "scope": "entire_account",
            "confirmed_flat": False,
            "status": "unconfirmed",
            "risk_block": lost_block.__dict__,
            "correlation_id": correlation_id,
            "ownership_lost": True,
            "disabled_account_config_ids": disabled_account_config_ids,
            "stopped_account_run_ids": stopped_account_run_ids,
        }
        return AccountEmergencyFlattenResult(
            account_id=int(account_id),
            audit_id=audit_id,
            confirmed_flat=False,
            status="unconfirmed",
            risk_block=lost_block,
            audit=lost_audit,
            disabled_bot_config_ids=tuple(disabled_account_config_ids),
            stopped_bot_run_ids=tuple(stopped_account_run_ids),
        )

    # Now acquire locks in the same config/account/action order as execution,
    # revalidate ownership/source, and durably stop local automation before any
    # emergency provider read or mutation.
    try:
        account_configs = (
            db.query(BotConfig)
            .filter(BotConfig.user_id == user_id)
            .filter(BotConfig.account_id == int(account_id))
            .order_by(BotConfig.id.asc())
            .with_for_update()
            .all()
        )
        account = _require_owned_account(
            db,
            user_id=user_id,
            account_id=int(account_id),
            lock_for_update=True,
            refresh_from_database=True,
        )
        if account.trade_data_source != TRADE_DATA_SOURCE_PROJECTX:
            raise ValueError("csv_import_accounts_cannot_be_emergency_flattened")
        owned_action = (
            db.query(AccountEmergencyAction)
            .filter(AccountEmergencyAction.id == audit_id)
            .filter(AccountEmergencyAction.user_id == user_id)
            .filter(AccountEmergencyAction.account_id == int(account_id))
            .filter(AccountEmergencyAction.status == "pending")
            .filter(AccountEmergencyAction.lease_owner_id == lease_owner_id)
            .with_for_update()
            .one_or_none()
        )
        if owned_action is None:
            return ownership_lost_result()

        stopped_at = datetime.now(timezone.utc)
        account_bot_config_ids.extend(int(row.id) for row in account_configs)
        for account_config in account_configs:
            if bool(account_config.enabled):
                disabled_account_config_ids.append(int(account_config.id))
            account_config.enabled = False
            account_config.updated_at = stopped_at
        raced_account_runs = (
            db.query(BotRun)
            .filter(BotRun.user_id == user_id)
            .filter(BotRun.account_id == int(account_id))
            .filter(BotRun.status == "running")
            .order_by(BotRun.id.asc())
            .with_for_update()
            .all()
        )
        for raced_run in raced_account_runs:
            transition_bot_run(
                raced_run,
                "stopped",
                reason=f"{reason}_account_wide",
            )
            stopped_account_run_ids.append(int(raced_run.id))

        raw_request.update(
            {
                "phase": "local_stops_committed",
                "accountBotConfigIds": account_bot_config_ids,
                "disabledAccountConfigIds": disabled_account_config_ids,
                "stoppedAccountRunIds": stopped_account_run_ids,
            }
        )
        attempt = _BrokerActionAuditAttempt(raw_request=raw_request)
        owned_action.request_payload = dict(raw_request)
        owned_action.lease_expires_at = stopped_at + _ACCOUNT_EMERGENCY_ACTION_LEASE_DURATION
        owned_action.updated_at = stopped_at
        # Secondary safety boundary: local stops and complete request audit precede
        # client construction and all emergency provider operations.
        db.commit()

    except SQLAlchemyError:
        # No provider call is possible before this boundary. Keep the durable
        # latch, but allow immediate takeover only under this exact owner.
        db.rollback()
        blocked = (db.query(AccountEmergencyAction).filter_by(id=audit_id, user_id=user_id,
                   account_id=account_id, status="pending", lease_owner_id=lease_owner_id)
                   .with_for_update().one_or_none())
        if blocked is None:
            return ownership_lost_result()
        block = RiskBlock(code="emergency_local_stop_blocked", severity="critical",
                          message="Emergency intent recorded. Local stops are unverified. No broker request sent.")
        evidence = {"phase": "local_stop_blocked", "confirmed_flat": False,
                    "scope": "entire_account", "risk_block": block.__dict__}
        blocked.result_payload = evidence
        blocked.lease_expires_at = datetime.now(timezone.utc)
        db.commit()
        return AccountEmergencyFlattenResult(account_id, audit_id, False, "unconfirmed", block, evidence, (), ())

    block: RiskBlock | None = None
    try:
        renew_action_lease()
        resolved_client = client if client is not None else (
            client_factory() if client_factory is not None else None
        )
        if resolved_client is None:
            raise RuntimeError("ProjectX client is unavailable for the emergency account flatten.")
        # A slow credential/client factory must not resume provider mutation
        # after another request has reclaimed its expired action.
        renew_action_lease()
    except _AccountEmergencyActionOwnershipLost:
        return ownership_lost_result()
    except Exception as exc:
        db.rollback()
        safe_error = sanitize_error(exc, max_length=180)
        attempt.status = "submission_unknown"
        attempt.rejection_reason = safe_error
        attempt.raw_response = {
            "broker_action": "close_then_reconcile_by_delivery",
            "scope": "entire_account",
            "account_id": int(account_id),
            "client_error": safe_error,
        }
        block = RiskBlock(
            code="emergency_broker_client_unavailable",
            message=(
                "Automation was stopped, but the broker client was unavailable; "
                "the entire account could not be verified flat."
            ),
            severity="critical",
        )
    else:
        try:
            block = _execute_verified_account_flatten(
                client=resolved_client,
                account_id=int(account_id),
                order_attempt=attempt,
                progress_heartbeat=renew_action_lease,
            )
        except _AccountEmergencyActionOwnershipLost:
            return ownership_lost_result()
    confirmed_flat = block is None and attempt.status == "submitted"
    audit = (
        dict(attempt.raw_response)
        if isinstance(attempt.raw_response, dict)
        else {"raw_response": attempt.raw_response}
    )
    audit.update(
        {
            "confirmed_flat": confirmed_flat,
            "scope": "entire_account",
            "status": "confirmed_account_flat" if confirmed_flat else "unconfirmed",
            "risk_block": block.__dict__ if block is not None else None,
            "audit_id": audit_id,
            "correlation_id": correlation_id,
            "account_bot_config_ids": account_bot_config_ids,
            "disabled_account_config_ids": disabled_account_config_ids,
            "stopped_account_run_ids": stopped_account_run_ids,
            "recovered_stale_pending": recovered_stale_pending,
            "attempt_count": attempt_count,
        }
    )

    # Lock obligations before the latch, in worker order. Retire management
    # in the same commit that releases the latch after account-wide flatness.
    if confirmed_flat:
        from .topbot_time_exit import pending_exits
        exits = (pending_exits(db).filter_by(user_id=user_id, account_id=account_id)
                 .order_by(BotOrderAttempt.id).populate_existing().with_for_update().all())

    # Only the current lease owner may terminalize the shared audit.  This lock
    # also prevents a stale-takeover request from racing the final audit write.
    action = (
        db.query(AccountEmergencyAction)
        .filter(AccountEmergencyAction.id == audit_id)
        .filter(AccountEmergencyAction.user_id == user_id)
        .filter(AccountEmergencyAction.account_id == int(account_id))
        .filter(AccountEmergencyAction.status == "pending")
        .filter(AccountEmergencyAction.lease_owner_id == lease_owner_id)
        .filter(AccountEmergencyAction.lease_expires_at > datetime.now(timezone.utc))
        .with_for_update()
        .one_or_none()
    )
    if action is None:
        return ownership_lost_result()

    if confirmed_flat:
        recovered_attempts = (
            db.query(BotOrderAttempt)
            .filter(BotOrderAttempt.user_id == user_id)
            .filter(BotOrderAttempt.account_id == int(account_id))
            .filter(BotOrderAttempt.execution_mode == "live")
            .filter(BotOrderAttempt.status.in_(["pending", "submission_unknown"]))
            .with_for_update()
            .all()
        )
        recovered_at = datetime.now(timezone.utc)
        for entry in exits:
            plan = dict(entry.raw_request["timeExit"])
            if plan["status"] != "pending":
                continue
            if entry.status in {"pending", "submission_unknown"}:
                plan.update(status="review", last_error="Emergency flat verified. Original submission is unknown.")
            elif entry.status in {"submitted", "cancelled"}:
                plan.update(status="accounting" if isinstance(plan.get("runner"), dict) else "complete",
                            outcome="verified_flat", completed_at=recovered_at.isoformat(), remaining=0,
                            emergency_audit_id=audit_id)
                plan.pop("last_error", None)
                plan.pop("retry_at", None)
            entry.raw_request = {**entry.raw_request, "timeExit": plan}
        for recovered_attempt in recovered_attempts:
            prior_response = (
                dict(recovered_attempt.raw_response)
                if isinstance(recovered_attempt.raw_response, dict)
                else {"prior_raw_response": recovered_attempt.raw_response}
            )
            prior_response["emergency_flatten_resolution"] = {
                "scope": "entire_account",
                "verified_account_flat": True,
                "resolved_at": recovered_at.isoformat(),
                "account_emergency_action_id": audit_id,
            }
            recovered_attempt.status = "error"
            recovered_attempt.rejection_reason = (
                "Resolved by a verified account-wide emergency flatten; this attempt must not be retried."
            )
            recovered_attempt.raw_response = prior_response
            recovered_attempt.updated_at = recovered_at
        audit["resolved_unresolved_live_attempt_ids"] = [
            int(row.id) for row in recovered_attempts
        ]

    action.status = "confirmed_account_flat" if confirmed_flat else "unconfirmed"
    action.confirmed_flat = confirmed_flat
    action.risk_code = block.code if block is not None else None
    action.risk_message = block.message if block is not None else None
    action.risk_severity = block.severity if block is not None else None
    action.result_payload = audit
    action.completed_at = datetime.now(timezone.utc)
    action.updated_at = action.completed_at
    db.flush()
    # Persist the final provider outcome inside the service as well.  A route or
    # compatibility adapter failure after this point cannot erase the audit.
    db.commit()
    return AccountEmergencyFlattenResult(
        account_id=int(account_id),
        audit_id=audit_id,
        confirmed_flat=confirmed_flat,
        status="confirmed_account_flat" if confirmed_flat else "unconfirmed",
        risk_block=block,
        audit=audit,
        disabled_bot_config_ids=tuple(disabled_account_config_ids),
        stopped_bot_run_ids=tuple(stopped_account_run_ids),
    )


def emergency_flatten_bot_config(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    client: ProjectXClient | None = None,
    client_factory: Callable[[], ProjectXClient] | None = None,
    confirm_broker_flatten: bool,
    reason: str = "manual_emergency_flatten",
) -> EmergencyFlattenResult:
    """Compatibility adapter for the original bot-config emergency endpoint."""

    if confirm_broker_flatten is not True:
        raise ValueError("emergency_flatten_requires_explicit_confirmation")
    config = _require_bot_config(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        lock_for_update=True,
    )
    account_id = int(config.account_id)
    run = stop_latest_bot_run(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        reason=reason,
    )
    run_id = int(run.id)

    result = emergency_flatten_account(
        db,
        user_id=user_id,
        account_id=account_id,
        client=client,
        client_factory=client_factory,
        confirm_broker_flatten=confirm_broker_flatten,
        reason=reason,
    )
    config = _require_bot_config(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        lock_for_update=True,
    )
    run = _find_bot_run(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        bot_run_id=run_id,
        lock_for_update=True,
    )
    if run is None:
        raise RuntimeError("stopped_bot_run_missing_during_emergency_flatten")
    audit = dict(result.audit)
    audit["source_bot_config_id"] = int(bot_config_id)
    audit["source_bot_run_id"] = run_id
    state = dict(run.raw_state) if isinstance(run.raw_state, dict) else {}
    state["emergency_flatten"] = audit
    run.raw_state = state
    db.add(
        BotDecision(
            user_id=user_id,
            bot_config_id=bot_config_id,
            bot_run_id=run_id,
            account_id=account_id,
            contract_id=str(config.contract_id),
            symbol=config.symbol,
            decision_type="lifecycle",
            action="STOP",
            reason=(
                "emergency_flatten_confirmed"
                if result.confirmed_flat
                else "emergency_flatten_unconfirmed"
            ),
            raw_payload=audit,
        )
    )
    db.flush()
    return EmergencyFlattenResult(
        run=run,
        confirmed_flat=result.confirmed_flat,
        status=result.status,
        risk_block=result.risk_block,
        audit=audit,
    )


def get_bot_activity(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    limit: int = 50,
    start: datetime | None = None,
    end: datetime | None = None,
    run_id: int | None = None,
    execution_mode: str | None = None,
    signals_only: bool = False,
) -> dict[str, Any]:
    config = _require_bot_config(db, user_id=user_id, bot_config_id=bot_config_id)
    bounded_limit = max(1, min(int(limit), 2000 if signals_only else 200))
    runs = (
        db.query(BotRun)
        .filter(BotRun.user_id == user_id)
        .filter(BotRun.bot_config_id == bot_config_id)
        .order_by(BotRun.started_at.desc(), BotRun.id.desc())
        .limit(10)
        .all()
    )
    decision_query = (
        db.query(BotDecision)
        .filter(BotDecision.user_id == user_id)
        .filter(BotDecision.bot_config_id == bot_config_id)
    )
    if start is not None:
        decision_query = decision_query.filter(BotDecision.candle_timestamp >= _as_utc(start))
    if end is not None:
        decision_query = decision_query.filter(BotDecision.candle_timestamp <= _as_utc(end))
    if run_id is not None:
        decision_query = decision_query.filter(BotDecision.bot_run_id == run_id)
    if execution_mode is not None:
        decision_query = decision_query.filter(BotDecision.raw_payload["execution_mode"].as_string() == execution_mode)
    if signals_only:
        decision_query = decision_query.filter(BotDecision.decision_type.in_(["signal", "risk_reject"]), BotDecision.action.in_(["BUY", "SELL"]))
    # The activity feed describes recorded decisions. Depth HOLDs have no candle,
    # and actionable depth signals use an episode timestamp, not a candle close.
    order_time = BotDecision.candle_timestamp if signals_only or start is not None or end is not None else BotDecision.created_at
    decisions = decision_query.order_by(order_time.desc(), BotDecision.id.desc()).limit(bounded_limit).all()
    attempt_query = db.query(BotOrderAttempt).filter(
        BotOrderAttempt.user_id == user_id, BotOrderAttempt.bot_config_id == bot_config_id)
    if start is not None:
        attempt_query = attempt_query.filter(BotOrderAttempt.created_at >= _as_utc(start))
    if end is not None:
        attempt_query = attempt_query.filter(BotOrderAttempt.created_at <= _as_utc(end))
    if run_id is not None:
        attempt_query = attempt_query.filter(BotOrderAttempt.bot_run_id == run_id)
    if execution_mode is not None:
        attempt_query = attempt_query.filter(BotOrderAttempt.execution_mode == execution_mode)
    attempts = attempt_query.order_by(BotOrderAttempt.created_at.desc(), BotOrderAttempt.id.desc()).limit(bounded_limit).all()
    # Authoritative fills only. A submitted order is not a fill. Bound this read
    # to the same owner/account and exact order IDs; never infer fills from price.
    by_order = {str(a.provider_order_id): a for a in attempts if a.provider_order_id and a.execution_mode == "live"}
    for attempt in attempts:
        attempt._execution_observations = []
    if by_order:
        fills = db.query(ProjectXTradeEvent).filter(
            ProjectXTradeEvent.user_id == user_id, ProjectXTradeEvent.account_id == config.account_id,
            ProjectXTradeEvent.order_id.in_(by_order), ProjectXTradeEvent.import_batch_id.is_(None),
            _non_voided_trade_event_expr(),
        ).order_by(ProjectXTradeEvent.trade_timestamp.desc()).limit(2000).all()
        for fill in fills:
            attempt = by_order.get(str(fill.order_id))
            if attempt is not None and attempt.contract_id == fill.contract_id and attempt.side == fill.side:
                attempt._execution_observations.append({"kind": "fill", "id": int(fill.id),
                    "timestamp": _as_utc(fill.trade_timestamp).isoformat(), "price": float(fill.price), "size": float(fill.size)})
    risk_events = (
        db.query(BotRiskEvent)
        .filter(BotRiskEvent.user_id == user_id)
        .filter(BotRiskEvent.bot_config_id == bot_config_id)
        .order_by(BotRiskEvent.created_at.desc(), BotRiskEvent.id.desc())
        .limit(min(bounded_limit, 200))
        .all()
    )
    submission_warning = None
    if config.enabled and config.execution_mode == "live" and not signals_only and start is None and end is None:
        unresolved = db.query(BotOrderAttempt.id).filter_by(user_id=user_id, account_id=config.account_id,
            execution_mode="live").filter(BotOrderAttempt.status.in_(("pending", "submission_unknown"))).first()
        if unresolved:
            submission_warning = "New entries are blocked until the pending order submission is reconciled."
        elif _recent_live_submission_count(db, user_id=user_id, account_id=config.account_id):
            submission_warning = "New entries are paused while a recent order submission settles."
    return {
        "config": config,
        "runs": runs,
        "decisions": decisions,
        "order_attempts": attempts,
        "risk_events": risk_events,
        "submission_warning": submission_warning,
    }


@timed_stage("market_acquisition")
def fetch_candles_and_evaluate_strategy(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
) -> tuple[list[ProjectXMarketCandle], SignalResult]:
    from .bot_candle_acquisition import acquire_and_evaluate_strategy

    return acquire_and_evaluate_strategy(
        db,
        user_id=user_id,
        config=config,
        client=client,
    )


def fetch_and_store_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    minimum_lookback_bars: int | None = None,
) -> list[ProjectXMarketCandle]:
    now = datetime.now(timezone.utc)
    target_bars = max(25, int(config.lookback_bars), int(minimum_lookback_bars or 0))
    timeframe_unit = str(config.timeframe_unit)
    timeframe_unit_number = int(config.timeframe_unit_number)
    unit_seconds = _UNIT_SECONDS_BY_NAME[timeframe_unit]
    lookback = timedelta(seconds=unit_seconds * timeframe_unit_number * target_bars * 3)
    if timeframe_unit in {"second", "minute", "hour"}:
        # Wall-clock multiples alone can produce zero bars over weekends and
        # exchange closures. A seven-day floor comfortably covers the latest
        # session while the provider limit still bounds the response size.
        lookback = max(lookback, _EVALUATION_INTRADAY_LOOKBACK_FLOOR)
    start = now - lookback
    return fetch_and_store_market_candles(
        db,
        user_id=user_id,
        client=client,
        contract_id=str(config.contract_id),
        symbol=config.symbol,
        live=False,
        start=start,
        end=now,
        unit=timeframe_unit,
        unit_number=timeframe_unit_number,
        limit=target_bars,
        include_partial_bar=False,
        prefer_current_contract=True,
        preserve_cached_history=True,
    )


def fetch_and_store_vwap_gap_retrace_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_params: dict[str, Any] | None = None,
) -> list[ProjectXMarketCandle]:
    params = _normalize_strategy_params(_STRATEGY_VWAP_GAP_RETRACE, strategy_params)
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=5)
    return fetch_and_store_market_candles(
        db,
        user_id=user_id,
        client=client,
        contract_id=str(config.contract_id),
        symbol=config.symbol,
        live=False,
        start=start,
        end=now,
        unit="minute",
        unit_number=1,
        limit=int(params["bars_to_fetch"]),
        include_partial_bar=False,
        prefer_current_contract=True,
        preserve_cached_history=True,
    )


def fetch_and_store_fvg_sweep_mss_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_params: dict[str, Any] | None = None,
) -> dict[str, list[ProjectXMarketCandle]]:
    transaction_owned = not db.in_transaction()
    _normalize_strategy_params(_STRATEGY_FVG_SWEEP_MSS, strategy_params)
    now = datetime.now(timezone.utc)
    base_unit = str(config.timeframe_unit)
    base_unit_number = int(config.timeframe_unit_number)
    base_seconds = _UNIT_SECONDS_BY_NAME[base_unit] * base_unit_number
    structure_unit, structure_unit_number = _derive_lower_timeframe(base_unit=base_unit, base_unit_number=base_unit_number)
    structure_seconds = _UNIT_SECONDS_BY_NAME[structure_unit] * structure_unit_number
    structure_ratio = max(1, int(round(base_seconds / structure_seconds)))
    fvg_limit = max(25, int(config.lookback_bars))
    structure_limit = min(5000, max(fvg_limit * structure_ratio, fvg_limit + 25))
    contract_id, symbol = resolve_current_market_contract(
        client,
        contract_id=str(config.contract_id),
        symbol=config.symbol,
        live=False,
    )

    candle_sets: dict[str, list[ProjectXMarketCandle]] = {}
    for key, unit, unit_number, limit in (
        ("fvg", base_unit, base_unit_number, fvg_limit),
        ("structure", structure_unit, structure_unit_number, structure_limit),
    ):
        unit_seconds = _UNIT_SECONDS_BY_NAME[unit]
        lookback_seconds = unit_seconds * unit_number * limit * 3
        start = now - timedelta(seconds=max(lookback_seconds, unit_seconds * unit_number * 25))
        bars = client.retrieve_bars(
            contract_id=contract_id,
            live=False,
            start=start,
            end=now,
            unit=_PROJECTX_UNIT_BY_NAME[unit],
            unit_number=unit_number,
            limit=limit,
            include_partial_bar=False,
        )
        candle_sets[key] = _commit_candle_rows_if_owned(
            db,
            store_market_candles(
                db,
                user_id=user_id,
                contract_id=contract_id,
                symbol=symbol,
                live=False,
                unit=unit,
                unit_number=unit_number,
                bars=bars,
            ),
            transaction_owned=transaction_owned,
        )

    return candle_sets


def fetch_and_store_opening_rvol_breakout_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_params: dict[str, Any] | None = None,
) -> list[ProjectXMarketCandle]:
    params = _normalize_strategy_params(_STRATEGY_OPENING_RVOL_BREAKOUT, strategy_params)
    lookback_days = int(params["relative_volume_lookback_days"])
    atr_period = int(params["atr_period"])
    now = datetime.now(timezone.utc)
    calendar_lookback_days = max(lookback_days + 14, 21)
    five_minute_bars_per_day = (24 * 60) // 5
    limit = min(
        20_000,
        max(
            int(config.lookback_bars),
            (calendar_lookback_days + 1) * five_minute_bars_per_day,
            atr_period * 20,
            500,
        ),
    )
    start = now - timedelta(days=calendar_lookback_days)
    return fetch_and_store_market_candles(
        db,
        user_id=user_id,
        client=client,
        contract_id=str(config.contract_id),
        symbol=config.symbol,
        live=False,
        start=start,
        end=now,
        unit="minute",
        unit_number=5,
        limit=limit,
        include_partial_bar=False,
        prefer_current_contract=True,
        preserve_cached_history=True,
    )


def fetch_and_store_relative_strength_benchmark_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_params: dict[str, Any] | None = None,
) -> list[ProjectXMarketCandle]:
    params = _normalize_strategy_params(_STRATEGY_ATR_ADJUSTED_RELATIVE_STRENGTH, strategy_params)
    benchmark_contract_id = _normalized_optional_text(params.get("benchmark_contract_id"))
    benchmark_symbol = _normalized_optional_text(params.get("benchmark_symbol")) or str(
        _ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["benchmark_symbol"]
    )
    benchmark_identifier = benchmark_contract_id or benchmark_symbol
    now = datetime.now(timezone.utc)
    unit_seconds = _UNIT_SECONDS_BY_NAME[str(config.timeframe_unit)]
    lookback_seconds = unit_seconds * int(config.timeframe_unit_number) * int(config.lookback_bars) * 3
    start = now - timedelta(seconds=max(lookback_seconds, unit_seconds * int(config.timeframe_unit_number) * 25))
    return fetch_and_store_market_candles(
        db,
        user_id=user_id,
        client=client,
        contract_id=benchmark_identifier,
        symbol=benchmark_symbol,
        live=False,
        start=start,
        end=now,
        unit=str(config.timeframe_unit),
        unit_number=int(config.timeframe_unit_number),
        limit=int(config.lookback_bars),
        include_partial_bar=False,
        prefer_current_contract=True,
        preserve_cached_history=True,
    )


def fetch_and_store_relative_strength_spy_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_params: dict[str, Any] | None = None,
) -> dict[str, list[ProjectXMarketCandle]]:
    params = _normalize_strategy_params(_STRATEGY_RELATIVE_STRENGTH_SPY, strategy_params)
    comparison_bars = int(params["comparison_bars"])
    pullback_lookback_bars = int(params["pullback_lookback_bars"])
    relative_volume_period = int(params["relative_volume_period"])
    major_level_lookback_bars = int(params["major_level_lookback_bars"])
    limit = min(
        20_000,
        max(
            int(config.lookback_bars),
            comparison_bars + 1,
            pullback_lookback_bars + 1,
            relative_volume_period + 1,
            major_level_lookback_bars,
            50,
        ),
    )
    now = datetime.now(timezone.utc)
    start = now - timedelta(minutes=limit * 5 * 3)
    benchmark_contract_id = _normalized_optional_text(params.get("benchmark_contract_id"))
    benchmark_symbol = _normalized_optional_text(params.get("benchmark_symbol")) or str(
        _RELATIVE_STRENGTH_SPY_DEFAULTS["benchmark_symbol"]
    )
    benchmark_identifier = benchmark_contract_id or benchmark_symbol
    return {
        "5m": fetch_and_store_market_candles(
            db,
            user_id=user_id,
            client=client,
            contract_id=str(config.contract_id),
            symbol=config.symbol,
            live=False,
            start=start,
            end=now,
            unit="minute",
            unit_number=5,
            limit=limit,
            include_partial_bar=False,
            prefer_current_contract=True,
            preserve_cached_history=True,
        ),
        "benchmark": fetch_and_store_market_candles(
            db,
            user_id=user_id,
            client=client,
            contract_id=benchmark_identifier,
            symbol=benchmark_symbol,
            live=False,
            start=start,
            end=now,
            unit="minute",
            unit_number=5,
            limit=limit,
            include_partial_bar=False,
            prefer_current_contract=True,
            preserve_cached_history=True,
        ),
    }


def fetch_and_store_support_resistance_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_type: str = _STRATEGY_SUPPORT_RESISTANCE,
    strategy_params: dict[str, Any] | None = None,
) -> dict[str, list[ProjectXMarketCandle]]:
    transaction_owned = not db.in_transaction()
    params = _normalize_strategy_params(strategy_type, strategy_params)
    bars_per_timeframe = int(params["bars_per_timeframe"])
    now = datetime.now(timezone.utc)
    contract_id, symbol = resolve_current_market_contract(
        client,
        contract_id=str(config.contract_id),
        symbol=config.symbol,
        live=False,
    )

    candle_sets: dict[str, list[ProjectXMarketCandle]] = {}
    for label, unit, unit_number in (("4H", "hour", 4), ("1H", "hour", 1)):
        unit_seconds = _UNIT_SECONDS_BY_NAME[unit]
        lookback_seconds = unit_seconds * unit_number * bars_per_timeframe * 3
        start = now - timedelta(seconds=lookback_seconds)
        bars = client.retrieve_bars(
            contract_id=contract_id,
            live=False,
            start=start,
            end=now,
            unit=_PROJECTX_UNIT_BY_NAME[unit],
            unit_number=unit_number,
            limit=bars_per_timeframe,
            include_partial_bar=False,
        )
        candle_sets[label] = _commit_candle_rows_if_owned(
            db,
            store_market_candles(
                db,
                user_id=user_id,
                contract_id=contract_id,
                symbol=symbol,
                live=False,
                unit=unit,
                unit_number=unit_number,
                bars=bars,
            ),
            transaction_owned=transaction_owned,
        )

    return candle_sets


def fetch_and_store_supertrend_pivot_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_params: dict[str, Any] | None = None,
) -> dict[str, list[ProjectXMarketCandle]]:
    params = _normalize_strategy_params(_STRATEGY_SUPERTREND_PIVOT, strategy_params)
    lookback_bars = max(int(config.lookback_bars), int(params["supertrend_period"]) + int(params["chop_lookback_bars"]) + 10)
    daily_bars = int(params["daily_bars"])
    now = datetime.now(timezone.utc)
    contract_id, symbol = resolve_current_market_contract(
        client,
        contract_id=str(config.contract_id),
        symbol=config.symbol,
        live=False,
    )

    signal_unit = str(config.timeframe_unit)
    signal_unit_number = int(config.timeframe_unit_number)
    signal_unit_seconds = _UNIT_SECONDS_BY_NAME[signal_unit]
    signal_lookback_seconds = signal_unit_seconds * signal_unit_number * lookback_bars * 3
    signal_start = now - timedelta(seconds=signal_lookback_seconds)
    signal_bars = client.retrieve_bars(
        contract_id=contract_id,
        live=False,
        start=signal_start,
        end=now,
        unit=_PROJECTX_UNIT_BY_NAME[signal_unit],
        unit_number=signal_unit_number,
        limit=lookback_bars,
        include_partial_bar=False,
    )

    daily_lookback_seconds = _UNIT_SECONDS_BY_NAME["day"] * daily_bars * 3
    daily_start = now - timedelta(seconds=daily_lookback_seconds)
    daily_bars_payload = client.retrieve_bars(
        contract_id=contract_id,
        live=False,
        start=daily_start,
        end=now,
        unit=_PROJECTX_UNIT_BY_NAME["day"],
        unit_number=1,
        limit=daily_bars,
        include_partial_bar=False,
    )

    return {
        "signal": store_market_candles(
            db,
            user_id=user_id,
            contract_id=contract_id,
            symbol=symbol,
            live=False,
            unit=signal_unit,
            unit_number=signal_unit_number,
            bars=signal_bars,
        ),
        "1D": store_market_candles(
            db,
            user_id=user_id,
            contract_id=contract_id,
            symbol=symbol,
            live=False,
            unit="day",
            unit_number=1,
            bars=daily_bars_payload,
        ),
    }


def fetch_and_store_delayed_orb_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_params: dict[str, Any] | None = None,
) -> dict[str, list[ProjectXMarketCandle]]:
    params = _normalize_strategy_params(_STRATEGY_DELAYED_ORB_CONFIRMATION, strategy_params)
    now = datetime.now(timezone.utc)
    session_start = _session_start_utc_for_reference(now, str(config.trading_start_time))
    opening_range_minutes = int(params["opening_range_minutes"])
    confirmation_minutes = int(params["confirmation_minutes"])
    contract_id, symbol = resolve_current_market_contract(
        client,
        contract_id=str(config.contract_id),
        symbol=config.symbol,
        live=False,
    )
    intraday_bars: list[dict[str, Any]] = []
    if session_start <= now:
        minimum_required_bars = opening_range_minutes + confirmation_minutes + 5
        minutes_since_session_start = max(0, int((now - session_start).total_seconds() // 60) + 1)
        limit = max(minimum_required_bars, minutes_since_session_start + 5)
        intraday_bars = client.retrieve_bars(
            contract_id=contract_id,
            live=False,
            start=session_start,
            end=now,
            unit=_PROJECTX_UNIT_BY_NAME["minute"],
            unit_number=1,
            limit=limit,
            include_partial_bar=False,
        )
    return {
        "1m": store_market_candles(
            db,
            user_id=user_id,
            contract_id=contract_id,
            symbol=symbol,
            live=False,
            unit="minute",
            unit_number=1,
            bars=intraday_bars,
        ),
        "1D": [],
    }


def fetch_and_store_orb_fibonacci_candles(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    client: ProjectXClient,
    strategy_params: dict[str, Any] | None = None,
) -> list[ProjectXMarketCandle]:
    params = _normalize_strategy_params(_STRATEGY_ORB_FIBONACCI_PULLBACK, strategy_params)
    unit = str(config.timeframe_unit).strip().lower()
    unit_number = max(1, int(config.timeframe_unit_number))
    if unit != "minute":
        return fetch_and_store_candles(db, user_id=user_id, config=config, client=client)

    now = datetime.now(timezone.utc)
    session_start = _session_start_utc_for_reference(now, str(config.trading_start_time))
    if session_start > now:
        return []
    opening_range_bars = math.ceil(int(params["opening_range_minutes"]) / unit_number)
    minimum_required_bars = opening_range_bars + int(params["swing_lookback_bars"]) + 10
    minutes_since_session_start = max(0, int((now - session_start).total_seconds() // 60) + 1)
    bars_since_session_start = math.ceil(minutes_since_session_start / unit_number)
    limit = max(int(config.lookback_bars), minimum_required_bars, bars_since_session_start + 5)
    contract_id, symbol = resolve_current_market_contract(
        client,
        contract_id=str(config.contract_id),
        symbol=config.symbol,
        live=False,
    )
    bars = client.retrieve_bars(
        contract_id=contract_id,
        live=False,
        start=session_start,
        end=now,
        unit=_PROJECTX_UNIT_BY_NAME["minute"],
        unit_number=unit_number,
        limit=limit,
        include_partial_bar=False,
    )
    return store_market_candles(
        db,
        user_id=user_id,
        contract_id=contract_id,
        symbol=symbol,
        live=False,
        unit="minute",
        unit_number=unit_number,
        bars=bars,
    )


@timed_stage("provider_history")
def _retrieve_market_bars_singleflight(
    key: tuple[Any, ...],
    retrieve: Callable[[], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    owner = False
    with _CANDLE_PROVIDER_FLIGHT_LOCK:
        flight = _CANDLE_PROVIDER_FLIGHTS.get(key)
        if flight is None:
            flight = _CandleProviderFlight(event=Event())
            _CANDLE_PROVIDER_FLIGHTS[key] = flight
            owner = True

    if not owner:
        if not flight.event.wait(timeout=_MARKET_CANDLE_SINGLEFLIGHT_WAIT_SECONDS):
            raise ProjectXClientError(
                "Timed out waiting for an identical candle request.",
                status_code=504,
            )
        if flight.error is not None:
            raise flight.error
        return [dict(row) for row in (flight.result or [])]

    try:
        result = retrieve()
        flight.result = [dict(row) for row in result]
        return [dict(row) for row in result]
    except Exception as exc:
        flight.error = exc
        raise
    finally:
        flight.event.set()
        with _CANDLE_PROVIDER_FLIGHT_LOCK:
            if _CANDLE_PROVIDER_FLIGHTS.get(key) is flight:
                _CANDLE_PROVIDER_FLIGHTS.pop(key, None)


def _commit_candle_rows_if_owned(
    db: Session,
    rows: Sequence[ProjectXMarketCandle],
    *,
    transaction_owned: bool,
) -> list[ProjectXMarketCandle]:
    output = list(rows)
    if not transaction_owned or not db.in_transaction():
        return output
    for row in output:
        if row in db:
            db.expunge(row)
    db.commit()
    return output


def _commit_evaluation_market_cache(
    db: Session,
    candles: Sequence[ProjectXMarketCandle],
) -> None:
    if not db.in_transaction():
        return
    for candle in candles:
        if candle in db:
            db.expunge(candle)
    db.commit()


@timed_stage("candle_fetch")
def fetch_and_store_market_candles(
    db: Session,
    *,
    user_id: str,
    client: ProjectXClient,
    contract_id: str,
    symbol: str | None,
    live: bool,
    start: datetime,
    end: datetime,
    unit: str,
    unit_number: int,
    limit: int,
    include_partial_bar: bool = False,
    prefer_current_contract: bool = False,
    preserve_cached_history: bool = False,
    authoritative_refresh: bool = False,
) -> list[ProjectXMarketCandle]:
    normalized_unit = str(unit).strip().lower()
    if normalized_unit not in _PROJECTX_UNIT_BY_NAME:
        raise ValueError("unsupported candle unit")
    if start > end:
        raise ValueError("start must be before end")
    resolver = resolve_current_market_contract if prefer_current_contract else resolve_market_contract
    resolved_contract_id, resolved_symbol = resolver(
        client,
        contract_id=contract_id,
        symbol=symbol,
        live=live,
    )
    cache_read_joined_existing_transaction = db.in_transaction()
    cached = (
        list_market_candles(
            db,
            user_id=user_id,
            contract_id=resolved_contract_id,
            live=live,
            start=start,
            end=end,
            unit=normalized_unit,
            unit_number=unit_number,
            limit=limit,
            include_partial_bar=include_partial_bar,
        )
        if preserve_cached_history
        else []
    )
    if (
        preserve_cached_history
        and not cache_read_joined_existing_transaction
        and db.in_transaction()
    ):
        # Keep the cached rows usable while releasing the read-only transaction
        # before potentially slow provider I/O.  Never roll back a transaction
        # owned by the caller (for example, an active bot-run evaluation).
        for row in cached:
            if row in db:
                db.expunge(row)
        db.rollback()
    # Coalesce only identical provider windows. Normalize the request as well
    # as its key, so an explicit range never receives a different bar window.
    start, end = _as_utc(start).replace(microsecond=0), _as_utc(end).replace(microsecond=0)
    try:
        request_key = (
            str(user_id),
            resolved_contract_id,
            bool(live),
            normalized_unit,
            int(unit_number),
            start.isoformat(),
            end.isoformat(),
            int(limit),
            bool(include_partial_bar),
        )
        bars = _retrieve_market_bars_singleflight(
            request_key,
            lambda: client.retrieve_bars(
                contract_id=resolved_contract_id,
                live=live,
                start=start,
                end=end,
                unit=_PROJECTX_UNIT_BY_NAME[normalized_unit],
                unit_number=unit_number,
                limit=limit,
                include_partial_bar=include_partial_bar,
            ),
        )
    except ProjectXClientError:
        if cached:
            return cached
        raise
    for bar in bars:
        for source in (bar, bar.get("raw_payload") or {}):
            for key in ("contract_id", "contractId"):
                if source.get(key) and str(source[key]).strip().upper() != resolved_contract_id.upper():
                    raise ProjectXClientError("Provider returned a different candle delivery.", status_code=502)
    stored = store_market_candles(
        db,
        user_id=user_id,
        contract_id=resolved_contract_id,
        symbol=resolved_symbol,
        live=live,
        unit=normalized_unit,
        unit_number=unit_number,
        bars=bars,
    )
    # Only an uncapped, closed, contiguous full-window grid can displace
    # an obsolete alignment. Sparse responses are positive evidence only.
    interval = _market_candle_interval(unit=normalized_unit, unit_number=unit_number)
    if (authoritative_refresh and stored and len(bars) < limit and not include_partial_bar
            and all(not row.is_partial for row in stored)
            and _as_utc(stored[0].candle_timestamp) == _as_utc(start)
            and _as_utc(stored[-1].candle_timestamp) + interval == _as_utc(end)
            and all(_as_utc(b.candle_timestamp) - _as_utc(a.candle_timestamp) == interval
                    for a, b in zip(stored, stored[1:]))):
        provider_timestamps = [_as_utc(row.candle_timestamp) for row in stored]
        provider_timestamp_set = set(provider_timestamps)
        provider_start = min(provider_timestamps)
        provider_end = max(provider_timestamps)
        prune_market_candle_cache_range(
            db,
            user_id=user_id,
            contract_id=resolved_contract_id,
            live=live,
            start=provider_start,
            end=provider_end,
            unit=normalized_unit,
            unit_number=unit_number,
            keep_timestamps=provider_timestamps,
        )
        cached = [
            row
            for row in cached
            if (
                _as_utc(row.candle_timestamp) < provider_start
                or _as_utc(row.candle_timestamp) > provider_end
                or _as_utc(row.candle_timestamp) in provider_timestamp_set
            )
        ]
    if not preserve_cached_history:
        return _commit_candle_rows_if_owned(
            db,
            stored,
            transaction_owned=not cache_read_joined_existing_transaction,
        )

    combined = list_market_candles(
        db,
        user_id=user_id,
        contract_id=resolved_contract_id,
        live=live,
        start=start,
        end=end,
        unit=normalized_unit,
        unit_number=unit_number,
        limit=limit,
        include_partial_bar=include_partial_bar,
    )
    by_timestamp = {
        _as_utc(row.candle_timestamp): row
        for row in [*cached, *combined, *stored]
        if include_partial_bar or not bool(row.is_partial)
    }
    ordered = [by_timestamp[timestamp] for timestamp in sorted(by_timestamp)]
    return _commit_candle_rows_if_owned(
        db,
        ordered[-max(1, int(limit)):],
        transaction_owned=not cache_read_joined_existing_transaction,
    )


@timed_stage("candle_cache_read")
def list_market_candles(
    db: Session,
    *,
    user_id: str,
    contract_id: str,
    live: bool,
    start: datetime,
    end: datetime,
    unit: str,
    unit_number: int,
    limit: int,
    include_partial_bar: bool = False,
) -> list[ProjectXMarketCandle]:
    normalized_unit = str(unit).strip().lower()
    if normalized_unit not in _PROJECTX_UNIT_BY_NAME:
        raise ValueError("unsupported candle unit")
    if start > end:
        raise ValueError("start must be before end")

    query = (
        db.query(ProjectXMarketCandle)
        .filter(ProjectXMarketCandle.user_id == user_id)
        .filter(ProjectXMarketCandle.contract_id == contract_id)
        .filter(ProjectXMarketCandle.live == bool(live))
        .filter(ProjectXMarketCandle.unit == normalized_unit)
        .filter(ProjectXMarketCandle.unit_number == unit_number)
        .filter(ProjectXMarketCandle.candle_timestamp >= _as_utc(start))
        .filter(ProjectXMarketCandle.candle_timestamp <= _as_utc(end))
    )
    if not include_partial_bar:
        query = query.filter(ProjectXMarketCandle.is_partial.is_(False))

    rows = (
        query.order_by(ProjectXMarketCandle.candle_timestamp.desc())
        .limit(max(1, int(limit)))
        .all()
    )
    rows.sort(key=lambda row: _as_utc(row.candle_timestamp))
    return rows


def prune_market_candle_cache_range(
    db: Session,
    *,
    user_id: str,
    contract_id: str,
    live: bool,
    start: datetime,
    end: datetime,
    unit: str,
    unit_number: int,
    keep_timestamps: Iterable[datetime],
) -> int:
    normalized_unit = str(unit).strip().lower()
    if normalized_unit not in _PROJECTX_UNIT_BY_NAME:
        raise ValueError("unsupported candle unit")
    if start > end:
        raise ValueError("start must be before end")

    query = (
        db.query(ProjectXMarketCandle)
        .filter(ProjectXMarketCandle.user_id == user_id)
        .filter(ProjectXMarketCandle.contract_id == contract_id)
        .filter(ProjectXMarketCandle.live == bool(live))
        .filter(ProjectXMarketCandle.unit == normalized_unit)
        .filter(ProjectXMarketCandle.unit_number == unit_number)
        .filter(ProjectXMarketCandle.candle_timestamp >= _as_utc(start))
        .filter(ProjectXMarketCandle.candle_timestamp <= _as_utc(end))
    )

    timestamps_to_keep = [_as_utc(timestamp) for timestamp in keep_timestamps]
    if timestamps_to_keep:
        query = query.filter(ProjectXMarketCandle.candle_timestamp.notin_(timestamps_to_keep))

    deleted = query.delete(synchronize_session=False)
    db.flush()
    return int(deleted or 0)


def market_candle_cache_needs_refresh(
    cached_candles: list[ProjectXMarketCandle],
    *,
    end: datetime,
    unit: str,
    unit_number: int,
    include_partial_bar: bool = False,
    symbol: str | None = None,
) -> bool:
    if not cached_candles:
        return True

    if include_partial_bar:
        latest = max(cached_candles, key=lambda row: _as_utc(row.candle_timestamp))
        if latest.is_partial:
            if not latest.fetched_at:
                return True
            age = (_as_utc(end) - _as_utc(latest.fetched_at)).total_seconds()
            if age >= 20 or age < -2:
                return True

    if market_candle_rows_are_stale(
        cached_candles,
        end=end,
        unit=unit,
        unit_number=unit_number,
        include_partial_bar=include_partial_bar,
        symbol=symbol,
    ):
        return True

    interval = _market_candle_interval(unit=unit, unit_number=unit_number)
    latest_timestamp = max(_as_utc(row.candle_timestamp) for row in cached_candles)
    end_utc = _as_utc(end)
    if latest_timestamp + interval <= end_utc and _market_candle_range_contains_open_slot(
        latest_timestamp + interval,
        end_utc,
        interval=interval,
        include_end=True,
        closure_aware=_market_candle_unit_is_closure_aware(unit),
        symbol=symbol,
    ):
        return _market_candle_tail_revalidation_due(cached_candles)
    return False


def market_candle_rows_are_stale(
    candles: list[ProjectXMarketCandle],
    *,
    end: datetime,
    unit: str,
    unit_number: int,
    include_partial_bar: bool = False,
    symbol: str | None = None,
) -> bool:
    if not candles:
        return True

    interval = _market_candle_interval(unit=unit, unit_number=unit_number)
    latest_timestamp = max(_as_utc(row.candle_timestamp) for row in candles)
    end_utc = _as_utc(end)
    latest_expected_start = end_utc if include_partial_bar else end_utc - interval
    return _market_candle_range_contains_open_slot(
        latest_timestamp + interval,
        latest_expected_start,
        interval=interval,
        include_end=True,
        closure_aware=_market_candle_unit_is_closure_aware(unit),
        symbol=symbol,
    )


def market_candle_cache_covers_request(
    cached_candles: list[ProjectXMarketCandle],
    *,
    start: datetime,
    unit: str,
    unit_number: int,
    limit: int,
    symbol: str | None = None,
) -> bool:
    if not cached_candles:
        return False

    interval = _market_candle_interval(unit=unit, unit_number=unit_number)
    if _market_candle_rows_have_open_session_gap(
        cached_candles,
        interval=interval,
        closure_aware=_market_candle_unit_is_closure_aware(unit),
        symbol=symbol,
    ):
        return False

    normalized_limit = max(1, int(limit))
    if len(cached_candles) >= normalized_limit:
        return True

    earliest_timestamp = min(_as_utc(row.candle_timestamp) for row in cached_candles)
    first_expected_timestamp = _as_utc(start) + interval
    if earliest_timestamp <= first_expected_timestamp:
        return True
    return not _market_candle_range_contains_open_slot(
        first_expected_timestamp,
        earliest_timestamp,
        interval=interval,
        include_end=False,
        closure_aware=_market_candle_unit_is_closure_aware(unit),
        symbol=symbol,
    )


def _market_candle_rows_have_open_session_gap(
    cached_candles: list[ProjectXMarketCandle],
    *,
    interval: timedelta,
    closure_aware: bool,
    symbol: str | None = None,
) -> bool:
    timestamps = sorted({_as_utc(row.candle_timestamp) for row in cached_candles})
    for previous, current in zip(timestamps, timestamps[1:]):
        if _market_candle_range_contains_open_slot(
            previous + interval,
            current,
            interval=interval,
            include_end=False,
            closure_aware=closure_aware,
            symbol=symbol,
        ):
            return True
    return False


def _market_candle_range_contains_open_slot(
    start: datetime,
    end: datetime,
    *,
    interval: timedelta,
    include_end: bool,
    closure_aware: bool,
    symbol: str | None = None,
) -> bool:
    cursor = _as_utc(start)
    end_utc = _as_utc(end)
    if cursor > end_utc or (cursor == end_utc and not include_end):
        return False
    if not closure_aware:
        return True

    # Futures closures are minute-aligned. Scanning at minute granularity keeps
    # second-bar cache checks bounded across a weekend while preserving whether
    # any tradable slot exists inside the missing range.
    step = max(interval, timedelta(minutes=1))
    while cursor < end_utc or (include_end and cursor == end_utc):
        if futures_session_is_open(cursor, symbol=symbol):
            return True
        cursor += step
    return False


def _market_candle_unit_is_closure_aware(unit: str) -> bool:
    # Daily bars are UTC-date stamped, but their missing weekend buckets still
    # land inside the regular Globex close. Weekly/monthly buckets are calendar
    # aggregates and are not meaningful inputs to the slot-by-slot session scan.
    return str(unit).strip().lower() in {"second", "minute", "hour", "day"}


def next_market_candle_fetch_start(
    cached_candles: list[ProjectXMarketCandle],
    *,
    start: datetime,
    unit: str,
    unit_number: int,
) -> datetime:
    start_utc = _as_utc(start)
    if not cached_candles:
        return start_utc

    interval = _market_candle_interval(unit=unit, unit_number=unit_number)
    latest_timestamp = max(_as_utc(row.candle_timestamp) for row in cached_candles)
    overlap = interval * _MARKET_CANDLE_TAIL_REVALIDATION_BARS
    return max(start_utc, latest_timestamp - overlap)


def _market_candle_tail_revalidation_due(cached_candles: list[ProjectXMarketCandle]) -> bool:
    latest_timestamp = max(_as_utc(row.candle_timestamp) for row in cached_candles)
    fetched_values = [
        row.fetched_at
        for row in cached_candles
        if _as_utc(row.candle_timestamp) == latest_timestamp and row.fetched_at is not None
    ]
    if not fetched_values:
        return True

    newest_fetch = max(_as_utc(value) for value in fetched_values)
    return newest_fetch + _MARKET_CANDLE_TAIL_REVALIDATION_TTL <= datetime.now(timezone.utc)


def resolve_market_contract(
    client: ProjectXClient,
    *,
    contract_id: str,
    symbol: str | None,
    live: bool,
) -> tuple[str, str | None]:
    normalized_contract_id = str(contract_id).strip()
    normalized_symbol = _normalized_optional_text(symbol)
    if _looks_like_projectx_contract_id(normalized_contract_id):
        return normalized_contract_id, normalized_symbol

    candidates = _unique_text_values([normalized_contract_id, normalized_symbol])
    for candidate in candidates:
        rows = client.search_contracts(search_text=candidate, live=live)
        resolved = _pick_market_contract(rows, root=normalize_symbol_key(normalized_symbol or candidate).split(".")[-1])
        if resolved is None:
            continue
        resolved_id = _normalized_optional_text(resolved.get("id"))
        if resolved_id is None:
            continue
        resolved_symbol = _normalized_optional_text(resolved.get("symbol_id")) or normalized_symbol
        return resolved_id, resolved_symbol

    return normalized_contract_id, normalized_symbol


@timed_stage("contract_resolution")
def resolve_current_market_contract(
    client: ProjectXClient,
    *,
    contract_id: str,
    symbol: str | None,
    live: bool,
) -> tuple[str, str | None]:
    """Resolve a saved futures contract to the symbol's active contract.

    Bot configurations intentionally retain the contract that the user saved,
    but evaluations are about the current market. When that saved `CON.*`
    delivery expires, look up both the provider symbol (for example
    ``F.US.MNQ``) and its short root (``MNQ``) before requesting history.
    Historical/chart requests continue to use :func:`resolve_market_contract`
    and therefore keep their explicit-contract semantics.
    """

    normalized_contract_id = str(contract_id).strip()
    normalized_symbol = _normalized_optional_text(symbol)
    search_contracts = getattr(client, "search_contracts", None)
    if (
        _looks_like_projectx_contract_id(normalized_contract_id)
        and normalized_symbol is not None
        and callable(search_contracts)
    ):
        try:
            for candidate in _market_symbol_lookup_candidates(normalized_symbol):
                root = normalized_contract_id.split(".")[3]
                resolved = _pick_market_contract(search_contracts(search_text=candidate, live=live), root=root)
                if resolved is None:
                    continue
                resolved_id = _normalized_optional_text(resolved.get("id"))
                if resolved_id is None or not _looks_like_projectx_contract_id(resolved_id):
                    continue
                resolved_symbol = _normalized_optional_text(resolved.get("symbol_id")) or normalized_symbol
                return resolved_id, resolved_symbol
        except ProjectXClientError:
            # Contract search is an optimization. The configured contract may
            # still have valid history, so allow the normal resolver/fetch path
            # to proceed and surface an error only if history retrieval fails.
            pass

    return resolve_market_contract(
        client,
        contract_id=normalized_contract_id,
        symbol=normalized_symbol,
        live=live,
    )


def _market_symbol_lookup_candidates(symbol: str) -> list[str]:
    normalized = symbol.strip()
    candidates = [normalized]
    if "." in normalized:
        candidates.append(normalized.rsplit(".", 1)[-1])
    return _unique_text_values(candidates)


@timed_stage("candle_store")
def store_market_candles(
    db: Session,
    *,
    user_id: str,
    contract_id: str,
    symbol: str | None,
    live: bool,
    unit: str,
    unit_number: int,
    bars: Iterable[dict[str, Any]],
) -> list[ProjectXMarketCandle]:
    fetched_at = datetime.now(timezone.utc)
    validated = [
        _validated_market_candle_bar(
            bar,
            unit=unit,
            unit_number=unit_number,
            observed_at=fetched_at,
        )
        for bar in bars
    ]
    normalized = _dedupe_market_candle_bars(validated)
    if not normalized:
        return []

    timestamps = [bar["timestamp"] for bar in normalized]

    dialect_name = db.get_bind(mapper=ProjectXMarketCandle).dialect.name
    if dialect_name in {"postgresql", "sqlite"}:
        values = [
            _market_candle_insert_values(
                user_id=user_id,
                contract_id=contract_id,
                symbol=symbol,
                live=live,
                unit=unit,
                unit_number=unit_number,
                bar=bar,
                fetched_at=fetched_at,
            )
            for bar in normalized
        ]
        if dialect_name == "postgresql":
            _upsert_market_candle_rows(db, values=values)
        else:
            _upsert_sqlite_market_candle_rows(db, values=values)
        return _query_market_candles_by_timestamps(
            db,
            user_id=user_id,
            contract_id=contract_id,
            live=live,
            unit=unit,
            unit_number=unit_number,
            timestamps=timestamps,
        )

    existing_rows = (
        db.query(ProjectXMarketCandle)
        .filter(ProjectXMarketCandle.user_id == user_id)
        .filter(ProjectXMarketCandle.contract_id == contract_id)
        .filter(ProjectXMarketCandle.live == bool(live))
        .filter(ProjectXMarketCandle.unit == unit)
        .filter(ProjectXMarketCandle.unit_number == unit_number)
        .filter(ProjectXMarketCandle.candle_timestamp >= min(timestamps))
        .filter(ProjectXMarketCandle.candle_timestamp <= max(timestamps))
        .all()
    )
    existing_by_timestamp = {_as_utc(row.candle_timestamp): row for row in existing_rows}
    output: list[ProjectXMarketCandle] = []
    for bar in normalized:
        timestamp = bar["timestamp"]
        row = existing_by_timestamp.get(timestamp)
        incoming_is_partial = bool(bar.get("is_partial") or False)
        if row is not None and not bool(row.is_partial) and incoming_is_partial:
            output.append(row)
            continue
        if row is None:
            row = ProjectXMarketCandle(
                user_id=user_id,
                contract_id=contract_id,
                live=bool(live),
                unit=unit,
                unit_number=unit_number,
                candle_timestamp=timestamp,
                first_fetched_at=fetched_at,
            )
            db.add(row)
        row.symbol = symbol
        row.open_price = float(bar["open"])
        row.high_price = float(bar["high"])
        row.low_price = float(bar["low"])
        row.close_price = float(bar["close"])
        row.volume = float(bar["volume"])
        row.is_partial = incoming_is_partial
        row.raw_payload = bar.get("raw_payload")
        row.fetched_at = fetched_at
        row.revision_hash = _candle_revision_hash(bar)
        output.append(row)

    output.sort(key=lambda row: _as_utc(row.candle_timestamp))
    db.flush()
    return output


def _candle_revision_hash(bar: dict[str, Any]) -> str:
    from .probabilistic_protocol import digest
    return digest([_as_utc(bar["timestamp"]).isoformat(),
                   *[float(bar[key]) for key in ("open", "high", "low", "close", "volume")],
                   bool(bar.get("is_partial"))])


def _dedupe_market_candle_bars(bars: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    by_timestamp: dict[datetime, dict[str, Any]] = {}
    for index, bar in enumerate(bars):
        if not isinstance(bar, dict):
            raise ValueError(f"invalid_market_candle: row {index} is not an object")
        timestamp = bar.get("timestamp")
        if timestamp is None or not callable(getattr(timestamp, "astimezone", None)):
            raise ValueError(f"invalid_market_candle: row {index} has no valid timestamp")
        timestamp_utc = _as_utc(timestamp)
        candidate = {**bar, "timestamp": timestamp_utc}
        existing = by_timestamp.get(timestamp_utc)
        if (
            existing is not None
            and not bool(existing.get("is_partial") or False)
            and bool(candidate.get("is_partial") or False)
        ):
            continue
        by_timestamp[timestamp_utc] = candidate
    return [by_timestamp[timestamp] for timestamp in sorted(by_timestamp)]


def _validated_market_candle_bar(
    bar: dict[str, Any],
    *,
    unit: str,
    unit_number: int,
    observed_at: datetime,
) -> dict[str, Any]:
    if not isinstance(bar, dict):
        raise ValueError("invalid_market_candle: row is not an object")
    timestamp_value = bar.get("timestamp")
    if timestamp_value is None or not callable(
        getattr(timestamp_value, "astimezone", None)
    ):
        raise ValueError("invalid_market_candle: row has no valid timestamp")
    timestamp = _as_utc(timestamp_value)
    values: dict[str, float] = {}
    for name in ("open", "high", "low", "close", "volume"):
        raw_value = bar.get(name)
        if raw_value is None or isinstance(raw_value, bool):
            raise ValueError(
                f"invalid_market_candle: {name} is missing or non-numeric at {timestamp.isoformat()}"
            )
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"invalid_market_candle: {name} is non-numeric at {timestamp.isoformat()}"
            ) from exc
        if not math.isfinite(value):
            raise ValueError(
                f"invalid_market_candle: {name} is non-finite at {timestamp.isoformat()}"
            )
        values[name] = value

    if min(values[name] for name in ("open", "high", "low", "close")) <= 0:
        raise ValueError(
            f"invalid_market_candle: prices must be positive at {timestamp.isoformat()}"
        )
    if values["high"] < max(values["open"], values["low"], values["close"]):
        raise ValueError(f"invalid_market_candle: invalid high at {timestamp.isoformat()}")
    if values["low"] > min(values["open"], values["high"], values["close"]):
        raise ValueError(f"invalid_market_candle: invalid low at {timestamp.isoformat()}")
    if values["volume"] < 0:
        raise ValueError(f"invalid_market_candle: negative volume at {timestamp.isoformat()}")

    nominal_close = _market_candle_nominal_close(
        timestamp,
        unit=unit,
        unit_number=unit_number,
    )
    return {
        **bar,
        "timestamp": timestamp,
        **values,
        "is_partial": bool(bar.get("is_partial") or False)
        or nominal_close > _as_utc(observed_at),
    }


def _session_dialect_name(db: Session) -> str:
    bind = db.get_bind()
    return str(bind.dialect.name) if bind is not None else ""


def _market_candle_insert_values(
    *,
    user_id: str,
    contract_id: str,
    symbol: str | None,
    live: bool,
    unit: str,
    unit_number: int,
    bar: dict[str, Any],
    fetched_at: datetime,
) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "contract_id": contract_id,
        "symbol": symbol,
        "live": bool(live),
        "unit": unit,
        "unit_number": unit_number,
        "candle_timestamp": bar["timestamp"],
        "open_price": float(bar["open"]),
        "high_price": float(bar["high"]),
        "low_price": float(bar["low"]),
        "close_price": float(bar["close"]),
        "volume": float(bar["volume"]),
        "is_partial": bool(bar.get("is_partial") or False),
        "raw_payload": bar.get("raw_payload"),
        "fetched_at": fetched_at,
        "first_fetched_at": fetched_at,
        "revision_hash": _candle_revision_hash(bar),
    }


def _upsert_market_candle_rows(db: Session, *, values: list[dict[str, Any]]) -> None:
    if not values:
        return

    table = ProjectXMarketCandle.__table__
    for offset in range(0, len(values), _MARKET_CANDLE_UPSERT_BATCH_SIZE):
        batch = values[offset : offset + _MARKET_CANDLE_UPSERT_BATCH_SIZE]
        insert_stmt = postgresql_insert(table).values(batch)
        excluded = insert_stmt.excluded
        db.execute(
            insert_stmt.on_conflict_do_update(
                index_elements=[
                    table.c.user_id,
                    table.c.contract_id,
                    table.c.live,
                    table.c.unit,
                    table.c.unit_number,
                    table.c.candle_timestamp,
                ],
                set_={
                    "symbol": excluded.symbol,
                    "open_price": excluded.open_price,
                    "high_price": excluded.high_price,
                    "low_price": excluded.low_price,
                    "close_price": excluded.close_price,
                    "volume": excluded.volume,
                    "is_partial": excluded.is_partial,
                    "raw_payload": excluded.raw_payload,
                    "fetched_at": excluded.fetched_at,
                    "revision_hash": excluded.revision_hash,
                },
                where=table.c.is_partial.is_(True) | excluded.is_partial.is_(False),
            )
        )


def _upsert_sqlite_market_candle_rows(db: Session, *, values: list[dict[str, Any]]) -> None:
    if not values:
        return

    table = ProjectXMarketCandle.__table__
    for offset in range(0, len(values), _MARKET_CANDLE_UPSERT_BATCH_SIZE):
        batch = values[offset : offset + _MARKET_CANDLE_UPSERT_BATCH_SIZE]
        insert_stmt = sqlite_insert(table).values(batch)
        excluded = insert_stmt.excluded
        db.execute(
            insert_stmt.on_conflict_do_update(
                index_elements=[
                    table.c.user_id,
                    table.c.contract_id,
                    table.c.live,
                    table.c.unit,
                    table.c.unit_number,
                    table.c.candle_timestamp,
                ],
                set_={
                    "symbol": excluded.symbol,
                    "open_price": excluded.open_price,
                    "high_price": excluded.high_price,
                    "low_price": excluded.low_price,
                    "close_price": excluded.close_price,
                    "volume": excluded.volume,
                    "is_partial": excluded.is_partial,
                    "raw_payload": excluded.raw_payload,
                    "fetched_at": excluded.fetched_at,
                    "revision_hash": excluded.revision_hash,
                },
                where=table.c.is_partial.is_(True) | excluded.is_partial.is_(False),
            )
        )


def _query_market_candles_by_timestamps(
    db: Session,
    *,
    user_id: str,
    contract_id: str,
    live: bool,
    unit: str,
    unit_number: int,
    timestamps: list[datetime],
) -> list[ProjectXMarketCandle]:
    rows = (
        db.query(ProjectXMarketCandle)
        .populate_existing()
        .filter(ProjectXMarketCandle.user_id == user_id)
        .filter(ProjectXMarketCandle.contract_id == contract_id)
        .filter(ProjectXMarketCandle.live == bool(live))
        .filter(ProjectXMarketCandle.unit == unit)
        .filter(ProjectXMarketCandle.unit_number == unit_number)
        .filter(ProjectXMarketCandle.candle_timestamp.in_(timestamps))
        .all()
    )
    rows.sort(key=lambda row: _as_utc(row.candle_timestamp))
    return rows


def evaluate_sma_cross(
    candles: list[ProjectXMarketCandle],
    *,
    fast_period: int,
    slow_period: int,
) -> SignalResult:
    _validate_strategy_periods(fast_period, slow_period)
    if getattr(candles, "_topsignal_sorted_closed", False):
        closed = candles
    else:
        closed = _closed_candles(candles)
    if len(closed) < slow_period + 1:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {slow_period + 1} closed candles; found {len(closed)}.",
            candle_timestamp=_as_utc(closed[-1].candle_timestamp) if closed else None,
            price=float(closed[-1].close_price) if closed else None,
            raw_payload={"fast_period": fast_period, "slow_period": slow_period, "closed_count": len(closed)},
        )

    closes = _candle_close_values(closed)
    previous_fast = _average(closes[-fast_period - 1 : -1])
    previous_slow = _average(closes[-slow_period - 1 : -1])
    current_fast = _average(closes[-fast_period:])
    current_slow = _average(closes[-slow_period:])
    latest = closed[-1]

    action = "HOLD"
    if previous_fast <= previous_slow and current_fast > current_slow:
        action = "BUY"
    elif previous_fast >= previous_slow and current_fast < current_slow:
        action = "SELL"

    if action == "HOLD":
        reason = "No SMA crossover on the latest closed candle."
    else:
        reason = f"{fast_period}/{slow_period} SMA crossover generated {action}."

    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=_as_utc(latest.candle_timestamp),
        price=float(latest.close_price),
        raw_payload={
            "fast_period": fast_period,
            "slow_period": slow_period,
            "previous_fast": previous_fast,
            "previous_slow": previous_slow,
            "current_fast": current_fast,
            "current_slow": current_slow,
        },
    )


def evaluate_topbot_adaptive(candles, *, strategy_params=None, owner=None, contract_id=None, trading_hours=None) -> SignalResult:
    """Dispatch only to the user's replacement strategy, including saved revisions."""
    from . import topbot_strategy
    return topbot_strategy.evaluate(candles, strategy_params=strategy_params, owner=owner, contract_id=contract_id,
                                    trading_hours=trading_hours)


def evaluate_ema_scalping(
    candles: list[ProjectXMarketCandle],
    *,
    fast_period: int,
    slow_period: int,
) -> SignalResult:
    _validate_strategy_periods(fast_period, slow_period)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    minimum_required = slow_period + 1
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_EMA_SCALPING,
        "fast_period": fast_period,
        "slow_period": slow_period,
        "closed_count": len(closed),
        "exit_on_opposite_candle": True,
    }
    if len(closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {minimum_required} closed candles; found {len(closed)}.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    assert latest is not None
    closes = _candle_close_values(closed)
    fast_ema = _ema_series(closes, period=fast_period)
    slow_ema = _ema_series(closes, period=slow_period)
    previous_fast = fast_ema[-2]
    previous_slow = slow_ema[-2]
    current_fast = fast_ema[-1]
    current_slow = slow_ema[-1]
    price = float(latest.close_price)
    ema_gap_percent = _absolute_percent_delta(current_fast, current_slow, reference=price)
    fast_slope_percent = _absolute_percent_delta(current_fast, previous_fast, reference=price)
    slow_slope_percent = _absolute_percent_delta(current_slow, previous_slow, reference=price)
    raw_payload.update(
        {
            "fast_ema": current_fast,
            "slow_ema": current_slow,
            "previous_fast_ema": previous_fast,
            "previous_slow_ema": previous_slow,
            "ema_gap_percent": ema_gap_percent,
            "fast_slope_percent": fast_slope_percent,
            "slow_slope_percent": slow_slope_percent,
        }
    )

    if current_fast == current_slow or ema_gap_percent < _EMA_SCALPING_MIN_GAP_PERCENT:
        return SignalResult(
            action="HOLD",
            reason=(
                "9/15 EMA scalping skipped because EMA alignment is too flat "
                f"({_format_percent(ema_gap_percent)}% gap)."
            ),
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=raw_payload,
        )

    if max(fast_slope_percent, slow_slope_percent) < _EMA_SCALPING_MIN_SLOPE_PERCENT:
        return SignalResult(
            action="HOLD",
            reason=(
                "9/15 EMA scalping skipped because EMA slope is too flat "
                f"({_format_percent(max(fast_slope_percent, slow_slope_percent))}% slope)."
            ),
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=raw_payload,
        )

    pattern = _classify_ema_signal_candle(latest)
    if pattern is None:
        return SignalResult(
            action="HOLD",
            reason="Latest candle did not print a strong body, pin bar, or marubozu setup.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=raw_payload,
        )

    pattern_name, pattern_label, pattern_bias = pattern
    raw_payload["signal_candle_pattern"] = pattern_name
    bullish_trend = current_fast > current_slow
    if bullish_trend and pattern_bias != "bullish":
        return SignalResult(
            action="HOLD",
            reason="Bullish EMA alignment is present, but the signal candle is not bullish.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=raw_payload,
        )
    if not bullish_trend and pattern_bias != "bearish":
        return SignalResult(
            action="HOLD",
            reason="Bearish EMA alignment is present, but the signal candle is not bearish.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=raw_payload,
        )

    if bullish_trend:
        action = "BUY"
        stop_loss = float(latest.low_price)
        risk = price - stop_loss
        take_profit = price + risk * _EMA_SCALPING_REWARD_MULTIPLE
    else:
        action = "SELL"
        stop_loss = float(latest.high_price)
        risk = stop_loss - price
        take_profit = price - risk * _EMA_SCALPING_REWARD_MULTIPLE

    raw_payload.update(
        {
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
            "take_profit_r_multiple": _EMA_SCALPING_REWARD_MULTIPLE,
        }
    )
    if risk <= 0:
        return SignalResult(
            action="HOLD",
            reason="Signal candle produced a non-positive risk distance.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=raw_payload,
        )

    return SignalResult(
        action=action,
        reason=(
            f"{action} on {pattern_label} with {fast_period}/{slow_period} EMA alignment. "
            f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)} "
            f"({_format_percent(_EMA_SCALPING_REWARD_MULTIPLE)}R) or exit on a strong opposite candle."
        ),
        candle_timestamp=_as_utc(latest.candle_timestamp),
        price=price,
        raw_payload=raw_payload,
    )


def evaluate_relative_strength_vs_spy(
    *,
    asset_candles: list[ProjectXMarketCandle],
    benchmark_candles: list[ProjectXMarketCandle],
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_RELATIVE_STRENGTH_SPY, strategy_params)
    benchmark_name = str(params["benchmark_symbol"])
    comparison_bars = int(params["comparison_bars"])
    pullback_lookback_bars = int(params["pullback_lookback_bars"])
    relative_volume_period = int(params["relative_volume_period"])
    minimum_relative_volume = float(params["minimum_relative_volume"])
    minimum_relative_strength_percent = float(params["minimum_relative_strength_percent"])
    minimum_benchmark_move_percent = float(params["minimum_benchmark_move_percent"])
    ema_period = int(params["ema_period"])
    swing_window = int(params["swing_window"])
    major_level_lookback_bars = int(params["major_level_lookback_bars"])
    entry_level_tolerance_percent = float(params["entry_level_tolerance_percent"])
    stop_buffer_percent = float(params["stop_buffer_percent"])
    take_profit_r_multiple = float(params["take_profit_r_multiple"])

    asset_closed = _closed_candles(asset_candles)
    benchmark_closed = _closed_candles(benchmark_candles)
    aligned_asset, aligned_benchmark = _align_candles_by_timestamp(asset_closed, benchmark_closed)
    latest = aligned_asset[-1] if aligned_asset else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    minimum_required = max(comparison_bars + 1, pullback_lookback_bars + 1, relative_volume_period + 1, ema_period, 25)
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_RELATIVE_STRENGTH_SPY,
        "settings": params,
        "closed_counts": {
            "asset": len(asset_closed),
            "benchmark": len(benchmark_closed),
            "aligned": len(aligned_asset),
        },
    }
    if len(aligned_asset) < minimum_required or len(aligned_benchmark) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {minimum_required} aligned closed 5-minute candles for the symbol and {benchmark_name}; "
                f"found {len(aligned_asset)}."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    assert latest is not None
    asset_closes = [float(candle.close_price) for candle in aligned_asset]
    benchmark_closes = [float(candle.close_price) for candle in aligned_benchmark]
    price = float(latest.close_price)
    asset_move_percent = _percent_change(asset_closes[-comparison_bars - 1], asset_closes[-1])
    benchmark_move_percent = _percent_change(benchmark_closes[-comparison_bars - 1], benchmark_closes[-1])
    relative_strength_gap = asset_move_percent - benchmark_move_percent
    asset_recent_move_percent = _percent_change(asset_closes[-pullback_lookback_bars - 1], asset_closes[-1])
    benchmark_recent_move_percent = _percent_change(benchmark_closes[-pullback_lookback_bars - 1], benchmark_closes[-1])
    relative_volume = _relative_volume_ratio(aligned_asset, lookback_bars=relative_volume_period)
    ema_value = _ema_series(asset_closes, period=ema_period)[-1]
    _session_keys, session_vwaps = _session_vwap_values(aligned_asset)
    session_vwap = session_vwaps[-1]
    recent_levels = aligned_asset[-max(major_level_lookback_bars, swing_window + 2) :]
    raw_levels = _detect_support_resistance_levels(recent_levels, timeframe="5m", window_size=swing_window)
    supports = _filter_clustered_levels(
        [level for level in raw_levels if level.side == "support"],
        tolerance_percent=entry_level_tolerance_percent,
    )
    resistances = _filter_clustered_levels(
        [level for level in raw_levels if level.side == "resistance"],
        tolerance_percent=entry_level_tolerance_percent,
    )
    nearest_support = _nearest_directional_level(supports, price=price, side="support")
    nearest_resistance = _nearest_directional_level(resistances, price=price, side="resistance")
    long_entry = _nearest_entry_reference(
        candle=latest,
        price=price,
        side="BUY",
        tolerance_percent=entry_level_tolerance_percent,
        candidates=[
            ("VWAP", session_vwap),
            (f"EMA {ema_period}", ema_value),
            ("support", nearest_support.price if nearest_support is not None else None),
        ],
    )
    short_entry = _nearest_entry_reference(
        candle=latest,
        price=price,
        side="SELL",
        tolerance_percent=entry_level_tolerance_percent,
        candidates=[
            ("VWAP", session_vwap),
            (f"EMA {ema_period}", ema_value),
            ("resistance", nearest_resistance.price if nearest_resistance is not None else None),
        ],
    )

    raw_payload.update(
        {
            "benchmark_symbol": params["benchmark_symbol"],
            "asset_move_percent": asset_move_percent,
            "benchmark_move_percent": benchmark_move_percent,
            "relative_strength_gap_percent": relative_strength_gap,
            "asset_recent_move_percent": asset_recent_move_percent,
            "benchmark_recent_move_percent": benchmark_recent_move_percent,
            "relative_volume": relative_volume,
            "session_vwap": session_vwap,
            "ema": ema_value,
            "support_levels": [_serialize_support_resistance_level(level) for level in supports],
            "resistance_levels": [_serialize_support_resistance_level(level) for level in resistances],
        }
    )

    if relative_volume < minimum_relative_volume:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Relative volume {_format_percent(relative_volume)}x is below the "
                f"{_format_percent(minimum_relative_volume)}x minimum."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    if relative_strength_gap >= minimum_relative_strength_percent:
        if benchmark_recent_move_percent > -minimum_benchmark_move_percent:
            return SignalResult(
                action="HOLD",
                reason=(
                    f"Symbol outperformed {benchmark_name} over {comparison_bars} candles, but "
                    f"{benchmark_name} is not in a meaningful pullback "
                    f"({_format_percent(benchmark_recent_move_percent)}% over the last {pullback_lookback_bars} candles)."
                ),
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        if asset_recent_move_percent <= benchmark_recent_move_percent:
            return SignalResult(
                action="HOLD",
                reason=(
                    f"Symbol outperformed {benchmark_name} overall, but it did not hold up better "
                    f"during the latest {benchmark_name} pullback."
                ),
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        if long_entry is None:
            return SignalResult(
                action="HOLD",
                reason="Long setup is present, but price is not pulling back to VWAP, EMA, or support.",
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )

        stop_anchor = _long_stop_anchor(
            latest=latest,
            support=nearest_support,
            session_vwap=session_vwap,
            ema_value=ema_value,
        )
        stop_loss = stop_anchor * (1 - stop_buffer_percent / 100)
        risk = price - stop_loss
        if risk <= 0:
            return SignalResult(
                action="HOLD",
                reason="Long setup was found, but the stop placement did not leave positive risk.",
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        take_profit_2r = price + risk * take_profit_r_multiple
        major_level = nearest_resistance.price if nearest_resistance is not None and nearest_resistance.price > price else None
        take_profit = min(take_profit_2r, major_level) if major_level is not None else take_profit_2r
        raw_payload.update(
            {
                "trigger_level": {"name": long_entry[0], "price": long_entry[1]},
                "entry_reference": {"name": long_entry[0], "price": long_entry[1]},
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "take_profit_2r": take_profit_2r,
                "major_level_price": major_level,
                "risk": risk,
            }
        )
        return SignalResult(
            action="BUY",
            reason=(
                f"BUY on relative strength vs {benchmark_name}: {_format_percent(asset_move_percent)}% vs "
                f"{_format_percent(benchmark_move_percent)}% over {comparison_bars} candles, "
                f"RVOL {_format_percent(relative_volume)}x, entry at {long_entry[0]} "
                f"{_format_strategy_price(long_entry[1])}. SL {_format_strategy_price(stop_loss)}, "
                f"TP {_format_strategy_price(take_profit)}."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    if relative_strength_gap <= -minimum_relative_strength_percent:
        if benchmark_recent_move_percent < minimum_benchmark_move_percent:
            return SignalResult(
                action="HOLD",
                reason=(
                    f"Symbol lagged {benchmark_name} over {comparison_bars} candles, but "
                    f"{benchmark_name} is not in a meaningful bounce "
                    f"({_format_percent(benchmark_recent_move_percent)}% over the last {pullback_lookback_bars} candles)."
                ),
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        if asset_recent_move_percent >= benchmark_recent_move_percent:
            return SignalResult(
                action="HOLD",
                reason=(
                    f"Symbol lagged {benchmark_name} overall, but it bounced too much during the "
                    f"latest {benchmark_name} rebound."
                ),
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        if short_entry is None:
            return SignalResult(
                action="HOLD",
                reason="Short setup is present, but price is not bouncing into VWAP, EMA, or resistance.",
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )

        stop_anchor = _short_stop_anchor(
            latest=latest,
            resistance=nearest_resistance,
            session_vwap=session_vwap,
            ema_value=ema_value,
        )
        stop_loss = stop_anchor * (1 + stop_buffer_percent / 100)
        risk = stop_loss - price
        if risk <= 0:
            return SignalResult(
                action="HOLD",
                reason="Short setup was found, but the stop placement did not leave positive risk.",
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        take_profit_2r = price - risk * take_profit_r_multiple
        major_level = nearest_support.price if nearest_support is not None and nearest_support.price < price else None
        take_profit = max(take_profit_2r, major_level) if major_level is not None else take_profit_2r
        raw_payload.update(
            {
                "trigger_level": {"name": short_entry[0], "price": short_entry[1]},
                "entry_reference": {"name": short_entry[0], "price": short_entry[1]},
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "take_profit_2r": take_profit_2r,
                "major_level_price": major_level,
                "risk": risk,
            }
        )
        return SignalResult(
            action="SELL",
            reason=(
                f"SELL on relative weakness vs {benchmark_name}: {_format_percent(asset_move_percent)}% vs "
                f"{_format_percent(benchmark_move_percent)}% over {comparison_bars} candles, "
                f"RVOL {_format_percent(relative_volume)}x, entry at {short_entry[0]} "
                f"{_format_strategy_price(short_entry[1])}. SL {_format_strategy_price(stop_loss)}, "
                f"TP {_format_strategy_price(take_profit)}."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    return SignalResult(
        action="HOLD",
        reason=(
            f"Relative strength gap {_format_percent(relative_strength_gap)}% is smaller than the "
            f"{_format_percent(minimum_relative_strength_percent)}% threshold."
        ),
        candle_timestamp=latest_timestamp,
        price=price,
        raw_payload=raw_payload,
    )


def evaluate_ema_trend_pullback(
    candles: list[ProjectXMarketCandle],
    *,
    fast_period: int,
    slow_period: int,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    effective_fast_period, effective_slow_period = _normalized_strategy_period_values(
        _STRATEGY_EMA_TREND_PULLBACK,
        fast_period=fast_period,
        slow_period=slow_period,
    )
    _validate_strategy_periods(effective_fast_period, effective_slow_period)
    params = _normalize_strategy_params(_STRATEGY_EMA_TREND_PULLBACK, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    rsi_period = int(params["rsi_period"])
    volume_average_period = int(params["volume_average_period"])
    swing_lookback_bars = int(params["swing_lookback_bars"])
    long_rsi_min = float(params["long_rsi_min"])
    long_rsi_max = float(params["long_rsi_max"])
    short_rsi_min = float(params["short_rsi_min"])
    short_rsi_max = float(params["short_rsi_max"])
    partial_r_multiple = float(params["partial_take_profit_r_multiple"])
    final_r_multiple = float(params["final_take_profit_r_multiple"])
    minimum_required = max(effective_slow_period, rsi_period + 1, volume_average_period + 1, swing_lookback_bars)
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_EMA_TREND_PULLBACK,
        "settings": params,
        "fast_period": effective_fast_period,
        "slow_period": effective_slow_period,
        "closed_count": len(closed),
    }
    if len(closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {minimum_required} closed candles for the EMA trend pullback setup; "
                f"found {len(closed)}."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    assert latest is not None
    closes = _candle_close_values(closed)
    fast_ema = _ema_series(closes, effective_fast_period)
    slow_ema = _ema_series(closes, effective_slow_period)
    latest_fast_ema = fast_ema[-1]
    latest_slow_ema = slow_ema[-1]
    if any(value is None for value in [latest_fast_ema, latest_slow_ema]):
        return SignalResult(
            action="HOLD",
            reason="EMA series is not fully initialized for the latest closed candle.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    latest_open = float(latest.open_price)
    latest_high = float(latest.high_price)
    latest_low = float(latest.low_price)
    latest_close = float(latest.close_price)
    latest_volume = float(latest.volume or 0.0)
    fast_ema_value = float(latest_fast_ema)
    slow_ema_value = float(latest_slow_ema)
    latest_rsi = _rsi_series(closes, period=rsi_period)[-1]
    recent_window = closed[-swing_lookback_bars:]
    recent_swing_low = min(float(candle.low_price) for candle in recent_window)
    recent_swing_high = max(float(candle.high_price) for candle in recent_window)
    previous_volumes = [float(candle.volume or 0.0) for candle in closed[-volume_average_period - 1 : -1]]
    average_volume = _average(previous_volumes)
    volume_ratio = latest_volume / average_volume if average_volume > 0 else None
    touches_fast_ema = latest_low <= fast_ema_value <= latest_high
    is_bullish_candle = latest_close > latest_open
    is_bearish_candle = latest_close < latest_open
    long_trend = latest_close > fast_ema_value > slow_ema_value
    short_trend = latest_close < fast_ema_value < slow_ema_value
    long_rsi_ok = latest_rsi is not None and long_rsi_min <= latest_rsi <= long_rsi_max
    short_rsi_ok = latest_rsi is not None and short_rsi_min <= latest_rsi <= short_rsi_max
    volume_above_average = latest_volume > average_volume if average_volume > 0 else False

    raw_payload.update(
        {
            "fast_ema": fast_ema_value,
            "slow_ema": slow_ema_value,
            "rsi": latest_rsi,
            "average_volume": average_volume,
            "volume_ratio": volume_ratio,
            "latest_candle": {
                "timestamp": _as_utc(latest.candle_timestamp).isoformat(),
                "open": latest_open,
                "high": latest_high,
                "low": latest_low,
                "close": latest_close,
                "volume": latest_volume,
            },
            "recent_swing_low": recent_swing_low,
            "recent_swing_high": recent_swing_high,
            "conditions": {
                "touches_fast_ema": touches_fast_ema,
                "is_bullish_candle": is_bullish_candle,
                "is_bearish_candle": is_bearish_candle,
                "long_trend": long_trend,
                "short_trend": short_trend,
                "long_rsi_ok": long_rsi_ok,
                "short_rsi_ok": short_rsi_ok,
                "volume_above_average": volume_above_average,
            },
        }
    )

    if latest_rsi is None:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {rsi_period + 1} closes to calculate RSI.",
            candle_timestamp=latest_timestamp,
            price=latest_close,
            raw_payload=raw_payload,
        )

    if average_volume <= 0:
        return SignalResult(
            action="HOLD",
            reason="Average volume is not positive, so the pullback volume filter cannot be evaluated.",
            candle_timestamp=latest_timestamp,
            price=latest_close,
            raw_payload=raw_payload,
        )

    if long_trend and touches_fast_ema and is_bullish_candle and long_rsi_ok and volume_above_average:
        stop_loss = min(recent_swing_low, slow_ema_value)
        risk = latest_close - stop_loss
        raw_payload.update(
            {
                "direction": "long",
                "entry_price": latest_close,
                "trigger_level": {
                    "kind": "ema_pullback",
                    "period": effective_fast_period,
                    "price": fast_ema_value,
                    "candle_touched": True,
                },
                "stop_reference": {
                    "swing_low": recent_swing_low,
                    "slow_ema": slow_ema_value,
                    "selected_anchor": stop_loss,
                },
            }
        )
        if risk <= 0:
            raw_payload["risk"] = risk
            return SignalResult(
                action="HOLD",
                reason="Long pullback conditions matched, but the stop anchor did not leave positive risk.",
                candle_timestamp=latest_timestamp,
                price=latest_close,
                raw_payload=raw_payload,
            )

        partial_take_profit = latest_close + risk * partial_r_multiple
        final_take_profit = latest_close + risk * final_r_multiple
        raw_payload.update(
            {
                "stop_loss": stop_loss,
                "risk": risk,
                "partial_take_profit": partial_take_profit,
                "take_profit": final_take_profit,
                "final_take_profit": final_take_profit,
            }
        )
        return SignalResult(
            action="BUY",
            reason=(
                f"BUY {effective_fast_period}/{effective_slow_period} EMA trend pullback. "
                f"RSI {latest_rsi:.1f}, volume {volume_ratio:.2f}x average, touch at "
                f"{_format_strategy_price(fast_ema_value)}. SL {_format_strategy_price(stop_loss)}, "
                f"TP1 {_format_strategy_price(partial_take_profit)} ({partial_r_multiple:g}R), "
                f"TP2 {_format_strategy_price(final_take_profit)} ({final_r_multiple:g}R)."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_close,
            raw_payload=raw_payload,
        )

    if short_trend and touches_fast_ema and is_bearish_candle and short_rsi_ok and volume_above_average:
        stop_loss = max(recent_swing_high, slow_ema_value)
        risk = stop_loss - latest_close
        raw_payload.update(
            {
                "direction": "short",
                "entry_price": latest_close,
                "trigger_level": {
                    "kind": "ema_pullback",
                    "period": effective_fast_period,
                    "price": fast_ema_value,
                    "candle_touched": True,
                },
                "stop_reference": {
                    "swing_high": recent_swing_high,
                    "slow_ema": slow_ema_value,
                    "selected_anchor": stop_loss,
                },
            }
        )
        if risk <= 0:
            raw_payload["risk"] = risk
            return SignalResult(
                action="HOLD",
                reason="Short pullback conditions matched, but the stop anchor did not leave positive risk.",
                candle_timestamp=latest_timestamp,
                price=latest_close,
                raw_payload=raw_payload,
            )

        partial_take_profit = latest_close - risk * partial_r_multiple
        final_take_profit = latest_close - risk * final_r_multiple
        raw_payload.update(
            {
                "stop_loss": stop_loss,
                "risk": risk,
                "partial_take_profit": partial_take_profit,
                "take_profit": final_take_profit,
                "final_take_profit": final_take_profit,
            }
        )
        return SignalResult(
            action="SELL",
            reason=(
                f"SELL {effective_fast_period}/{effective_slow_period} EMA trend pullback. "
                f"RSI {latest_rsi:.1f}, volume {volume_ratio:.2f}x average, touch at "
                f"{_format_strategy_price(fast_ema_value)}. SL {_format_strategy_price(stop_loss)}, "
                f"TP1 {_format_strategy_price(partial_take_profit)} ({partial_r_multiple:g}R), "
                f"TP2 {_format_strategy_price(final_take_profit)} ({final_r_multiple:g}R)."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_close,
            raw_payload=raw_payload,
        )

    return SignalResult(
        action="HOLD",
        reason=(
            f"No {effective_fast_period}/{effective_slow_period} EMA trend pullback setup on the latest closed candle. "
            "Trend, EMA touch, RSI range, candle direction, or volume confirmation was not aligned."
        ),
        candle_timestamp=latest_timestamp,
        price=latest_close,
        raw_payload=raw_payload,
    )


def evaluate_fvg_sweep_mss(
    *,
    fvg_candles: Sequence[ProjectXMarketCandle],
    structure_candles: Sequence[ProjectXMarketCandle],
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_FVG_SWEEP_MSS, strategy_params)
    fvg_closed = _closed_candles(fvg_candles)
    structure_closed = _closed_candles(structure_candles)
    latest = structure_closed[-1] if structure_closed else (fvg_closed[-1] if fvg_closed else None)
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    swing_window = int(params["swing_window"])
    minimum_structure = max(5, swing_window + 2)
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_FVG_SWEEP_MSS,
        "settings": params,
        "closed_counts": {
            "fvg": len(fvg_closed),
            "structure": len(structure_closed),
        },
        "timeframes": {
            "fvg": _candles_timeframe_label(fvg_closed),
            "structure": _candles_timeframe_label(structure_closed),
        },
    }

    if len(fvg_closed) < 3 or len(structure_closed) < minimum_structure:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least 3 FVG candles and {minimum_structure} structure candles; "
                f"found {len(fvg_closed)} and {len(structure_closed)}."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    gaps = _detect_fair_value_gaps(fvg_closed)
    raw_payload["fvg_count"] = len(gaps)
    if not gaps:
        return SignalResult(
            action="HOLD",
            reason="No bullish or bearish fair value gaps were detected in the current lookback window.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    swing_levels = _detect_support_resistance_levels(structure_closed, timeframe="LTF", window_size=swing_window)
    supports = [level for level in swing_levels if level.side == "support"]
    resistances = [level for level in swing_levels if level.side == "resistance"]
    raw_payload["swing_levels"] = {
        "supports": [_serialize_support_resistance_level(level) for level in supports],
        "resistances": [_serialize_support_resistance_level(level) for level in resistances],
    }

    first_hold: SignalResult | None = None
    for gap in reversed(gaps):
        candidate, triggered = _evaluate_single_fvg_gap(
            gap=gap,
            fvg_closed=fvg_closed,
            structure_closed=structure_closed,
            supports=supports,
            resistances=resistances,
            params=params,
            base_payload=raw_payload,
        )
        if candidate is None:
            continue
        if triggered:
            return candidate
        if first_hold is None:
            first_hold = candidate

    if first_hold is not None:
        return first_hold

    return SignalResult(
        action="HOLD",
        reason="No active FVG sweep + structure-shift setup is ready on the latest closed candle.",
        candle_timestamp=latest_timestamp,
        price=latest_price,
        raw_payload=raw_payload,
    )


def _evaluate_single_fvg_gap(
    *,
    gap: FairValueGapZone,
    fvg_closed: Sequence[ProjectXMarketCandle],
    structure_closed: Sequence[ProjectXMarketCandle],
    supports: list[SupportResistanceLevel],
    resistances: list[SupportResistanceLevel],
    params: dict[str, Any],
    base_payload: dict[str, Any],
) -> tuple[SignalResult | None, bool]:
    latest = structure_closed[-1] if structure_closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    gap_payload = {
        **base_payload,
        "fvg": _serialize_fair_value_gap(gap),
    }
    invalidation_candle = _find_fvg_invalidation_candle(
        candles=fvg_closed,
        gap=gap,
        volume_lookback_bars=int(params["volume_lookback_bars"]),
        strong_volume_multiplier=float(params["strong_volume_multiplier"]),
    )
    if invalidation_candle is not None and latest_timestamp is not None:
        invalidation_timestamp = _as_utc(invalidation_candle.candle_timestamp)
        if invalidation_timestamp <= latest_timestamp:
            gap_payload["invalidation_candle"] = _serialize_strategy_candle(invalidation_candle)
            return (
                SignalResult(
                    action="HOLD",
                    reason=(
                        f"{gap.side.title()} FVG {_format_strategy_price(gap.lower_price)}-"
                        f"{_format_strategy_price(gap.upper_price)} was invalidated by a strong-volume body close through the zone."
                    ),
                    candle_timestamp=latest_timestamp,
                    price=latest_price,
                    raw_payload=gap_payload,
                ),
                False,
            )

    structure_start_index = _first_candle_index_after_timestamp(
        structure_closed,
        gap.timestamp,
    )
    if structure_start_index is None:
        return (
            SignalResult(
                action="HOLD",
                reason=(
                    f"{gap.side.title()} FVG {_format_strategy_price(gap.lower_price)}-"
                    f"{_format_strategy_price(gap.upper_price)} is fresh; waiting for lower-timeframe reaction candles."
                ),
                candle_timestamp=latest_timestamp,
                price=latest_price,
                raw_payload=gap_payload,
            ),
            False,
        )

    recent_swing_max_age = max(6, int(params["swing_window"]) * 4)
    sweep_index: int | None = None
    sweep_level: SupportResistanceLevel | None = None
    structure_level: SupportResistanceLevel | None = None
    touched_gap = False

    mmap_open_prices = _mmap_price_values(structure_closed, "open_nano_values")
    mmap_high_prices = _mmap_price_values(structure_closed, "high_nano_values")
    mmap_low_prices = _mmap_price_values(structure_closed, "low_nano_values")
    mmap_close_prices = _mmap_price_values(structure_closed, "close_nano_values")
    mmap_ohlc = (
        mmap_open_prices,
        mmap_high_prices,
        mmap_low_prices,
        mmap_close_prices,
    )
    has_mmap_ohlc = all(values is not None for values in mmap_ohlc)
    if has_mmap_ohlc:
        assert mmap_high_prices is not None
        assert mmap_low_prices is not None
        intersecting = np.flatnonzero(
            (mmap_high_prices[structure_start_index:] >= gap.lower_price)
            & (mmap_low_prices[structure_start_index:] <= gap.upper_price)
        )
        candidate_indexes: Iterable[int] = (
            int(relative_index) + structure_start_index
            for relative_index in reversed(intersecting)
        )
    else:
        candidate_indexes = range(
            len(structure_closed) - 1,
            structure_start_index - 1,
            -1,
        )

    for index in candidate_indexes:
        if not has_mmap_ohlc:
            candle = structure_closed[index]
            if not _candle_intersects_fvg(candle, gap):
                continue
        else:
            candle = None
        touched_gap = True
        if gap.side == "bullish":
            level = _latest_prior_swing(
                levels=supports,
                before_index=index,
                max_age=recent_swing_max_age,
            )
            candle_low = (
                float(mmap_low_prices[index])
                if mmap_low_prices is not None
                else float(candle.low_price)
            )
            if level is None or candle_low >= level.price:
                continue
            rejected = (
                _has_rejection_wick_values(
                    open_price=float(mmap_open_prices[index]),
                    high_price=float(mmap_high_prices[index]),
                    low_price=candle_low,
                    close_price=float(mmap_close_prices[index]),
                    side="bullish",
                    gap=gap,
                    reference_price=level.price,
                )
                if mmap_open_prices is not None
                and mmap_high_prices is not None
                and mmap_close_prices is not None
                else _has_rejection_wick(
                    candle,
                    side="bullish",
                    gap=gap,
                    reference_price=level.price,
                )
            )
            if not rejected:
                continue
            opposing = _latest_prior_swing(levels=resistances, before_index=index)
            fallback = _fallback_structure_level(structure_closed, start_index=structure_start_index, end_index=index, side="bullish")
        else:
            level = _latest_prior_swing(
                levels=resistances,
                before_index=index,
                max_age=recent_swing_max_age,
            )
            candle_high = (
                float(mmap_high_prices[index])
                if mmap_high_prices is not None
                else float(candle.high_price)
            )
            if level is None or candle_high <= level.price:
                continue
            rejected = (
                _has_rejection_wick_values(
                    open_price=float(mmap_open_prices[index]),
                    high_price=candle_high,
                    low_price=float(mmap_low_prices[index]),
                    close_price=float(mmap_close_prices[index]),
                    side="bearish",
                    gap=gap,
                    reference_price=level.price,
                )
                if mmap_open_prices is not None
                and mmap_low_prices is not None
                and mmap_close_prices is not None
                else _has_rejection_wick(
                    candle,
                    side="bearish",
                    gap=gap,
                    reference_price=level.price,
                )
            )
            if not rejected:
                continue
            opposing = _latest_prior_swing(levels=supports, before_index=index)
            fallback = _fallback_structure_level(structure_closed, start_index=structure_start_index, end_index=index, side="bearish")
        sweep_index = index
        sweep_level = level
        structure_level = opposing or fallback
        if structure_level is not None:
            break

    if sweep_index is None or sweep_level is None or structure_level is None:
        if touched_gap:
            reason = (
                f"{gap.side.title()} FVG {_format_strategy_price(gap.lower_price)}-{_format_strategy_price(gap.upper_price)} "
                "was tapped, but no sweep-and-rejection candle has confirmed yet."
            )
        else:
            reason = (
                f"Waiting for price to trade back into {gap.side} FVG "
                f"{_format_strategy_price(gap.lower_price)}-{_format_strategy_price(gap.upper_price)}."
            )
        return (
            SignalResult(
                action="HOLD",
                reason=reason,
                candle_timestamp=latest_timestamp,
                price=latest_price,
                raw_payload=gap_payload,
            ),
            False,
        )

    gap_payload.update(
        {
            "sweep_level": _serialize_support_resistance_level(sweep_level),
            "structure_level": _serialize_support_resistance_level(structure_level),
            "sweep_candle": _serialize_strategy_candle(structure_closed[sweep_index]),
        }
    )

    breakout_index = _find_fvg_structure_break_index(
        candles=structure_closed,
        sweep_index=sweep_index,
        structure_level=structure_level,
        side=gap.side,
    )
    if breakout_index is None:
        return (
            SignalResult(
                action="HOLD",
                reason=(
                    f"{gap.side.title()} FVG sweep confirmed. Waiting for a lower-timeframe break "
                    f"{'above' if gap.side == 'bullish' else 'below'} {_format_strategy_price(structure_level.price)}."
                ),
                candle_timestamp=latest_timestamp,
                price=latest_price,
                raw_payload=gap_payload,
            ),
            False,
        )

    gap_payload["breakout_candle"] = _serialize_strategy_candle(structure_closed[breakout_index])
    if breakout_index != len(structure_closed) - 1:
        return (
            SignalResult(
                action="HOLD",
                reason=(
                    f"{gap.side.title()} FVG setup already broke structure at "
                    f"{_format_strategy_price(structure_level.price)} before the latest candle; waiting for a fresh setup."
                ),
                candle_timestamp=latest_timestamp,
                price=latest_price,
                raw_payload=gap_payload,
            ),
            False,
        )

    entry_price = float(structure_closed[breakout_index].close_price)
    stop_buffer_percent = float(params["stop_buffer_percent"])
    if gap.side == "bullish":
        action = "BUY"
        sweep_extreme = float(structure_closed[sweep_index].low_price)
        stop_loss = sweep_extreme * (1 - stop_buffer_percent / 100)
        risk = entry_price - stop_loss
        target_2r = entry_price + risk * 2
        target_3r = entry_price + risk * 3
        next_liquidity = _next_fvg_liquidity_target(levels=resistances, entry_price=entry_price, side="bullish")
    else:
        action = "SELL"
        sweep_extreme = float(structure_closed[sweep_index].high_price)
        stop_loss = sweep_extreme * (1 + stop_buffer_percent / 100)
        risk = stop_loss - entry_price
        target_2r = entry_price - risk * 2
        target_3r = entry_price - risk * 3
        next_liquidity = _next_fvg_liquidity_target(levels=supports, entry_price=entry_price, side="bearish")

    if risk <= 0:
        return (
            SignalResult(
                action="HOLD",
                reason="FVG sweep + structure shift triggered, but the calculated risk was not positive.",
                candle_timestamp=latest_timestamp,
                price=entry_price,
                raw_payload=gap_payload,
            ),
            False,
        )

    selected_target_mode = str(params["target_mode"])
    take_profit = target_2r
    effective_target_mode = _FVG_TARGET_MODE_2R
    if selected_target_mode == _FVG_TARGET_MODE_3R:
        take_profit = target_3r
        effective_target_mode = _FVG_TARGET_MODE_3R
    elif selected_target_mode == _FVG_TARGET_MODE_NEXT_LIQUIDITY and next_liquidity is not None:
        take_profit = next_liquidity
        effective_target_mode = _FVG_TARGET_MODE_NEXT_LIQUIDITY

    gap_payload.update(
        {
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
            "selected_target_mode": effective_target_mode,
            "targets": {
                "2r": target_2r,
                "3r": target_3r,
                "next_liquidity": next_liquidity,
            },
        }
    )
    reason = (
        f"{action} after {gap.side} FVG reaction, liquidity sweep, and structure break "
        f"{'above' if gap.side == 'bullish' else 'below'} {_format_strategy_price(structure_level.price)}. "
        f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)} ({effective_target_mode})."
    )
    return (
        SignalResult(
            action=action,
            reason=reason,
            candle_timestamp=latest_timestamp,
            price=entry_price,
            raw_payload=gap_payload,
        ),
        True,
    )


_NANO_PRICE_SCALE = 1_000_000_000


def _mmap_replay_array(candles: Any, attribute: str) -> np.ndarray | None:
    """Return a verified zero-copy replay column without affecting live inputs."""

    if not (
        getattr(candles, "_topsignal_mmap_backed", False)
        and getattr(candles, "_topsignal_verified_replay", False)
    ):
        return None
    try:
        values = getattr(candles, attribute)
    except (AttributeError, RuntimeError, ValueError):
        return None
    if not isinstance(values, np.ndarray) or values.ndim != 1:
        return None
    if len(values) != len(candles):
        return None
    return values


def _mmap_price_values(candles: Any, attribute: str) -> np.ndarray | None:
    nano_values = _mmap_replay_array(candles, attribute)
    if nano_values is None:
        return None
    cache = _sequence_indicator_cache(candles)
    cache_key = ("mmap_price_values", attribute)
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached
    values = nano_values.astype(np.float64, copy=False) / _NANO_PRICE_SCALE
    if cache is not None:
        cache[cache_key] = values
    return values


def _datetime_from_epoch_ns(value: int) -> datetime:
    seconds, nanos = divmod(int(value), _NANO_PRICE_SCALE)
    return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(
        microsecond=nanos // 1_000
    )


def _datetime_to_epoch_ns(value: datetime) -> int:
    normalized = _as_utc(value)
    return (
        int(normalized.timestamp()) * _NANO_PRICE_SCALE
        + normalized.microsecond * 1_000
    )


def _first_candle_index_after_timestamp(
    candles: Sequence[ProjectXMarketCandle],
    timestamp: datetime,
) -> int | None:
    start_ns = _mmap_replay_array(candles, "start_ns")
    if start_ns is not None:
        # Candle proxies expose Python datetimes at microsecond precision. Skip
        # the rest of the matching microsecond so the array path has identical
        # ``datetime > timestamp`` semantics even for nanosecond source data.
        first_later_microsecond_ns = (
            _datetime_to_epoch_ns(timestamp) + 1_000
        )
        index = int(
            np.searchsorted(
                start_ns,
                first_later_microsecond_ns,
                side="left",
            )
        )
        return index if index < len(candles) else None
    return next(
        (
            index
            for index, candle in enumerate(candles)
            if _as_utc(candle.candle_timestamp) > timestamp
        ),
        None,
    )


def _detect_fair_value_gaps(candles: Sequence[ProjectXMarketCandle]) -> list[FairValueGapZone]:
    high_nano = _mmap_replay_array(candles, "high_nano_values")
    low_nano = _mmap_replay_array(candles, "low_nano_values")
    start_ns = _mmap_replay_array(candles, "start_ns")
    if high_nano is not None and low_nano is not None and start_ns is not None:
        if len(candles) < 3:
            return []
        bullish = low_nano[2:] > high_nano[:-2]
        bearish = high_nano[2:] < low_nano[:-2]
        gaps: list[FairValueGapZone] = []
        for relative_index in np.flatnonzero(bullish | bearish):
            offset = int(relative_index)
            index = offset + 2
            timestamp = _datetime_from_epoch_ns(int(start_ns[index]))
            if bool(bullish[offset]):
                gaps.append(
                    FairValueGapZone(
                        side="bullish",
                        lower_price=int(high_nano[index - 2]) / _NANO_PRICE_SCALE,
                        upper_price=int(low_nano[index]) / _NANO_PRICE_SCALE,
                        timestamp=timestamp,
                        source_index=index,
                    )
                )
            if bool(bearish[offset]):
                gaps.append(
                    FairValueGapZone(
                        side="bearish",
                        lower_price=int(high_nano[index]) / _NANO_PRICE_SCALE,
                        upper_price=int(low_nano[index - 2]) / _NANO_PRICE_SCALE,
                        timestamp=timestamp,
                        source_index=index,
                    )
                )
        return gaps

    gaps: list[FairValueGapZone] = []
    for index in range(2, len(candles)):
        left = candles[index - 2]
        right = candles[index]
        left_high = float(left.high_price)
        left_low = float(left.low_price)
        right_high = float(right.high_price)
        right_low = float(right.low_price)
        timestamp = _as_utc(right.candle_timestamp)

        if right_low > left_high:
            gaps.append(
                FairValueGapZone(
                    side="bullish",
                    lower_price=left_high,
                    upper_price=right_low,
                    timestamp=timestamp,
                    source_index=index,
                )
            )
        if right_high < left_low:
            gaps.append(
                FairValueGapZone(
                    side="bearish",
                    lower_price=right_high,
                    upper_price=left_low,
                    timestamp=timestamp,
                    source_index=index,
                )
            )
    return gaps


def _find_fvg_invalidation_candle(
    *,
    candles: Sequence[ProjectXMarketCandle],
    gap: FairValueGapZone,
    volume_lookback_bars: int,
    strong_volume_multiplier: float,
) -> ProjectXMarketCandle | None:
    open_prices = _mmap_price_values(candles, "open_nano_values")
    close_prices = _mmap_price_values(candles, "close_nano_values")
    volumes = _mmap_replay_array(candles, "volume_values")
    if open_prices is not None and close_prices is not None and volumes is not None:
        first_index = gap.source_index + 1
        if first_index >= len(candles):
            return None
        if gap.side == "bullish":
            closes_through = (
                np.maximum(open_prices[first_index:], close_prices[first_index:])
                < gap.lower_price
            )
        else:
            closes_through = (
                np.minimum(open_prices[first_index:], close_prices[first_index:])
                > gap.upper_price
            )
        cache = _sequence_indicator_cache(candles)
        cache_key = ("fvg_strong_volume", volume_lookback_bars, strong_volume_multiplier)
        strong = cache.get(cache_key) if cache is not None else None
        if strong is None:
            # Every gap in this window uses the same prior-volume threshold.
            # Keep the scalar arithmetic/order, but calculate it only once.
            volume_values = [float(int(value)) for value in volumes]
            strong = np.zeros(len(candles), dtype=bool)
            for index in range(1, len(candles)):
                prior = [value for value in volume_values[max(0, index - volume_lookback_bars):index] if value > 0]
                average = _average(prior) if prior else 0.0
                strong[index] = average > 0 and volume_values[index] >= average * strong_volume_multiplier
            if cache is not None:
                cache[cache_key] = strong
        matches = np.flatnonzero(closes_through & strong[first_index:])
        if matches.size:
            return candles[first_index + int(matches[0])]
        return None

    for index in range(gap.source_index + 1, len(candles)):
        candle = candles[index]
        if not _full_body_closes_through_fvg(candle, gap):
            continue
        start = max(0, index - volume_lookback_bars)
        prior_volumes = [float(row.volume) for row in candles[start:index] if float(row.volume) > 0]
        average_volume = _average(prior_volumes) if prior_volumes else 0.0
        if average_volume <= 0:
            continue
        if float(candle.volume) >= average_volume * strong_volume_multiplier:
            return candle
    return None


def _latest_prior_swing(
    *,
    levels: list[SupportResistanceLevel],
    before_index: int,
    max_age: int | None = None,
) -> SupportResistanceLevel | None:
    for level in reversed(levels):
        if level.source_index >= before_index:
            continue
        if max_age is not None and before_index - level.source_index > max_age:
            continue
        return level
    return None


def _fallback_structure_level(
    candles: Sequence[ProjectXMarketCandle],
    *,
    start_index: int,
    end_index: int,
    side: str,
) -> SupportResistanceLevel | None:
    if end_index <= start_index:
        return None
    high_nano = _mmap_replay_array(candles, "high_nano_values")
    low_nano = _mmap_replay_array(candles, "low_nano_values")
    start_ns = _mmap_replay_array(candles, "start_ns")
    if high_nano is not None and low_nano is not None and start_ns is not None:
        if side == "bullish":
            relative_index = int(np.argmax(high_nano[start_index:end_index]))
            source_index = start_index + relative_index
            price = int(high_nano[source_index]) / _NANO_PRICE_SCALE
            side_name = "resistance"
        else:
            relative_index = int(np.argmin(low_nano[start_index:end_index]))
            source_index = start_index + relative_index
            price = int(low_nano[source_index]) / _NANO_PRICE_SCALE
            side_name = "support"
        return SupportResistanceLevel(
            side=side_name,
            price=price,
            timestamp=_datetime_from_epoch_ns(int(start_ns[source_index])),
            timeframe="LTF-fallback",
            source_index=source_index,
            score=0.0,
        )
    window = candles[start_index:end_index]
    if not window:
        return None
    if side == "bullish":
        price = max(float(candle.high_price) for candle in window)
        side_name = "resistance"
    else:
        price = min(float(candle.low_price) for candle in window)
        side_name = "support"
    source_index = next(
        index
        for index in range(start_index, end_index)
        if (
            side == "bullish"
            and float(candles[index].high_price) == price
        ) or (
            side == "bearish"
            and float(candles[index].low_price) == price
        )
    )
    return SupportResistanceLevel(
        side=side_name,
        price=price,
        timestamp=_as_utc(candles[source_index].candle_timestamp),
        timeframe="LTF-fallback",
        source_index=source_index,
        score=0.0,
    )


def _find_fvg_structure_break_index(
    *,
    candles: Sequence[ProjectXMarketCandle],
    sweep_index: int,
    structure_level: SupportResistanceLevel,
    side: str,
) -> int | None:
    if sweep_index >= len(candles) - 1:
        return None
    close_prices = _mmap_price_values(candles, "close_nano_values")
    if close_prices is not None:
        first_index = max(1, sweep_index + 1)
        previous = close_prices[first_index - 1 : len(candles) - 1]
        current = close_prices[first_index:]
        if side == "bullish":
            breaks = (previous <= structure_level.price) & (
                current > structure_level.price
            )
        else:
            breaks = (previous >= structure_level.price) & (
                current < structure_level.price
            )
        matches = np.flatnonzero(breaks)
        return first_index + int(matches[0]) if len(matches) else None
    for index in range(max(1, sweep_index + 1), len(candles)):
        previous_close = float(candles[index - 1].close_price)
        current_close = float(candles[index].close_price)
        if side == "bullish":
            if previous_close <= structure_level.price and current_close > structure_level.price:
                return index
        else:
            if previous_close >= structure_level.price and current_close < structure_level.price:
                return index
    return None


def _next_fvg_liquidity_target(
    *,
    levels: list[SupportResistanceLevel],
    entry_price: float,
    side: str,
) -> float | None:
    if side == "bullish":
        candidates = [level.price for level in levels if level.price > entry_price]
        return min(candidates) if candidates else None
    candidates = [level.price for level in levels if level.price < entry_price]
    return max(candidates) if candidates else None


def _candle_intersects_fvg(candle: ProjectXMarketCandle, gap: FairValueGapZone) -> bool:
    return float(candle.high_price) >= gap.lower_price and float(candle.low_price) <= gap.upper_price


def _full_body_closes_through_fvg(candle: ProjectXMarketCandle, gap: FairValueGapZone) -> bool:
    open_price = float(candle.open_price)
    close_price = float(candle.close_price)
    body_low = min(open_price, close_price)
    body_high = max(open_price, close_price)
    if gap.side == "bullish":
        return body_high < gap.lower_price
    return body_low > gap.upper_price


def _has_rejection_wick(
    candle: ProjectXMarketCandle,
    *,
    side: str,
    gap: FairValueGapZone,
    reference_price: float,
) -> bool:
    return _has_rejection_wick_values(
        open_price=float(candle.open_price),
        close_price=float(candle.close_price),
        high_price=float(candle.high_price),
        low_price=float(candle.low_price),
        side=side,
        gap=gap,
        reference_price=reference_price,
    )


def _has_rejection_wick_values(
    *,
    open_price: float,
    high_price: float,
    low_price: float,
    close_price: float,
    side: str,
    gap: FairValueGapZone,
    reference_price: float,
) -> bool:
    body = abs(close_price - open_price)
    candle_range = high_price - low_price
    if candle_range <= 0:
        return False
    if side == "bullish":
        lower_wick = min(open_price, close_price) - low_price
        upper_wick = high_price - max(open_price, close_price)
        return (
            close_price > reference_price
            and close_price >= gap.lower_price
            and lower_wick >= max(body, candle_range * 0.35)
            and lower_wick > upper_wick
        )
    upper_wick = high_price - max(open_price, close_price)
    lower_wick = min(open_price, close_price) - low_price
    return (
        close_price < reference_price
        and close_price <= gap.upper_price
        and upper_wick >= max(body, candle_range * 0.35)
        and upper_wick > lower_wick
    )


def _serialize_fair_value_gap(gap: FairValueGapZone) -> dict[str, Any]:
    return {
        "side": gap.side,
        "lower_price": gap.lower_price,
        "upper_price": gap.upper_price,
        "timestamp": gap.timestamp.isoformat(),
        "source_index": gap.source_index,
    }


def _serialize_strategy_candle(candle: ProjectXMarketCandle) -> dict[str, Any]:
    return {
        "timestamp": _as_utc(candle.candle_timestamp).isoformat(),
        "open": float(candle.open_price),
        "high": float(candle.high_price),
        "low": float(candle.low_price),
        "close": float(candle.close_price),
        "volume": float(candle.volume),
    }


def evaluate_pullback_trap_reversal(
    candles: list[ProjectXMarketCandle],
    *,
    fast_period: int,
    slow_period: int,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    _validate_strategy_periods(fast_period, slow_period)
    params = _normalize_strategy_params(_STRATEGY_PULLBACK_TRAP_REVERSAL, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None

    pullback_lookback_bars = int(params["pullback_lookback_bars"])
    micro_level_window = int(params["micro_level_window"])
    volume_baseline_bars = int(params["volume_baseline_bars"])
    volume_spike_multiple = float(params["volume_spike_multiple"])
    wick_to_body_ratio_min = float(params["wick_to_body_ratio_min"])
    stop_buffer_percent = float(params["stop_buffer_percent"])
    reward_multiple = float(params["take_profit_r_multiple"])
    trend_confirmation_bars = int(params["trend_confirmation_bars"])
    min_countertrend_bars = int(params["min_countertrend_bars"])
    pullback_range_multiplier = float(params["pullback_range_multiplier"])
    prior_swing_window = int(params["prior_swing_window"])

    minimum_required = max(
        slow_period + trend_confirmation_bars,
        volume_baseline_bars + pullback_lookback_bars + 1,
        prior_swing_window + pullback_lookback_bars + 1,
    )
    if len(closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {minimum_required} closed candles; found {len(closed)}.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload={
                "strategy_type": _STRATEGY_PULLBACK_TRAP_REVERSAL,
                "settings": params,
                "closed_count": len(closed),
                "fast_period": fast_period,
                "slow_period": slow_period,
            },
        )

    closes = _candle_close_values(closed)
    fast_ema = _ema_series(closes, fast_period)
    slow_ema = _ema_series(closes, slow_period)
    trend_direction = _determine_pullback_trap_trend_direction(
        fast_ema=fast_ema,
        slow_ema=slow_ema,
        closes=closes,
        confirmation_bars=trend_confirmation_bars,
    )
    latest = closed[-1]
    latest_open = float(latest.open_price)
    latest_high = float(latest.high_price)
    latest_low = float(latest.low_price)
    latest_close = float(latest.close_price)
    latest_volume = float(latest.volume or 0.0)
    candle_range = max(latest_high - latest_low, 0.0)
    body = abs(latest_close - latest_open)
    wick_reference = max(body, candle_range * 0.1, 1e-9)
    lower_wick = max(min(latest_open, latest_close) - latest_low, 0.0)
    upper_wick = max(latest_high - max(latest_open, latest_close), 0.0)

    pullback_window = closed[-pullback_lookback_bars - 1 : -1]
    prior_context = closed[-(prior_swing_window + pullback_lookback_bars + 1) : -(pullback_lookback_bars + 1)]
    volume_window = closed[-volume_baseline_bars - 1 : -1]
    baseline_window = closed[-(volume_baseline_bars + pullback_lookback_bars + 1) : -(pullback_lookback_bars + 1)]
    pullback_high = max(float(candle.high_price) for candle in pullback_window)
    pullback_low = min(float(candle.low_price) for candle in pullback_window)
    pullback_span = pullback_high - pullback_low
    average_range = _average([float(candle.high_price) - float(candle.low_price) for candle in baseline_window]) if baseline_window else 0.0
    average_volume = _average([float(candle.volume or 0.0) for candle in volume_window]) if volume_window else 0.0
    volume_multiple = latest_volume / average_volume if average_volume > 0 else 0.0
    micro_window = pullback_window[-micro_level_window:]
    fast_ema_latest = fast_ema[-1]
    slow_ema_latest = slow_ema[-1]

    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_PULLBACK_TRAP_REVERSAL,
        "settings": params,
        "fast_period": fast_period,
        "slow_period": slow_period,
        "trend_direction": trend_direction,
        "fast_ema": fast_ema_latest,
        "slow_ema": slow_ema_latest,
        "latest_candle": {
            "timestamp": _as_utc(latest.candle_timestamp).isoformat(),
            "open": latest_open,
            "high": latest_high,
            "low": latest_low,
            "close": latest_close,
            "volume": latest_volume,
        },
        "pullback_high": pullback_high,
        "pullback_low": pullback_low,
        "pullback_span": pullback_span,
        "average_range": average_range,
        "average_volume": average_volume,
        "volume_multiple": volume_multiple,
        "lower_wick": lower_wick,
        "upper_wick": upper_wick,
        "body": body,
    }

    if trend_direction == "none":
        return SignalResult(
            action="HOLD",
            reason="Trend not confirmed by EMA alignment and slope.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=latest_close,
            raw_payload=raw_payload,
        )

    if trend_direction == "uptrend":
        countertrend_count = sum(float(candle.close_price) < float(candle.open_price) for candle in pullback_window)
        micro_level = max(max(float(candle.open_price), float(candle.close_price)) for candle in micro_window)
        wick_ratio = lower_wick / wick_reference
        prior_swing_target = max(float(candle.high_price) for candle in prior_context) if prior_context else None
        raw_payload.update(
            {
                "countertrend_bars": countertrend_count,
                "micro_level": micro_level,
                "wick_ratio": wick_ratio,
                "prior_swing_target": prior_swing_target,
                "trail_reference_ema": fast_ema_latest,
            }
        )
        if countertrend_count < min_countertrend_bars:
            reason = f"Need at least {min_countertrend_bars} bearish pullback candles; found {countertrend_count}."
        elif average_range > 0 and pullback_span < average_range * pullback_range_multiplier:
            reason = "Pullback was not sharp enough versus the recent average candle range."
        elif latest_close <= latest_open:
            reason = "Latest candle did not close bullish."
        elif latest_low >= pullback_low:
            reason = "Latest candle did not sweep the recent pullback low."
        elif lower_wick <= upper_wick or wick_ratio < wick_to_body_ratio_min:
            reason = f"Lower wick/body ratio {wick_ratio:.2f} is below the {wick_to_body_ratio_min:.2f} minimum."
        elif average_volume <= 0 or latest_volume < average_volume * volume_spike_multiple:
            reason = f"Volume spike requirement not met; latest volume is {volume_multiple:.2f}x baseline."
        elif latest_close <= micro_level or latest_low >= micro_level:
            reason = "Latest candle did not reclaim the recent micro level after the sweep."
        else:
            stop_loss = latest_low * (1 - stop_buffer_percent / 100)
            risk = latest_close - stop_loss
            take_profit = latest_close + risk * reward_multiple
            raw_payload.update(
                {
                    "stop_loss": stop_loss,
                    "risk": risk,
                    "take_profit": take_profit,
                }
            )
            if risk <= 0:
                reason = "Calculated wick stop did not produce positive risk."
            else:
                return SignalResult(
                    action="BUY",
                    reason=(
                        f"BUY on uptrend pullback trap above {_format_strategy_price(micro_level)} after sweeping "
                        f"{_format_strategy_price(pullback_low)} with {wick_ratio:.2f}x lower wick and "
                        f"{volume_multiple:.2f}x volume. SL {_format_strategy_price(stop_loss)}, "
                        f"TP {_format_strategy_price(take_profit)} ({_format_percent(reward_multiple)}R)."
                    ),
                    candle_timestamp=_as_utc(latest.candle_timestamp),
                    price=latest_close,
                    raw_payload=raw_payload,
                )
    else:
        countertrend_count = sum(float(candle.close_price) > float(candle.open_price) for candle in pullback_window)
        micro_level = min(min(float(candle.open_price), float(candle.close_price)) for candle in micro_window)
        wick_ratio = upper_wick / wick_reference
        prior_swing_target = min(float(candle.low_price) for candle in prior_context) if prior_context else None
        raw_payload.update(
            {
                "countertrend_bars": countertrend_count,
                "micro_level": micro_level,
                "wick_ratio": wick_ratio,
                "prior_swing_target": prior_swing_target,
                "trail_reference_ema": fast_ema_latest,
            }
        )
        if countertrend_count < min_countertrend_bars:
            reason = f"Need at least {min_countertrend_bars} bullish bounce candles; found {countertrend_count}."
        elif average_range > 0 and pullback_span < average_range * pullback_range_multiplier:
            reason = "Bounce was not sharp enough versus the recent average candle range."
        elif latest_close >= latest_open:
            reason = "Latest candle did not close bearish."
        elif latest_high <= pullback_high:
            reason = "Latest candle did not sweep the recent bounce high."
        elif upper_wick <= lower_wick or wick_ratio < wick_to_body_ratio_min:
            reason = f"Upper wick/body ratio {wick_ratio:.2f} is below the {wick_to_body_ratio_min:.2f} minimum."
        elif average_volume <= 0 or latest_volume < average_volume * volume_spike_multiple:
            reason = f"Volume spike requirement not met; latest volume is {volume_multiple:.2f}x baseline."
        elif latest_close >= micro_level or latest_high <= micro_level:
            reason = "Latest candle did not lose the recent micro level after the sweep."
        else:
            stop_loss = latest_high * (1 + stop_buffer_percent / 100)
            risk = stop_loss - latest_close
            take_profit = latest_close - risk * reward_multiple
            raw_payload.update(
                {
                    "stop_loss": stop_loss,
                    "risk": risk,
                    "take_profit": take_profit,
                }
            )
            if risk <= 0:
                reason = "Calculated wick stop did not produce positive risk."
            else:
                return SignalResult(
                    action="SELL",
                    reason=(
                        f"SELL on downtrend pullback trap below {_format_strategy_price(micro_level)} after sweeping "
                        f"{_format_strategy_price(pullback_high)} with {wick_ratio:.2f}x upper wick and "
                        f"{volume_multiple:.2f}x volume. SL {_format_strategy_price(stop_loss)}, "
                        f"TP {_format_strategy_price(take_profit)} ({_format_percent(reward_multiple)}R)."
                    ),
                    candle_timestamp=_as_utc(latest.candle_timestamp),
                    price=latest_close,
                    raw_payload=raw_payload,
                )

    return SignalResult(
        action="HOLD",
        reason=reason,
        candle_timestamp=_as_utc(latest.candle_timestamp),
        price=latest_close,
        raw_payload=raw_payload,
    )


def evaluate_opening_rvol_breakout(
    candles: list[ProjectXMarketCandle],
    *,
    strategy_params: dict[str, Any] | None = None,
    session_start_time: str = "09:30",
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_OPENING_RVOL_BREAKOUT, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    lookback_days = int(params["relative_volume_lookback_days"])
    min_relative_volume = float(params["min_relative_volume"])
    min_opening_volume = float(params["min_opening_volume"])
    min_body_to_range_ratio = float(params["min_body_to_range_ratio"])
    atr_period = int(params["atr_period"])
    atr_stop_multiple = float(params["atr_stop_multiple"])
    reward_multiple = float(params["take_profit_r_multiple"])
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_OPENING_RVOL_BREAKOUT,
        "settings": params,
        "session_start_time": session_start_time,
        "closed_count": len(closed),
    }

    if latest is None:
        return SignalResult(
            action="HOLD",
            reason="Need closed 5-minute candles to evaluate opening RVOL breakout.",
            candle_timestamp=None,
            price=None,
            raw_payload=raw_payload,
        )

    raw_payload["latest_candle"] = _serialize_strategy_candle(latest)
    if str(latest.unit) != "minute" or int(latest.unit_number) != 5:
        return SignalResult(
            action="HOLD",
            reason="Opening RVOL breakout expects 5-minute candles.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if not _is_session_opening_candle(latest, session_start_time=session_start_time):
        return SignalResult(
            action="HOLD",
            reason=(
                f"Latest closed candle is not the {session_start_time} ET opening 5-minute candle "
                "for the configured session."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    opening_candles = _opening_session_candles(closed, session_start_time=session_start_time)
    prior_opening_candles = [
        candle for candle in opening_candles if _as_utc(candle.candle_timestamp) < latest_timestamp
    ]
    baseline_candles = prior_opening_candles[-lookback_days:]
    raw_payload.update(
        {
            "opening_candle": _serialize_strategy_candle(latest),
            "baseline_sample_size": len(baseline_candles),
        }
    )
    if len(baseline_candles) < lookback_days:
        return SignalResult(
            action="HOLD",
            reason=f"Need {lookback_days} prior opening-session candles for RVOL; found {len(baseline_candles)}.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    average_opening_volume = _average([float(candle.volume) for candle in baseline_candles])
    if average_opening_volume <= 0:
        raw_payload["average_opening_volume"] = average_opening_volume
        return SignalResult(
            action="HOLD",
            reason="Historical opening-session volume is not positive, so RVOL cannot be computed.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    open_price = float(latest.open_price)
    high_price = float(latest.high_price)
    low_price = float(latest.low_price)
    close_price = float(latest.close_price)
    opening_volume = float(latest.volume)
    relative_volume = opening_volume / average_opening_volume
    candle_range = high_price - low_price
    candle_body = abs(close_price - open_price)
    body_to_range_ratio = candle_body / candle_range if candle_range > 0 else 0.0
    raw_payload.update(
        {
            "average_opening_volume": average_opening_volume,
            "opening_volume": opening_volume,
            "relative_volume": relative_volume,
            "opening_range": candle_range,
            "body_to_range_ratio": body_to_range_ratio,
        }
    )

    if opening_volume < min_opening_volume:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Opening candle volume {opening_volume:.0f} is below the minimum "
                f"{min_opening_volume:.0f}."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if relative_volume < min_relative_volume:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Opening candle RVOL is {relative_volume:.2f}x, below the minimum "
                f"{min_relative_volume:.2f}x."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if candle_range <= 0:
        return SignalResult(
            action="HOLD",
            reason="Opening candle range is not positive.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if close_price == open_price:
        return SignalResult(
            action="HOLD",
            reason="Opening candle closed flat, so there is no directional breakout bias.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if body_to_range_ratio < min_body_to_range_ratio:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Opening candle body is {_format_percent(body_to_range_ratio * 100)}% of its range, "
                f"below the required {_format_percent(min_body_to_range_ratio * 100)}%."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    atr_values = _atr_series(closed, period=atr_period)
    latest_atr = atr_values[-1] if atr_values else None
    raw_payload["atr"] = latest_atr
    if latest_atr is None or latest_atr <= 0:
        return SignalResult(
            action="HOLD",
            reason=f"Need a positive {atr_period}-period ATR to size the stop.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    risk = latest_atr * atr_stop_multiple
    if risk <= 0:
        raw_payload["risk"] = risk
        return SignalResult(
            action="HOLD",
            reason="ATR-based stop distance was not positive.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    action = "BUY" if close_price > open_price else "SELL"
    stop_loss = close_price - risk if action == "BUY" else close_price + risk
    take_profit = close_price + (risk * reward_multiple) if action == "BUY" else close_price - (risk * reward_multiple)
    raw_payload.update(
        {
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
        }
    )
    candle_color = "green" if action == "BUY" else "red"
    reason = (
        f"{action} on {candle_color} opening 5-minute RVOL breakout. "
        f"RVOL {relative_volume:.2f}x, body {_format_percent(body_to_range_ratio * 100)}% of range. "
        f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)} "
        f"({_format_percent(reward_multiple)}R)."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=latest_timestamp,
        price=close_price,
        raw_payload=raw_payload,
    )


def evaluate_delayed_orb_confirmation(
    candles: list[ProjectXMarketCandle],
    *,
    strategy_params: dict[str, Any] | None = None,
    session_start_time: str = "09:30",
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_DELAYED_ORB_CONFIRMATION, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    opening_range_minutes = int(params["opening_range_minutes"])
    confirmation_minutes = int(params["confirmation_minutes"])
    stop_mode = str(params["stop_mode"])
    target_mode = str(params["target_mode"])
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_DELAYED_ORB_CONFIRMATION,
        "settings": params,
        "session_start_time": session_start_time,
        "closed_count": len(closed),
    }

    if latest is None:
        return SignalResult(
            action="HOLD",
            reason="Need closed 1-minute candles to evaluate delayed ORB confirmation.",
            candle_timestamp=None,
            price=None,
            raw_payload=raw_payload,
        )

    session_start = _session_start_utc_for_reference(latest_timestamp, session_start_time)
    range_end = session_start + timedelta(minutes=opening_range_minutes)
    session_candles = [
        candle
        for candle in closed
        if session_start <= _as_utc(candle.candle_timestamp) < session_start + timedelta(hours=12)
    ]
    opening_range_candles = [
        candle for candle in session_candles if _as_utc(candle.candle_timestamp) < range_end
    ]
    raw_payload.update(
        {
            "opening_range_start": session_start.isoformat(),
            "opening_range_end": range_end.isoformat(),
            "opening_range_candle_count": len(opening_range_candles),
        }
    )
    if len(opening_range_candles) < opening_range_minutes:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need {opening_range_minutes} opening-range candles starting at {session_start_time}; "
                f"found {len(opening_range_candles)}."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    range_high = max(float(candle.high_price) for candle in opening_range_candles)
    range_low = min(float(candle.low_price) for candle in opening_range_candles)
    range_size = range_high - range_low
    raw_payload.update(
        {
            "opening_range_high": range_high,
            "opening_range_low": range_low,
            "opening_range_size": range_size,
        }
    )
    if range_size <= 0:
        return SignalResult(
            action="HOLD",
            reason="Opening range size is not positive.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    post_range_candles = [
        candle for candle in session_candles if _as_utc(candle.candle_timestamp) >= range_end
    ]
    if len(post_range_candles) < confirmation_minutes:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Opening range is set. Waiting for {confirmation_minutes} full 1-minute candles "
                "to confirm a breakout outside the range."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    long_streak, long_confirmation = _count_trailing_matching_candles(
        post_range_candles,
        predicate=lambda candle: float(candle.low_price) > range_high,
    )
    short_streak, short_confirmation = _count_trailing_matching_candles(
        post_range_candles,
        predicate=lambda candle: float(candle.high_price) < range_low,
    )
    raw_payload["confirmation_state"] = {
        "long_streak_minutes": long_streak,
        "short_streak_minutes": short_streak,
    }

    if long_streak > confirmation_minutes or short_streak > confirmation_minutes:
        return SignalResult(
            action="HOLD",
            reason="A confirmed opening-range breakout already extended beyond the entry window; waiting for a fresh setup.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if long_streak == confirmation_minutes:
        action = "BUY"
        confirmation_candles = long_confirmation
        stop_loss = range_high if stop_mode == _ORB_STOP_MODE_INSIDE_RANGE else range_low
    elif short_streak == confirmation_minutes:
        action = "SELL"
        confirmation_candles = short_confirmation
        stop_loss = range_low if stop_mode == _ORB_STOP_MODE_INSIDE_RANGE else range_high
    else:
        if float(latest.close_price) > range_high:
            reason = (
                f"Price is above the opening-range high {_format_strategy_price(range_high)}, "
                f"but only {long_streak} full candles have stayed outside; need {confirmation_minutes}."
            )
        elif float(latest.close_price) < range_low:
            reason = (
                f"Price is below the opening-range low {_format_strategy_price(range_low)}, "
                f"but only {short_streak} full candles have stayed outside; need {confirmation_minutes}."
            )
        else:
            reason = (
                f"Price {_format_strategy_price(float(latest.close_price))} is still inside the opening range "
                f"{_format_strategy_price(range_low)}-{_format_strategy_price(range_high)}."
            )
        return SignalResult(
            action="HOLD",
            reason=reason,
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    entry_price = float(latest.close_price)
    risk = entry_price - stop_loss if action == "BUY" else stop_loss - entry_price
    if risk <= 0:
        return SignalResult(
            action="HOLD",
            reason="Delayed ORB confirmation triggered, but the calculated risk was not positive.",
            candle_timestamp=latest_timestamp,
            price=entry_price,
            raw_payload=raw_payload,
        )

    take_profit = _orb_take_profit(
        action=action,
        entry_price=entry_price,
        risk=risk,
        opening_range_size=range_size,
        target_mode=target_mode,
    )
    raw_payload.update(
        {
            "confirmed_breakout": action,
            "confirmation_candles": [candle.candle_timestamp.isoformat() for candle in confirmation_candles],
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
        }
    )
    reason = (
        f"{action} after {confirmation_minutes} full minutes outside the {opening_range_minutes}-minute opening range. "
        f"OR {_format_strategy_price(range_low)}-{_format_strategy_price(range_high)}, "
        f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)} ({target_mode})."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=latest_timestamp,
        price=entry_price,
        raw_payload=raw_payload,
    )


def evaluate_orb_fibonacci_pullback(
    candles: list[ProjectXMarketCandle],
    *,
    timeframe_unit: str,
    timeframe_unit_number: int,
    strategy_params: dict[str, Any] | None = None,
    session_start_time: str = "09:30",
    session_end_time: str = "15:45",
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_ORB_FIBONACCI_PULLBACK, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    opening_range_minutes = int(params["opening_range_minutes"])
    swing_lookback_bars = int(params["swing_lookback_bars"])
    target_mode = str(params["take_profit_mode"])
    normalized_unit = str(timeframe_unit).strip().lower()
    bar_minutes = max(1, int(timeframe_unit_number))
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_ORB_FIBONACCI_PULLBACK,
        "settings": params,
        "timeframe_unit": normalized_unit,
        "timeframe_unit_number": bar_minutes,
        "session_start_time": session_start_time,
        "session_end_time": session_end_time,
        "closed_count": len(closed),
    }

    if latest is None:
        return SignalResult(
            action="HOLD",
            reason="Need closed minute candles to evaluate ORB Fibonacci Pullback.",
            candle_timestamp=None,
            price=None,
            raw_payload=raw_payload,
        )

    if normalized_unit != "minute":
        return SignalResult(
            action="HOLD",
            reason="ORB Fibonacci Pullback requires minute candles.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if opening_range_minutes % bar_minutes != 0:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Opening range {opening_range_minutes} minutes must align to the bot timeframe "
                f"of {bar_minutes} minute candles."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    session_start, session_end = _session_window_utc_for_reference(
        latest_timestamp,
        start_text=session_start_time,
        end_text=session_end_time,
    )
    session_candles = [
        candle
        for candle in closed
        if session_start <= _as_utc(candle.candle_timestamp) <= session_end
    ]
    opening_range_bars = opening_range_minutes // bar_minutes
    raw_payload.update(
        {
            "session_start": session_start.isoformat(),
            "session_end": session_end.isoformat(),
            "session_candle_count": len(session_candles),
            "opening_range_bars": opening_range_bars,
        }
    )
    for index, candle in enumerate(session_candles):
        expected_timestamp = session_start + timedelta(minutes=bar_minutes * index)
        actual_timestamp = _as_utc(candle.candle_timestamp)
        if actual_timestamp != expected_timestamp:
            raw_payload.update(
                {
                    "data_quality_error": "incomplete_session_history",
                    "expected_candle_timestamp": expected_timestamp.isoformat(),
                    "actual_candle_timestamp": actual_timestamp.isoformat(),
                }
            )
            return SignalResult(
                action="HOLD",
                reason=(
                    "Session candle history is incomplete; expected a closed candle at "
                    f"{expected_timestamp.isoformat()} before evaluating ORB Fibonacci Pullback."
                ),
                candle_timestamp=latest_timestamp,
                price=latest_price,
                raw_payload=raw_payload,
            )
    if len(session_candles) <= opening_range_bars:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {opening_range_bars + 1} closed session candles to form the "
                f"{opening_range_minutes}-minute opening range and a breakout."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    opening_range_candles = session_candles[:opening_range_bars]
    post_range_candles = session_candles[opening_range_bars:]
    opening_range_high = max(float(candle.high_price) for candle in opening_range_candles)
    opening_range_low = min(float(candle.low_price) for candle in opening_range_candles)
    raw_payload["opening_range"] = {
        "high": opening_range_high,
        "low": opening_range_low,
        "start": _as_utc(opening_range_candles[0].candle_timestamp).isoformat(),
        "end": _as_utc(opening_range_candles[-1].candle_timestamp).isoformat(),
    }
    if opening_range_high <= opening_range_low:
        return SignalResult(
            action="HOLD",
            reason="Opening range size is not positive.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    breakout = _find_orb_breakout(
        post_range_candles,
        opening_range_high=opening_range_high,
        opening_range_low=opening_range_low,
    )
    if breakout is None:
        return SignalResult(
            action="HOLD",
            reason="Opening range is set, but no breakout has formed yet.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    breakout_action, breakout_index = breakout
    if breakout_action == "NONE":
        return SignalResult(
            action="HOLD",
            reason="A candle broke both sides of the opening range, so the ORB bias is ambiguous.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    breakout_leg_candles = post_range_candles[breakout_index:]
    if len(breakout_leg_candles) < 2:
        return SignalResult(
            action="HOLD",
            reason="Breakout bias is active. Waiting for the breakout leg to extend before a pullback entry.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    prior_leg_candles = breakout_leg_candles[:-1]
    latest_candle = breakout_leg_candles[-1]
    if breakout_action == "BUY":
        breakout_reference_price = opening_range_high
        leg_extreme = max(float(candle.high_price) for candle in prior_leg_candles)
        leg_extreme_index = next(
            index
            for index, candle in enumerate(prior_leg_candles)
            if float(candle.high_price) == leg_extreme
        )
        fib_50 = leg_extreme - (leg_extreme - breakout_reference_price) * 0.5
        fib_618 = leg_extreme - (leg_extreme - breakout_reference_price) * 0.618
        fib_786 = leg_extreme - (leg_extreme - breakout_reference_price) * 0.786
        zone_touched = _price_range_overlaps_zone(
            low=float(latest_candle.low_price),
            high=float(latest_candle.high_price),
            zone_low=fib_618,
            zone_high=fib_50,
        )
        confirmed = float(latest_candle.close_price) > float(latest_candle.open_price) and float(latest_candle.close_price) >= fib_50
        recent_swing = min(
            float(candle.low_price)
            for candle in breakout_leg_candles[leg_extreme_index + 1 :][-max(1, swing_lookback_bars) :]
        )
        stop_loss = min(fib_786, recent_swing)
        take_profit_anchor = leg_extreme
    else:
        breakout_reference_price = opening_range_low
        leg_extreme = min(float(candle.low_price) for candle in prior_leg_candles)
        leg_extreme_index = next(
            index
            for index, candle in enumerate(prior_leg_candles)
            if float(candle.low_price) == leg_extreme
        )
        fib_50 = leg_extreme + (breakout_reference_price - leg_extreme) * 0.5
        fib_618 = leg_extreme + (breakout_reference_price - leg_extreme) * 0.618
        fib_786 = leg_extreme + (breakout_reference_price - leg_extreme) * 0.786
        zone_touched = _price_range_overlaps_zone(
            low=float(latest_candle.low_price),
            high=float(latest_candle.high_price),
            zone_low=fib_50,
            zone_high=fib_618,
        )
        confirmed = float(latest_candle.close_price) < float(latest_candle.open_price) and float(latest_candle.close_price) <= fib_50
        recent_swing = max(
            float(candle.high_price)
            for candle in breakout_leg_candles[leg_extreme_index + 1 :][-max(1, swing_lookback_bars) :]
        )
        stop_loss = max(fib_786, recent_swing)
        take_profit_anchor = leg_extreme

    raw_payload.update(
        {
            "breakout": {
                "action": breakout_action,
                "timestamp": _as_utc(breakout_leg_candles[0].candle_timestamp).isoformat(),
                "reference_price": breakout_reference_price,
                "leg_extreme": leg_extreme,
            },
            "fib_levels": {
                "50.0": fib_50,
                "61.8": fib_618,
                "78.6": fib_786,
            },
            "entry_zone": {
                "touched": zone_touched,
                "confirmed": confirmed,
            },
        }
    )
    if not zone_touched:
        return SignalResult(
            action="HOLD",
            reason=(
                f"{breakout_action} ORB bias is active, but the latest candle has not pulled back into the "
                "50%-61.8% Fibonacci retracement zone."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )
    if not confirmed:
        return SignalResult(
            action="HOLD",
            reason=(
                f"{breakout_action} ORB pullback touched the Fibonacci zone, but the latest candle did not provide "
                f"{'bullish' if breakout_action == 'BUY' else 'bearish'} confirmation."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    entry_price = float(latest_candle.close_price)
    risk = entry_price - stop_loss if breakout_action == "BUY" else stop_loss - entry_price
    if risk <= 0:
        raw_payload.update({"stop_loss": stop_loss, "recent_swing": recent_swing})
        return SignalResult(
            action="HOLD",
            reason="ORB Fibonacci pullback touched the zone, but the calculated risk was not positive.",
            candle_timestamp=latest_timestamp,
            price=entry_price,
            raw_payload=raw_payload,
        )

    take_profit = _orb_fibonacci_take_profit(
        action=breakout_action,
        entry_price=entry_price,
        risk=risk,
        target_mode=target_mode,
        day_extreme=take_profit_anchor,
    )
    reward = take_profit - entry_price if breakout_action == "BUY" else entry_price - take_profit
    raw_payload.update(
        {
            "trigger_level": _nearest_orb_fib_trigger_level(
                action=breakout_action,
                latest_candle=latest_candle,
                fib_50=fib_50,
                fib_618=fib_618,
            ),
            "stop_loss": stop_loss,
            "recent_swing": recent_swing,
            "risk": risk,
            "take_profit": take_profit,
            "target_mode": target_mode,
            "reward": reward,
        }
    )
    if reward <= 0:
        return SignalResult(
            action="HOLD",
            reason="The selected ORB Fibonacci target does not produce a favorable reward on the latest candle.",
            candle_timestamp=latest_timestamp,
            price=entry_price,
            raw_payload=raw_payload,
        )

    reason = (
        f"{breakout_action} on an ORB fib pullback to the 50%-61.8% zone. "
        f"OR {_format_strategy_price(opening_range_low)}-{_format_strategy_price(opening_range_high)}, "
        f"fib 50 {_format_strategy_price(fib_50)}, fib 61.8 {_format_strategy_price(fib_618)}, "
        f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)} ({target_mode})."
    )
    return SignalResult(
        action=breakout_action,
        reason=reason,
        candle_timestamp=latest_timestamp,
        price=entry_price,
        raw_payload=raw_payload,
    )


def evaluate_atr_adjusted_relative_strength(
    candles: list[ProjectXMarketCandle],
    *,
    benchmark_candles: list[ProjectXMarketCandle],
    strategy_params: dict[str, Any] | None = None,
    session_start_time: str = "09:30",
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_ATR_ADJUSTED_RELATIVE_STRENGTH, strategy_params)
    closed = _closed_candles(candles)
    benchmark_closed = _closed_candles(benchmark_candles)
    aligned_pairs = _aligned_candle_pairs_by_timestamp(closed, benchmark_closed)
    latest_primary = aligned_pairs[-1][0] if aligned_pairs else (closed[-1] if closed else None)
    latest_benchmark = aligned_pairs[-1][1] if aligned_pairs else (benchmark_closed[-1] if benchmark_closed else None)
    latest_timestamp = _as_utc(latest_primary.candle_timestamp) if latest_primary is not None else None
    latest_price = float(latest_primary.close_price) if latest_primary is not None else None
    benchmark_name = (
        _normalized_optional_text(params.get("benchmark_symbol"))
        or (latest_benchmark.symbol if latest_benchmark is not None else None)
        or (latest_benchmark.contract_id if latest_benchmark is not None else None)
        or str(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["benchmark_symbol"])
    )

    move_lookback_bars = int(params["move_lookback_bars"])
    atr_period = int(params["atr_period"])
    relative_volume_period = int(params["relative_volume_period"])
    relative_volume_cap = float(params["relative_volume_cap"])
    long_score_threshold = float(params["long_score_threshold"])
    short_score_threshold = float(params["short_score_threshold"])
    ema_period = int(params["ema_period"])
    stop_structure_window = int(params["stop_structure_window"])
    stop_atr_multiple = float(params["stop_atr_multiple"])
    reward_multiple = float(params["take_profit_r_multiple"])
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_ATR_ADJUSTED_RELATIVE_STRENGTH,
        "settings": params,
        "closed_counts": {
            "primary": len(closed),
            "benchmark": len(benchmark_closed),
            "aligned": len(aligned_pairs),
        },
        "benchmark_symbol": benchmark_name,
        "session_start_time": session_start_time,
    }

    if len(aligned_pairs) < move_lookback_bars + 1:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {move_lookback_bars + 1} aligned closed candles against {benchmark_name}; "
                f"found {len(aligned_pairs)}."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    latest_primary, latest_benchmark = aligned_pairs[-1]
    latest_timestamp = _as_utc(latest_primary.candle_timestamp)
    price = float(latest_primary.close_price)
    primary_window = [candle for candle in closed if _as_utc(candle.candle_timestamp) <= latest_timestamp]
    benchmark_window = [candle for candle in benchmark_closed if _as_utc(candle.candle_timestamp) <= latest_timestamp]
    minimum_primary_required = max(
        move_lookback_bars + 1,
        atr_period + 1,
        relative_volume_period + 1,
        ema_period,
        stop_structure_window,
    )
    minimum_benchmark_required = max(move_lookback_bars + 1, atr_period + 1)
    if len(primary_window) < minimum_primary_required or len(benchmark_window) < minimum_benchmark_required:
        raw_payload["minimum_required"] = {
            "primary": minimum_primary_required,
            "benchmark": minimum_benchmark_required,
        }
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {minimum_primary_required} primary candles and "
                f"{minimum_benchmark_required} {benchmark_name} candles by the latest aligned close; "
                f"found {len(primary_window)} and {len(benchmark_window)}."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    primary_reference, benchmark_reference = aligned_pairs[-(move_lookback_bars + 1)]
    primary_move_percent = _percent_change(float(primary_reference.close_price), price)
    benchmark_price = float(latest_benchmark.close_price)
    benchmark_move_percent = _percent_change(float(benchmark_reference.close_price), benchmark_price)
    primary_atr = _atr_series(primary_window, period=atr_period)[-1]
    benchmark_atr = _atr_series(benchmark_window, period=atr_period)[-1]
    if primary_atr is None or benchmark_atr is None or primary_atr <= 0 or benchmark_atr <= 0:
        raw_payload["atr_state"] = {
            "primary_atr": primary_atr,
            "benchmark_atr": benchmark_atr,
        }
        return SignalResult(
            action="HOLD",
            reason="Primary or benchmark ATR is unavailable on the latest aligned closed candle.",
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    primary_atr_percent = (primary_atr / price) * 100 if price else float("inf")
    benchmark_atr_percent = (benchmark_atr / benchmark_price) * 100 if benchmark_price else float("inf")
    if primary_atr_percent <= 0 or benchmark_atr_percent <= 0:
        raw_payload["atr_percent"] = {
            "primary": primary_atr_percent,
            "benchmark": benchmark_atr_percent,
        }
        return SignalResult(
            action="HOLD",
            reason="Primary or benchmark ATR percent is not positive.",
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    primary_normalized_move = primary_move_percent / primary_atr_percent
    benchmark_normalized_move = benchmark_move_percent / benchmark_atr_percent
    raw_score = primary_normalized_move - benchmark_normalized_move
    relative_volume = _relative_volume_ratio(primary_window, period=relative_volume_period)
    if relative_volume is None:
        return SignalResult(
            action="HOLD",
            reason=f"Need positive average volume across the prior {relative_volume_period} candles.",
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )
    relative_volume_weight = min(relative_volume_cap, max(0.0, relative_volume))
    final_score = raw_score * relative_volume_weight

    closes = [float(candle.close_price) for candle in primary_window]
    ema_value = _ema_series(closes, period=ema_period)[-1] if closes else None
    session_vwap = _session_vwap_values(primary_window, session_start_time=session_start_time)[1][-1]
    if ema_value is None or session_vwap is None:
        raw_payload["entry_filter_state"] = {
            "ema": ema_value,
            "session_vwap": session_vwap,
        }
        return SignalResult(
            action="HOLD",
            reason="EMA or session VWAP is unavailable on the latest primary candle.",
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    recent_primary = primary_window[-stop_structure_window:]
    structure_low = min(float(candle.low_price) for candle in recent_primary)
    structure_high = max(float(candle.high_price) for candle in recent_primary)
    long_entry_confirmed = price > ema_value and price > session_vwap
    short_entry_confirmed = price < ema_value and price < session_vwap
    raw_payload.update(
        {
            "latest_aligned_timestamp": latest_timestamp.isoformat(),
            "reference_timestamp": _as_utc(primary_reference.candle_timestamp).isoformat(),
            "benchmark_contract_id": latest_benchmark.contract_id,
            "benchmark_symbol": latest_benchmark.symbol or benchmark_name,
            "primary_move_percent": primary_move_percent,
            "benchmark_move_percent": benchmark_move_percent,
            "primary_atr": primary_atr,
            "benchmark_atr": benchmark_atr,
            "primary_atr_percent": primary_atr_percent,
            "benchmark_atr_percent": benchmark_atr_percent,
            "primary_normalized_move": primary_normalized_move,
            "benchmark_normalized_move": benchmark_normalized_move,
            "raw_score": raw_score,
            "relative_volume": relative_volume,
            "relative_volume_weight": relative_volume_weight,
            "final_score": final_score,
            "ema": ema_value,
            "session_vwap": session_vwap,
            "structure_low": structure_low,
            "structure_high": structure_high,
        }
    )

    if final_score >= long_score_threshold:
        if not long_entry_confirmed:
            return SignalResult(
                action="HOLD",
                reason=(
                    f"Score {_format_percent(final_score)} cleared the long threshold, "
                    "but price is not above both EMA and session VWAP."
                ),
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        stop_anchor = min(structure_low, ema_value, session_vwap)
        stop_loss = stop_anchor - (primary_atr * stop_atr_multiple)
        risk = price - stop_loss
        if risk <= 0:
            return SignalResult(
                action="HOLD",
                reason="Long setup passed the score filter, but the calculated stop was not below price.",
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        take_profit = price + risk * reward_multiple
        raw_payload.update(
            {
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "risk": risk,
                "score_threshold_hit": "long",
            }
        )
        return SignalResult(
            action="BUY",
            reason=(
                f"BUY ATR-adjusted relative strength score {_format_percent(final_score)} vs {benchmark_name}. "
                f"Close is above EMA {_format_strategy_price(ema_value)} and VWAP {_format_strategy_price(session_vwap)}. "
                f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)}."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    if final_score <= short_score_threshold:
        if not short_entry_confirmed:
            return SignalResult(
                action="HOLD",
                reason=(
                    f"Score {_format_percent(final_score)} cleared the short threshold, "
                    "but price is not below both EMA and session VWAP."
                ),
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        stop_anchor = max(structure_high, ema_value, session_vwap)
        stop_loss = stop_anchor + (primary_atr * stop_atr_multiple)
        risk = stop_loss - price
        if risk <= 0:
            return SignalResult(
                action="HOLD",
                reason="Short setup passed the score filter, but the calculated stop was not above price.",
                candle_timestamp=latest_timestamp,
                price=price,
                raw_payload=raw_payload,
            )
        take_profit = price - risk * reward_multiple
        raw_payload.update(
            {
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "risk": risk,
                "score_threshold_hit": "short",
            }
        )
        return SignalResult(
            action="SELL",
            reason=(
                f"SELL ATR-adjusted relative strength score {_format_percent(final_score)} vs {benchmark_name}. "
                f"Close is below EMA {_format_strategy_price(ema_value)} and VWAP {_format_strategy_price(session_vwap)}. "
                f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)}."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    return SignalResult(
        action="HOLD",
        reason=(
            f"ATR-adjusted relative strength score {_format_percent(final_score)} remained between "
            f"{_format_percent(short_score_threshold)} and {_format_percent(long_score_threshold)}."
        ),
        candle_timestamp=latest_timestamp,
        price=price,
        raw_payload=raw_payload,
    )


def evaluate_vwap_atr_mean_reversion(
    candles: list[ProjectXMarketCandle],
    *,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_VWAP_ATR_MEAN_REVERSION, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None

    atr_period = int(params["atr_period"])
    rsi_period = int(params["rsi_period"])
    adx_period = int(params["adx_period"])
    stretch_atr_multiple = float(params["stretch_atr_multiple"])
    rsi_oversold = float(params["rsi_oversold"])
    rsi_overbought = float(params["rsi_overbought"])
    adx_max = float(params["adx_max"])
    vwap_slope_bars = int(params["vwap_slope_bars"])
    flat_vwap_threshold_bps = float(params["flat_vwap_threshold_bps"])
    local_extreme_lookback = int(params["local_extreme_lookback"])
    stop_buffer_atr = float(params["stop_buffer_atr"])
    take_profit_mode = str(params["take_profit_mode"])
    take_profit_r_multiple = float(params["take_profit_r_multiple"])

    minimum_required = max(
        atr_period,
        rsi_period + 1,
        adx_period * 2,
        vwap_slope_bars + 1,
        local_extreme_lookback,
    )
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_VWAP_ATR_MEAN_REVERSION,
        "settings": params,
        "closed_count": len(closed),
    }
    if len(closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {minimum_required} closed candles; found {len(closed)}.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    assert latest is not None
    closes = _candle_close_values(closed)
    session_keys, session_vwaps = _session_vwap_values(closed)
    latest_vwap = session_vwaps[-1]
    session_key = session_keys[-1]
    raw_payload["session_key"] = session_key
    if latest_vwap is None:
        return SignalResult(
            action="HOLD",
            reason="Session VWAP is unavailable because the session has no usable volume yet.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    current_session_vwaps = [
        value
        for index, value in enumerate(session_vwaps)
        if session_keys[index] == session_key and value is not None
    ]
    if len(current_session_vwaps) < vwap_slope_bars + 1:
        raw_payload["session_vwap_points"] = len(current_session_vwaps)
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {vwap_slope_bars + 1} same-session VWAP points to measure slope; "
                f"found {len(current_session_vwaps)}."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    atr_values = _atr_series(closed, period=atr_period)
    rsi_values = _rsi_series(closes, period=rsi_period)
    adx_values = _adx_series(closed, period=adx_period)
    latest_atr = atr_values[-1]
    latest_rsi = rsi_values[-1]
    latest_adx = adx_values[-1]
    if latest_atr is None or latest_rsi is None or latest_adx is None or latest_atr <= 0:
        raw_payload["indicator_state"] = {
            "atr_available": latest_atr is not None,
            "rsi_available": latest_rsi is not None,
            "adx_available": latest_adx is not None,
            "atr": latest_atr,
            "rsi": latest_rsi,
            "adx": latest_adx,
        }
        return SignalResult(
            action="HOLD",
            reason="ATR, RSI, or ADX is not available on the latest closed candle.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    price = float(latest.close_price)
    distance_from_vwap = price - latest_vwap
    stretch_multiple = abs(distance_from_vwap) / latest_atr if latest_atr > 0 else float("inf")
    slope_reference_vwap = current_session_vwaps[-1 - vwap_slope_bars]
    vwap_slope_bps = abs(latest_vwap - slope_reference_vwap) / max(abs(slope_reference_vwap), 1e-9) * 10_000
    adx_pass = latest_adx <= adx_max
    vwap_slope_pass = vwap_slope_bps <= flat_vwap_threshold_bps
    range_filter_pass = adx_pass or vwap_slope_pass
    long_setup = distance_from_vwap < -(stretch_atr_multiple * latest_atr) and latest_rsi <= rsi_oversold
    short_setup = distance_from_vwap > stretch_atr_multiple * latest_atr and latest_rsi >= rsi_overbought

    raw_payload.update(
        {
            "session_vwap": latest_vwap,
            "distance_from_vwap": distance_from_vwap,
            "distance_atr_multiple": stretch_multiple,
            "atr": latest_atr,
            "rsi": latest_rsi,
            "adx": latest_adx,
            "vwap_slope_bps": vwap_slope_bps,
            "range_filter": {
                "adx_pass": adx_pass,
                "vwap_slope_pass": vwap_slope_pass,
                "passed": range_filter_pass,
            },
            "setup": {
                "long": long_setup,
                "short": short_setup,
            },
        }
    )

    if not long_setup and not short_setup:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Price stretch is {stretch_multiple:.2f} ATR from session VWAP with RSI {latest_rsi:.1f}; "
                "no oversold or overbought mean-reversion trigger is active."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    if not range_filter_pass:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Setup is stretched from VWAP, but ADX {latest_adx:.1f} is above {adx_max:.1f} and "
                f"VWAP slope {vwap_slope_bps:.1f} bps is above {flat_vwap_threshold_bps:.1f}."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    action = "BUY" if long_setup else "SELL"
    local_window = closed[-local_extreme_lookback:]
    local_low = min(float(candle.low_price) for candle in local_window)
    local_high = max(float(candle.high_price) for candle in local_window)
    stop_buffer = latest_atr * stop_buffer_atr
    if action == "BUY":
        stop_loss = local_low - stop_buffer
        risk = price - stop_loss
    else:
        stop_loss = local_high + stop_buffer
        risk = stop_loss - price

    raw_payload.update(
        {
            "local_low": local_low,
            "local_high": local_high,
            "stop_buffer": stop_buffer,
        }
    )
    if risk <= 0:
        raw_payload["stop_loss"] = stop_loss
        raw_payload["risk"] = risk
        return SignalResult(
            action="HOLD",
            reason="The local-extreme stop would not create positive risk on the latest candle.",
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    take_profit = _mean_reversion_take_profit(
        action=action,
        price=price,
        session_vwap=latest_vwap,
        risk=risk,
        mode=take_profit_mode,
        r_multiple=take_profit_r_multiple,
    )
    reward = take_profit - price if action == "BUY" else price - take_profit
    if reward <= 0:
        raw_payload.update(
            {
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "risk": risk,
                "reward": reward,
            }
        )
        return SignalResult(
            action="HOLD",
            reason="The selected take-profit mode does not produce a favorable target on the latest candle.",
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    reward_r = reward / risk if risk > 0 else None
    raw_payload.update(
        {
            "take_profit_mode": take_profit_mode,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
            "reward": reward,
            "reward_r": reward_r,
        }
    )
    reason = (
        f"{action} {stretch_multiple:.2f} ATR from session VWAP with RSI {latest_rsi:.1f}. "
        f"ADX {latest_adx:.1f}, VWAP slope {vwap_slope_bps:.1f} bps. "
        f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)}."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=latest_timestamp,
        price=price,
        raw_payload=raw_payload,
    )


def evaluate_fisher_transform_mean_reversion(
    candles: list[ProjectXMarketCandle],
    *,
    fast_period: int,
    slow_period: int,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    _validate_strategy_periods(fast_period, slow_period)
    params = _normalize_strategy_params(_STRATEGY_FISHER_MEAN_REVERSION, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None

    fisher_length = int(params["fisher_length"])
    threshold = float(params["fisher_extreme_threshold"])
    stretch_percent = float(params["price_stretch_percent"])
    slope_lookback_bars = int(params["ema_slope_lookback_bars"])
    slope_max_percent = float(params["ema_slope_max_percent"])
    swing_stop_lookback_bars = int(params["swing_stop_lookback_bars"])
    reward_multiple = float(params["take_profit_r_multiple"])

    minimum_required = max(
        fisher_length + 2,
        int(fast_period) + 1,
        int(slow_period) + slope_lookback_bars,
        swing_stop_lookback_bars,
    )
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_FISHER_MEAN_REVERSION,
        "settings": params,
        "closed_count": len(closed),
    }
    if len(closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {minimum_required} closed candles; found {len(closed)}.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    assert latest is not None
    closes = _candle_close_values(closed)
    session_keys, session_vwaps = _session_vwap_values(closed)
    current_vwap = session_vwaps[-1]
    current_session_key = session_keys[-1]
    current_mean_ema = _ema_series(closes, period=int(fast_period))[-1]
    trend_ema_values = _ema_series(closes, period=int(slow_period))
    current_trend_ema = trend_ema_values[-1]
    prior_trend_ema = trend_ema_values[-(slope_lookback_bars + 1)]
    fisher_values = _fisher_transform_series(closed, length=fisher_length)
    previous_fisher = fisher_values[-2]
    current_fisher = fisher_values[-1]
    trend_slope_percent = _percent_change(prior_trend_ema, current_trend_ema)
    price = float(latest.close_price)

    below_vwap = _mean_stretch_hit(price, mean=current_vwap, threshold_percent=stretch_percent, side="below")
    below_mean_ema = _mean_stretch_hit(price, mean=current_mean_ema, threshold_percent=stretch_percent, side="below")
    above_vwap = _mean_stretch_hit(price, mean=current_vwap, threshold_percent=stretch_percent, side="above")
    above_mean_ema = _mean_stretch_hit(price, mean=current_mean_ema, threshold_percent=stretch_percent, side="above")
    stretched_below = below_vwap or below_mean_ema
    stretched_above = above_vwap or above_mean_ema
    trend_blocked = abs(trend_slope_percent) > slope_max_percent
    cross_up_from_extreme = previous_fisher <= -threshold and current_fisher > previous_fisher and current_fisher < 0
    cross_down_from_extreme = previous_fisher >= threshold and current_fisher < previous_fisher and current_fisher > 0

    raw_payload.update(
        {
            "session_key": current_session_key,
            "session_vwap": current_vwap,
            "mean_ema": current_mean_ema,
            "trend_ema": current_trend_ema,
            "fisher": {
                "previous": previous_fisher,
                "current": current_fisher,
                "extreme_threshold": threshold,
            },
            "stretch": {
                "price": price,
                "stretch_percent": stretch_percent,
                "below_vwap": below_vwap,
                "below_mean_ema": below_mean_ema,
                "above_vwap": above_vwap,
                "above_mean_ema": above_mean_ema,
            },
            "trend_filter": {
                "lookback_bars": slope_lookback_bars,
                "slope_percent": trend_slope_percent,
                "max_slope_percent": slope_max_percent,
                "blocked": trend_blocked,
            },
            "exit_plan": {
                "fisher_neutral": 0.0,
                "session_vwap": current_vwap,
                "mean_ema": current_mean_ema,
                "take_profit_r_multiple": reward_multiple,
            },
        }
    )

    if trend_blocked:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Trend filter blocked entry: {slow_period}-EMA slope "
                f"{_format_percent(trend_slope_percent)}% exceeds {_format_percent(slope_max_percent)}%."
            ),
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    action = "HOLD"
    mean_label = ""
    if cross_up_from_extreme and stretched_below:
        action = "BUY"
        mean_label = _mean_source_label(vwap_hit=below_vwap, ema_hit=below_mean_ema)
    elif cross_down_from_extreme and stretched_above:
        action = "SELL"
        mean_label = _mean_source_label(vwap_hit=above_vwap, ema_hit=above_mean_ema)

    if action == "HOLD":
        if cross_up_from_extreme or cross_down_from_extreme:
            reason = (
                f"Fisher reversed from an extreme, but price is not stretched by "
                f"{_format_percent(stretch_percent)}% from VWAP or the mean EMA."
            )
        else:
            reason = f"No Fisher reversal from +/-{_format_percent(threshold)} on the latest closed candle."
        return SignalResult(
            action="HOLD",
            reason=reason,
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    local_window = closed[-swing_stop_lookback_bars:]
    if action == "BUY":
        stop_loss = min(float(candle.low_price) for candle in local_window)
        risk = price - stop_loss
        take_profit = price + risk * reward_multiple
    else:
        stop_loss = max(float(candle.high_price) for candle in local_window)
        risk = stop_loss - price
        take_profit = price - risk * reward_multiple

    raw_payload.update(
        {
            "trigger_level": {
                "type": "fisher_reversal",
                "direction": action,
                "mean_source": mean_label,
                "current_fisher": current_fisher,
                "previous_fisher": previous_fisher,
            },
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
        }
    )
    if risk <= 0:
        return SignalResult(
            action="HOLD",
            reason="Fisher reversal matched, but the calculated swing-based risk was not positive.",
            candle_timestamp=latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    reason = (
        f"{action} on Fisher reversal from {_format_percent(previous_fisher)} to {_format_percent(current_fisher)} "
        f"with price stretched beyond {mean_label}. SL {_format_strategy_price(stop_loss)}, "
        f"TP {_format_strategy_price(take_profit)} ({_format_percent(reward_multiple)}R)."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=latest_timestamp,
        price=price,
        raw_payload=raw_payload,
    )


def evaluate_bollinger_mean_reversion(
    candles: list[ProjectXMarketCandle],
    *,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_BOLLINGER_MEAN_REVERSION, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None

    bollinger_period = int(params["bollinger_period"])
    bollinger_stddev = float(params["bollinger_stddev"])
    atr_period = int(params["atr_period"])
    atr_stop_buffer = float(params["atr_stop_buffer"])
    take_profit_mode = str(params["take_profit_mode"])
    take_profit_r_multiple = float(params["take_profit_r_multiple"])
    news_blackout_windows = list(params["news_blackout_windows"])

    minimum_required = max(bollinger_period + 1, atr_period)
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_BOLLINGER_MEAN_REVERSION,
        "settings": params,
        "closed_count": len(closed),
    }
    if len(closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {minimum_required} closed candles; found {len(closed)}.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    assert latest is not None
    closes = _candle_close_values(closed)
    _previous_middle_band, previous_upper_band, previous_lower_band = _bollinger_band_at(
        closes,
        index=len(closed) - 2,
        period=bollinger_period,
        stddev_multiplier=bollinger_stddev,
    )
    current_middle_band, current_upper_band, current_lower_band = _bollinger_band_at(
        closes,
        index=len(closed) - 1,
        period=bollinger_period,
        stddev_multiplier=bollinger_stddev,
    )
    atr_values = _atr_series(closed, period=atr_period)
    _session_keys, session_vwaps = _session_vwap_values(closed)

    previous_index = len(closed) - 2
    current_index = len(closed) - 1
    previous_close = closes[previous_index]
    current_close = closes[current_index]
    current_atr = atr_values[current_index]
    current_vwap = session_vwaps[current_index]

    raw_payload.update(
        {
            "previous_close": previous_close,
            "current_close": current_close,
            "previous_upper_band": previous_upper_band,
            "previous_lower_band": previous_lower_band,
            "middle_band": current_middle_band,
            "upper_band": current_upper_band,
            "lower_band": current_lower_band,
            "atr": current_atr,
            "session_vwap": current_vwap,
            "take_profit_mode": take_profit_mode,
            "news_blackout_windows": news_blackout_windows,
        }
    )

    if (
        previous_upper_band is None
        or previous_lower_band is None
        or current_middle_band is None
        or current_upper_band is None
        or current_lower_band is None
        or current_atr is None
        or current_atr <= 0
    ):
        return SignalResult(
            action="HOLD",
            reason="Bollinger Bands or ATR is not available on the latest closed candles.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if latest_timestamp is not None and _timestamp_in_time_windows(latest_timestamp, news_blackout_windows):
        return SignalResult(
            action="HOLD",
            reason="Latest close falls inside a configured news blackout window.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    long_setup = previous_close >= previous_lower_band and current_close < current_lower_band
    short_setup = previous_close <= previous_upper_band and current_close > current_upper_band
    if not long_setup and not short_setup:
        return SignalResult(
            action="HOLD",
            reason="Latest close did not freshly break outside the wide Bollinger Bands.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    action = "BUY" if long_setup else "SELL"
    if action == "BUY":
        stop_loss = current_lower_band - (current_atr * atr_stop_buffer)
        risk = current_close - stop_loss
    else:
        stop_loss = current_upper_band + (current_atr * atr_stop_buffer)
        risk = stop_loss - current_close

    raw_payload["setup_direction"] = action
    if risk <= 0:
        raw_payload.update({"stop_loss": stop_loss, "risk": risk})
        return SignalResult(
            action="HOLD",
            reason="Band-plus-ATR stop placement did not leave positive risk on the entry candle.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    take_profit = _bollinger_rsi_take_profit(
        action=action,
        price=current_close,
        middle_band=current_middle_band,
        session_vwap=current_vwap,
        risk=risk,
        mode=take_profit_mode,
        r_multiple=take_profit_r_multiple,
    )
    reward = (
        (take_profit - current_close if action == "BUY" else current_close - take_profit)
        if take_profit is not None
        else None
    )
    raw_payload.update(
        {
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
            "reward": reward,
        }
    )
    if take_profit is None or reward is None or reward <= 0:
        return SignalResult(
            action="HOLD",
            reason="The configured exit target does not produce a favorable mean-reversion payoff on this candle.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    raw_payload["reward_r_multiple"] = reward / risk if risk > 0 else None
    target_label = "middle band" if take_profit_mode == "middle_band" else "VWAP" if take_profit_mode == "vwap" else f"{_format_percent(take_profit_r_multiple)}R"
    reason = (
        f"{action} on a fresh {bollinger_period}-bar {bollinger_stddev:.2f} sigma Bollinger break. "
        f"SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)} via {target_label}."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=latest_timestamp,
        price=latest_price,
        raw_payload=raw_payload,
    )

def evaluate_vwap_gap_retrace(
    candles: list[ProjectXMarketCandle],
    *,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_VWAP_GAP_RETRACE, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_VWAP_GAP_RETRACE,
        "settings": params,
        "closed_count": len(closed),
    }
    if not closed:
        return SignalResult(
            action="HOLD",
            reason="No closed candles are available for VWAP gap retrace evaluation.",
            candle_timestamp=None,
            price=None,
            raw_payload=raw_payload,
        )

    current_session_date = _regular_session_date(closed[-1])
    session_candles = [
        candle
        for candle in closed
        if _regular_session_date(candle) == current_session_date and _is_regular_session_candle(candle)
    ]
    raw_payload["session_date"] = current_session_date.isoformat()
    raw_payload["session_bar_count"] = len(session_candles)
    if not session_candles:
        return SignalResult(
            action="HOLD",
            reason="The current regular session has not produced any closed candles yet.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    prior_session_candles = [
        candle for candle in closed if _regular_session_date(candle) < current_session_date and _is_regular_session_candle(candle)
    ]
    if not prior_session_candles:
        return SignalResult(
            action="HOLD",
            reason="A prior regular-session close is required to measure the opening gap.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    previous_close = float(prior_session_candles[-1].close_price)
    session_open = float(session_candles[0].open_price)
    if previous_close <= 0 or session_open <= 0:
        raw_payload.update({"previous_close": previous_close, "session_open": session_open})
        return SignalResult(
            action="HOLD",
            reason="Gap sizing requires positive prior-close and session-open prices.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    min_gap_percent = float(params["min_gap_percent"])
    wait_start_minutes = int(params["wait_start_minutes"])
    wait_end_minutes = max(wait_start_minutes, int(params["wait_end_minutes"]))
    min_volume_ratio = float(params["min_volume_ratio"])
    stop_beyond_vwap_percent = float(params["stop_beyond_vwap_percent"])
    touch_tolerance_percent = float(params["touch_tolerance_percent"])

    gap_percent = (session_open - previous_close) / previous_close * 100
    raw_payload.update(
        {
            "previous_close": previous_close,
            "session_open": session_open,
            "gap_percent": gap_percent,
        }
    )
    if abs(gap_percent) < min_gap_percent:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Opening gap is {_format_percent(gap_percent)}%; "
                f"need at least {_format_percent(min_gap_percent)}%."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    gap_direction = "up" if gap_percent > 0 else "down"
    latest_session_candle = session_candles[-1]
    entry_price = float(latest_session_candle.close_price)
    entry_open = float(latest_session_candle.open_price)
    session_high = max(float(candle.high_price) for candle in session_candles)
    session_low = min(float(candle.low_price) for candle in session_candles)
    minutes_from_open = _regular_session_minutes_from_open(latest_session_candle)
    _session_keys, session_vwaps = _session_vwap_values(session_candles)
    latest_vwap = session_vwaps[-1]
    previous_session_candle = session_candles[-2] if len(session_candles) >= 2 else None
    previous_volume = float(previous_session_candle.volume) if previous_session_candle is not None else None
    latest_volume = float(latest_session_candle.volume)
    volume_ratio = None
    volume_increased = latest_volume > 0
    if previous_volume is not None and previous_volume > 0:
        volume_ratio = latest_volume / previous_volume
        volume_increased = volume_ratio > min_volume_ratio

    recent_vwap_bias = _has_recent_regular_session_vwap_bias(
        session_candles,
        session_vwaps,
        direction=gap_direction,
    )
    raw_payload.update(
        {
            "gap_direction": gap_direction,
            "minutes_from_open": minutes_from_open,
            "session_vwap": latest_vwap,
            "high_of_day": session_high,
            "low_of_day": session_low,
            "previous_volume": previous_volume,
            "latest_volume": latest_volume,
            "volume_ratio": volume_ratio,
            "recent_vwap_bias": recent_vwap_bias,
        }
    )
    if minutes_from_open < wait_start_minutes or minutes_from_open > wait_end_minutes:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Latest closed candle is {minutes_from_open} minutes after the open; "
                f"entries are limited to {wait_start_minutes}-{wait_end_minutes} minutes after the open."
            ),
            candle_timestamp=_as_utc(latest_session_candle.candle_timestamp),
            price=entry_price,
            raw_payload=raw_payload,
        )

    if latest_vwap is None:
        return SignalResult(
            action="HOLD",
            reason="Session VWAP is unavailable because the regular session has no usable volume yet.",
            candle_timestamp=_as_utc(latest_session_candle.candle_timestamp),
            price=entry_price,
            raw_payload=raw_payload,
        )

    tolerance_multiplier = touch_tolerance_percent / 100
    long_rejection = (
        gap_direction == "up"
        and recent_vwap_bias
        and entry_price > entry_open
        and entry_price >= latest_vwap
        and float(latest_session_candle.low_price) <= latest_vwap * (1 + tolerance_multiplier)
    )
    short_rejection = (
        gap_direction == "down"
        and recent_vwap_bias
        and entry_price < entry_open
        and entry_price <= latest_vwap
        and float(latest_session_candle.high_price) >= latest_vwap * (1 - tolerance_multiplier)
    )
    raw_payload["trigger_state"] = {
        "long_rejection": long_rejection,
        "short_rejection": short_rejection,
        "touch_tolerance_percent": touch_tolerance_percent,
    }
    if gap_direction == "up" and not long_rejection:
        return SignalResult(
            action="HOLD",
            reason="Gap-up is present, but the latest candle did not reject session VWAP with a bullish close.",
            candle_timestamp=_as_utc(latest_session_candle.candle_timestamp),
            price=entry_price,
            raw_payload=raw_payload,
        )
    if gap_direction == "down" and not short_rejection:
        return SignalResult(
            action="HOLD",
            reason="Gap-down is present, but the latest candle did not reject session VWAP with a bearish close.",
            candle_timestamp=_as_utc(latest_session_candle.candle_timestamp),
            price=entry_price,
            raw_payload=raw_payload,
        )
    if not volume_increased:
        volume_text = (
            f"{volume_ratio:.2f}x previous-bar volume"
            if volume_ratio is not None
            else "no usable prior-bar volume comparison"
        )
        return SignalResult(
            action="HOLD",
            reason=f"VWAP rejection formed, but volume did not increase enough ({volume_text}).",
            candle_timestamp=_as_utc(latest_session_candle.candle_timestamp),
            price=entry_price,
            raw_payload=raw_payload,
        )

    if gap_direction == "up":
        action = "BUY"
        stop_loss = latest_vwap * (1 - stop_beyond_vwap_percent / 100)
        risk = entry_price - stop_loss
        take_profit = entry_price + risk * 2
        directional_day_target = session_high
        opposite_momentum_label = "first bearish momentum candle"
    else:
        action = "SELL"
        stop_loss = latest_vwap * (1 + stop_beyond_vwap_percent / 100)
        risk = stop_loss - entry_price
        take_profit = entry_price - risk * 2
        directional_day_target = session_low
        opposite_momentum_label = "first bullish momentum candle"

    raw_payload.update(
        {
            "trigger_level": {
                "type": "session_vwap",
                "direction": gap_direction,
                "price": latest_vwap,
            },
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
            "targets": {
                "day_extreme": directional_day_target,
                "two_r": take_profit,
                "opposite_momentum_exit": opposite_momentum_label,
            },
        }
    )
    if risk <= 0:
        return SignalResult(
            action="HOLD",
            reason="VWAP rejection matched, but the calculated stop beyond VWAP did not create positive risk.",
            candle_timestamp=_as_utc(latest_session_candle.candle_timestamp),
            price=entry_price,
            raw_payload=raw_payload,
        )

    volume_text = (
        f"{volume_ratio:.2f}x previous-bar volume"
        if volume_ratio is not None
        else "higher volume versus a zero-volume prior bar"
    )
    reason = (
        f"{action} after a {_format_percent(gap_percent)}% gap {gap_direction} and {minutes_from_open}-minute "
        f"VWAP rejection with {volume_text}. "
        f"SL {_format_strategy_price(stop_loss)}, target day extreme {_format_strategy_price(directional_day_target)} "
        f"or {_format_strategy_price(take_profit)} (2R), then exit on the {opposite_momentum_label}."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=_as_utc(latest_session_candle.candle_timestamp),
        price=entry_price,
        raw_payload=raw_payload,
    )


def evaluate_bollinger_rsi_reversal(
    candles: list[ProjectXMarketCandle],
    *,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_BOLLINGER_RSI_REVERSAL, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None

    rsi_period = int(params["rsi_period"])
    rsi_oversold = float(params["rsi_oversold"])
    rsi_overbought = float(params["rsi_overbought"])
    bollinger_period = int(params["bollinger_period"])
    bollinger_stddev = float(params["bollinger_stddev"])
    adx_period = int(params["adx_period"])
    adx_max = float(params["adx_max"])
    swing_stop_lookback_bars = int(params["swing_stop_lookback_bars"])
    stop_buffer_percent = float(params["stop_buffer_percent"])
    take_profit_mode = str(params["take_profit_mode"])
    take_profit_r_multiple = float(params["take_profit_r_multiple"])

    minimum_required = max(bollinger_period + 1, rsi_period + 2, adx_period * 2, swing_stop_lookback_bars)
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_BOLLINGER_RSI_REVERSAL,
        "settings": params,
        "closed_count": len(closed),
    }
    if len(closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {minimum_required} closed candles; found {len(closed)}.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    assert latest is not None
    setup = closed[-2]
    confirmation = closed[-1]
    closes = _candle_close_values(closed)
    rsi_values = _rsi_series(closes, period=rsi_period)
    adx_values = _adx_series(closed, period=adx_period)
    _setup_middle_band, setup_upper_band, setup_lower_band = _bollinger_band_at(
        closes,
        index=len(closed) - 2,
        period=bollinger_period,
        stddev_multiplier=bollinger_stddev,
    )
    confirmation_middle_band, _confirmation_upper_band, _confirmation_lower_band = _bollinger_band_at(
        closes,
        index=len(closed) - 1,
        period=bollinger_period,
        stddev_multiplier=bollinger_stddev,
    )
    _session_keys, session_vwaps = _session_vwap_values(closed)

    setup_index = len(closed) - 2
    confirmation_index = len(closed) - 1
    setup_rsi = rsi_values[setup_index]
    confirmation_adx = adx_values[confirmation_index]
    confirmation_vwap = session_vwaps[confirmation_index]
    confirmation_open = float(confirmation.open_price)
    confirmation_close = float(confirmation.close_price)
    setup_close = float(setup.close_price)

    raw_payload.update(
        {
            "setup": {
                "timestamp": _as_utc(setup.candle_timestamp).isoformat(),
                "close": setup_close,
                "rsi": setup_rsi,
                "upper_band": setup_upper_band,
                "lower_band": setup_lower_band,
            },
            "confirmation": {
                "timestamp": _as_utc(confirmation.candle_timestamp).isoformat(),
                "open": confirmation_open,
                "close": confirmation_close,
                "middle_band": confirmation_middle_band,
                "adx": confirmation_adx,
                "vwap": confirmation_vwap,
            },
        }
    )

    if (
        setup_rsi is None
        or setup_upper_band is None
        or setup_lower_band is None
        or confirmation_middle_band is None
        or confirmation_adx is None
    ):
        return SignalResult(
            action="HOLD",
            reason="RSI, Bollinger Bands, or ADX is not available for the setup and confirmation candles.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    confirmation_is_green = confirmation_close > confirmation_open
    confirmation_is_red = confirmation_close < confirmation_open
    long_setup = setup_rsi < rsi_oversold and setup_close < setup_lower_band
    short_setup = setup_rsi > rsi_overbought and setup_close > setup_upper_band
    range_filter_pass = confirmation_adx <= adx_max
    raw_payload["range_filter"] = {
        "adx": confirmation_adx,
        "adx_max": adx_max,
        "passed": range_filter_pass,
    }

    if not long_setup and not short_setup:
        return SignalResult(
            action="HOLD",
            reason="Previous candle did not satisfy the RSI and Bollinger Band reversal setup.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if not range_filter_pass:
        return SignalResult(
            action="HOLD",
            reason=f"Reversal setup formed, but ADX {confirmation_adx:.1f} is above the {adx_max:.1f} range threshold.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    if long_setup and not confirmation_is_green:
        return SignalResult(
            action="HOLD",
            reason="Long reversal setup formed, but the confirmation candle did not close green.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )
    if short_setup and not confirmation_is_red:
        return SignalResult(
            action="HOLD",
            reason="Short reversal setup formed, but the confirmation candle did not close red.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    action = "BUY" if long_setup else "SELL"
    recent_window = closed[-swing_stop_lookback_bars:]
    swing_low = min(float(candle.low_price) for candle in recent_window)
    swing_high = max(float(candle.high_price) for candle in recent_window)
    if action == "BUY":
        stop_anchor = swing_low
        stop_loss = stop_anchor * (1 - stop_buffer_percent / 100)
        risk = confirmation_close - stop_loss
    else:
        stop_anchor = swing_high
        stop_loss = stop_anchor * (1 + stop_buffer_percent / 100)
        risk = stop_loss - confirmation_close

    raw_payload.update(
        {
            "setup_direction": action,
            "swing_stop": {
                "lookback_bars": swing_stop_lookback_bars,
                "anchor_price": stop_anchor,
                "buffer_percent": stop_buffer_percent,
            },
        }
    )
    if risk <= 0:
        raw_payload.update({"stop_loss": stop_loss, "risk": risk})
        return SignalResult(
            action="HOLD",
            reason="The recent swing stop would not create positive risk on the confirmation candle.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    take_profit = _bollinger_rsi_take_profit(
        action=action,
        price=confirmation_close,
        middle_band=confirmation_middle_band,
        session_vwap=confirmation_vwap,
        risk=risk,
        mode=take_profit_mode,
        r_multiple=take_profit_r_multiple,
    )
    if take_profit is None:
        return SignalResult(
            action="HOLD",
            reason="Selected take-profit mode could not be calculated on the confirmation candle.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    reward = take_profit - confirmation_close if action == "BUY" else confirmation_close - take_profit
    if reward <= 0:
        raw_payload.update(
            {
                "stop_loss": stop_loss,
                "take_profit": take_profit,
                "risk": risk,
                "reward": reward,
            }
        )
        return SignalResult(
            action="HOLD",
            reason="The selected take-profit mode does not produce a favorable target on the confirmation candle.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    reward_r = reward / risk if risk > 0 else None
    raw_payload.update(
        {
            "take_profit_mode": take_profit_mode,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
            "reward": reward,
            "reward_r": reward_r,
        }
    )
    reason = (
        f"{action} after RSI {setup_rsi:.1f} and a close "
        f"{'below' if action == 'BUY' else 'above'} the {'lower' if action == 'BUY' else 'upper'} band, "
        f"with the next candle closing {'green' if action == 'BUY' else 'red'}. "
        f"ADX {confirmation_adx:.1f}. SL {_format_strategy_price(stop_loss)}, TP {_format_strategy_price(take_profit)}."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=latest_timestamp,
        price=latest_price,
        raw_payload=raw_payload,
    )


def evaluate_support_resistance_levels(
    *,
    higher_timeframe_candles: list[ProjectXMarketCandle],
    lower_timeframe_candles: list[ProjectXMarketCandle],
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_SUPPORT_RESISTANCE, strategy_params)
    bars_per_timeframe = int(params["bars_per_timeframe"])
    swing_window = int(params["swing_window"])
    tolerance_percent = float(params["level_tolerance_percent"])
    stop_beyond_percent = float(params["stop_beyond_level_percent"])
    reward_multiple = float(params["take_profit_r_multiple"])
    context = _build_level_strategy_context(
        higher_timeframe_candles=higher_timeframe_candles,
        lower_timeframe_candles=lower_timeframe_candles,
        bars_per_timeframe=bars_per_timeframe,
        swing_window=swing_window,
        tolerance_percent=tolerance_percent,
        strategy_type=_STRATEGY_SUPPORT_RESISTANCE,
        params=params,
    )
    minimum_required = swing_window

    if len(context.higher_closed) < minimum_required or len(context.lower_closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {minimum_required} closed 4H and 1H candles; "
                f"found {len(context.higher_closed)} 4H and {len(context.lower_closed)} 1H."
            ),
            candle_timestamp=context.latest_timestamp,
            price=context.latest_price,
            raw_payload=context.raw_payload,
        )

    assert context.latest is not None
    price = float(context.latest.close_price)
    raw_payload = dict(context.raw_payload)

    if context.nearest_touch is None:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Price {_format_strategy_price(price)} is not within "
                f"{_format_percent(tolerance_percent)}% of a filtered support or resistance level."
            ),
            candle_timestamp=context.latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    level, distance_percent = context.nearest_touch
    is_support = level.side == "support"
    action = "BUY" if is_support else "SELL"
    if is_support:
        stop_loss = level.price * (1 - stop_beyond_percent / 100)
        risk = price - stop_loss
        take_profit = price + risk * reward_multiple
    else:
        stop_loss = level.price * (1 + stop_beyond_percent / 100)
        risk = stop_loss - price
        take_profit = price - risk * reward_multiple

    if risk <= 0:
        raw_payload["trigger_level"] = _serialize_support_resistance_level(level)
        raw_payload["distance_percent"] = distance_percent
        raw_payload["stop_loss"] = stop_loss
        raw_payload["take_profit"] = take_profit
        return SignalResult(
            action="HOLD",
            reason="Support/resistance level was touched, but the calculated risk was not positive.",
            candle_timestamp=context.latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    raw_payload.update(
        {
            "trigger_level": _serialize_support_resistance_level(level),
            "distance_percent": distance_percent,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
        }
    )
    side_name = "support" if is_support else "resistance"
    reason = (
        f"{action} within {_format_percent(distance_percent)}% of {level.timeframe} {side_name} "
        f"{_format_strategy_price(level.price)}. SL {_format_strategy_price(stop_loss)}, "
        f"TP {_format_strategy_price(take_profit)} ({_format_percent(reward_multiple)}R)."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=context.latest_timestamp,
        price=price,
        raw_payload=raw_payload,
    )


def evaluate_liquidity_sweep_retest(
    *,
    higher_timeframe_candles: list[ProjectXMarketCandle],
    lower_timeframe_candles: list[ProjectXMarketCandle],
    fast_period: int,
    slow_period: int,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    _validate_strategy_periods(fast_period, slow_period)
    params = _normalize_strategy_params(_STRATEGY_LIQUIDITY_SWEEP_RETEST, strategy_params)
    bars_per_timeframe = int(params["bars_per_timeframe"])
    swing_window = int(params["swing_window"])
    tolerance_percent = float(params["level_tolerance_percent"])
    reclaim_within_bars = int(params["reclaim_within_bars"])
    retest_within_bars = int(params["retest_within_bars"])
    stop_beyond_sweep_percent = float(params["stop_beyond_sweep_percent"])
    take_profit_mode = str(params["take_profit_mode"])
    context = _build_level_strategy_context(
        higher_timeframe_candles=higher_timeframe_candles,
        lower_timeframe_candles=lower_timeframe_candles,
        bars_per_timeframe=bars_per_timeframe,
        swing_window=swing_window,
        tolerance_percent=tolerance_percent,
        strategy_type=_STRATEGY_LIQUIDITY_SWEEP_RETEST,
        params=params,
    )
    minimum_higher_required = max(swing_window, slow_period)
    minimum_lower_required = max(swing_window, reclaim_within_bars + retest_within_bars + 2)
    raw_payload = dict(context.raw_payload)
    raw_payload["bias_periods"] = {"fast_period": fast_period, "slow_period": slow_period}

    if len(context.higher_closed) < minimum_higher_required or len(context.lower_closed) < minimum_lower_required:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {minimum_higher_required} closed 4H candles and "
                f"{minimum_lower_required} closed 1H candles; found {len(context.higher_closed)} 4H "
                f"and {len(context.lower_closed)} 1H."
            ),
            candle_timestamp=context.latest_timestamp,
            price=context.latest_price,
            raw_payload=raw_payload,
        )

    assert context.latest is not None
    bias, bias_metrics = _moving_average_bias(context.higher_closed, fast_period=fast_period, slow_period=slow_period)
    raw_payload["higher_timeframe_bias"] = {"bias": bias, **bias_metrics}
    if bias == "neutral":
        return SignalResult(
            action="HOLD",
            reason=f"4H bias is neutral on the configured {fast_period}/{slow_period} SMA filter.",
            candle_timestamp=context.latest_timestamp,
            price=context.latest_price,
            raw_payload=raw_payload,
        )

    setup = _find_liquidity_sweep_retest_setup(
        action="BUY" if bias == "bullish" else "SELL",
        levels=context.supports if bias == "bullish" else context.resistances,
        opposite_levels=context.resistances if bias == "bullish" else context.supports,
        candles=context.lower_closed,
        tolerance_percent=tolerance_percent,
        reclaim_within_bars=reclaim_within_bars,
        retest_within_bars=retest_within_bars,
        stop_beyond_sweep_percent=stop_beyond_sweep_percent,
        take_profit_mode=take_profit_mode,
    )
    if setup is None:
        side_text = "support" if bias == "bullish" else "resistance"
        direction_text = "bullish" if bias == "bullish" else "bearish"
        return SignalResult(
            action="HOLD",
            reason=(
                f"4H bias is {direction_text}, but no {side_text} sweep reclaimed and retested "
                "on the latest 1H candle."
            ),
            candle_timestamp=context.latest_timestamp,
            price=context.latest_price,
            raw_payload=raw_payload,
        )

    raw_payload.update(
        {
            "trigger_level": _serialize_support_resistance_level(setup.trigger_level),
            "sweep_candle": _serialize_strategy_candle(setup.sweep_candle),
            "reclaim_candle": _serialize_strategy_candle(setup.reclaim_candle),
            "retest_candle": _serialize_strategy_candle(setup.retest_candle),
            "stop_loss": setup.stop_loss,
            "take_profit": setup.take_profit,
            "risk": setup.risk,
            "reward_r": setup.reward_r,
            "take_profit_mode": setup.target_mode,
            "target_source": setup.target_source,
        }
    )
    if setup.target_level is not None:
        raw_payload["target_level"] = _serialize_support_resistance_level(setup.target_level)

    level_side = "low" if setup.action == "BUY" else "high"
    retest_phrase = "holding the retest" if setup.action == "BUY" else "holding the retest from below"
    reason = (
        f"{setup.action} reclaimed {setup.trigger_level.timeframe} liquidity {level_side} "
        f"{_format_strategy_price(setup.trigger_level.price)} after sweeping "
        f"{_format_strategy_price(_strategy_candle_extreme(setup.sweep_candle, setup.action))} and {retest_phrase}. "
        f"4H bias {bias} on {fast_period}/{slow_period} SMA. "
        f"SL {_format_strategy_price(setup.stop_loss)}, TP {_format_strategy_price(setup.take_profit)} "
        f"({_liquidity_target_label(setup)})."
    )
    return SignalResult(
        action=setup.action,
        reason=reason,
        candle_timestamp=context.latest_timestamp,
        price=float(context.latest.close_price),
        raw_payload=raw_payload,
    )


def evaluate_macd_support_resistance(
    *,
    higher_timeframe_candles: list[ProjectXMarketCandle],
    lower_timeframe_candles: list[ProjectXMarketCandle],
    fast_period: int,
    slow_period: int,
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    _validate_strategy_periods(fast_period, slow_period)
    params = _normalize_strategy_params(_STRATEGY_MACD_SUPPORT_RESISTANCE, strategy_params)
    bars_per_timeframe = int(params["bars_per_timeframe"])
    swing_window = int(params["swing_window"])
    tolerance_percent = float(params["level_tolerance_percent"])
    signal_period = int(params["signal_period"])
    atr_period = int(params["atr_period"])
    initial_stop_atr_multiplier = float(params["initial_stop_atr_multiplier"])
    trailing_stop_mode = str(params["trailing_stop_mode"])
    trailing_atr_multiplier = float(params["trailing_atr_multiplier"])
    trailing_ma_period = int(params["trailing_ma_period"])
    context = _build_level_strategy_context(
        higher_timeframe_candles=higher_timeframe_candles,
        lower_timeframe_candles=lower_timeframe_candles,
        bars_per_timeframe=bars_per_timeframe,
        swing_window=swing_window,
        tolerance_percent=tolerance_percent,
        strategy_type=_STRATEGY_MACD_SUPPORT_RESISTANCE,
        params=params,
    )
    required_lower_candles = max(
        swing_window,
        slow_period + signal_period,
        atr_period + 1,
        trailing_ma_period if trailing_stop_mode == _TRAILING_STOP_MODE_MOVING_AVERAGE else 0,
    )
    raw_payload = dict(context.raw_payload)
    raw_payload["requirements"] = {
        "minimum_4h": swing_window,
        "minimum_1h": required_lower_candles,
        "fast_period": fast_period,
        "slow_period": slow_period,
        "signal_period": signal_period,
        "atr_period": atr_period,
    }

    if len(context.higher_closed) < swing_window or len(context.lower_closed) < required_lower_candles:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {swing_window} closed 4H candles and {required_lower_candles} closed 1H candles; "
                f"found {len(context.higher_closed)} 4H and {len(context.lower_closed)} 1H."
            ),
            candle_timestamp=context.latest_timestamp,
            price=context.latest_price,
            raw_payload=raw_payload,
        )

    if context.latest is None:
        return SignalResult(
            action="HOLD",
            reason="Need closed 1H candles to evaluate MACD near support and resistance.",
            candle_timestamp=None,
            price=None,
            raw_payload=raw_payload,
        )

    closes = [float(candle.close_price) for candle in context.lower_closed]
    macd_state = _macd_state(closes, fast_period=fast_period, slow_period=slow_period, signal_period=signal_period)
    atr_values = _atr_series(context.lower_closed, period=atr_period)
    latest_atr = atr_values[-1] if atr_values else None
    raw_payload["indicator_state"] = {
        "macd": macd_state,
        "atr": latest_atr,
    }
    if macd_state is None or latest_atr is None or latest_atr <= 0:
        return SignalResult(
            action="HOLD",
            reason="MACD or ATR is not available on the latest closed candle.",
            candle_timestamp=context.latest_timestamp,
            price=context.latest_price,
            raw_payload=raw_payload,
        )

    price = float(context.latest.close_price)
    if context.nearest_touch is None:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Price {_format_strategy_price(price)} is not within "
                f"{_format_percent(tolerance_percent)}% of a filtered support or resistance level."
            ),
            candle_timestamp=context.latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    level, distance_percent = context.nearest_touch
    is_support = level.side == "support"
    bullish_signal = bool(macd_state["bullish_signal_cross"])
    bullish_zero = bool(macd_state["bullish_zero_cross"])
    bearish_signal = bool(macd_state["bearish_signal_cross"])
    bearish_zero = bool(macd_state["bearish_zero_cross"])
    bullish_trigger = bullish_signal or bullish_zero
    bearish_trigger = bearish_signal or bearish_zero
    if is_support and not bullish_trigger:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Price is near {level.timeframe} support {_format_strategy_price(level.price)}, "
                "but MACD did not cross above the signal or zero line."
            ),
            candle_timestamp=context.latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )
    if not is_support and not bearish_trigger:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Price is near {level.timeframe} resistance {_format_strategy_price(level.price)}, "
                "but MACD did not cross below the signal or zero line."
            ),
            candle_timestamp=context.latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    action = "BUY" if is_support else "SELL"
    stop_distance = latest_atr * initial_stop_atr_multiplier
    stop_loss = price - stop_distance if action == "BUY" else price + stop_distance
    risk = stop_distance
    if risk <= 0:
        raw_payload["trigger_level"] = _serialize_support_resistance_level(level)
        raw_payload["distance_percent"] = distance_percent
        raw_payload["stop_loss"] = stop_loss
        raw_payload["atr"] = latest_atr
        return SignalResult(
            action="HOLD",
            reason="MACD trigger fired near a level, but the ATR-based stop was not valid.",
            candle_timestamp=context.latest_timestamp,
            price=price,
            raw_payload=raw_payload,
        )

    trigger_description = _macd_trigger_description(
        signal_cross=bullish_signal if action == "BUY" else bearish_signal,
        zero_cross=bullish_zero if action == "BUY" else bearish_zero,
    )
    trailing_stop = _build_macd_support_resistance_trailing_stop(
        action=action,
        price=price,
        level=level,
        atr=latest_atr,
        atr_period=atr_period,
        trailing_stop_mode=trailing_stop_mode,
        trailing_atr_multiplier=trailing_atr_multiplier,
        trailing_ma_period=trailing_ma_period,
        closes=closes,
        swing_window=swing_window,
    )
    raw_payload.update(
        {
            "trigger_level": _serialize_support_resistance_level(level),
            "distance_percent": distance_percent,
            "stop_loss": stop_loss,
            "risk": risk,
            "atr": latest_atr,
            "entry_trigger": trigger_description,
            "trailing_stop": trailing_stop,
        }
    )
    side_name = "support" if is_support else "resistance"
    reason = (
        f"{action} on MACD {trigger_description} within {_format_percent(distance_percent)}% of "
        f"{level.timeframe} {side_name} {_format_strategy_price(level.price)}. "
        f"Initial SL {_format_strategy_price(stop_loss)} ({initial_stop_atr_multiplier:.2f} ATR), "
        f"trailing via {_format_trailing_stop_mode(trailing_stop_mode)}."
    )
    return SignalResult(
        action=action,
        reason=reason,
        candle_timestamp=context.latest_timestamp,
        price=price,
        raw_payload=raw_payload,
    )


def _build_level_strategy_context(
    *,
    higher_timeframe_candles: list[ProjectXMarketCandle],
    lower_timeframe_candles: list[ProjectXMarketCandle],
    bars_per_timeframe: int,
    swing_window: int,
    tolerance_percent: float,
    strategy_type: str,
    params: dict[str, Any],
) -> LevelStrategyContext:
    higher_closed = _closed_candles(higher_timeframe_candles)[-bars_per_timeframe:]
    lower_closed = _closed_candles(lower_timeframe_candles)[-bars_per_timeframe:]
    latest = lower_closed[-1] if lower_closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    raw_levels = [
        *_detect_support_resistance_levels(higher_closed, timeframe="4H", window_size=swing_window),
        *_detect_support_resistance_levels(lower_closed, timeframe="1H", window_size=swing_window),
    ]
    supports = _filter_clustered_levels(
        [level for level in raw_levels if level.side == "support"],
        tolerance_percent=tolerance_percent,
    )
    resistances = _filter_clustered_levels(
        [level for level in raw_levels if level.side == "resistance"],
        tolerance_percent=tolerance_percent,
    )
    support_touch = None
    resistance_touch = None
    nearest_touch = None
    if latest_price is not None:
        support_touch = _nearest_level_touch(
            levels=supports,
            price=latest_price,
            side="support",
            tolerance_percent=tolerance_percent,
        )
        resistance_touch = _nearest_level_touch(
            levels=resistances,
            price=latest_price,
            side="resistance",
            tolerance_percent=tolerance_percent,
        )
        nearest_touch = _choose_nearest_touch(support_touch, resistance_touch)

    return LevelStrategyContext(
        higher_closed=higher_closed,
        lower_closed=lower_closed,
        latest=latest,
        latest_timestamp=latest_timestamp,
        latest_price=latest_price,
        raw_levels=raw_levels,
        supports=supports,
        resistances=resistances,
        support_touch=support_touch,
        resistance_touch=resistance_touch,
        nearest_touch=nearest_touch,
        raw_payload={
            "strategy_type": strategy_type,
            "settings": params,
            "closed_counts": {"4H": len(higher_closed), "1H": len(lower_closed)},
            "raw_level_count": len(raw_levels),
            "support_levels": [_serialize_support_resistance_level(level) for level in supports],
            "resistance_levels": [_serialize_support_resistance_level(level) for level in resistances],
        },
    )


def _moving_average_bias(
    candles: list[ProjectXMarketCandle],
    *,
    fast_period: int,
    slow_period: int,
) -> tuple[str, dict[str, float]]:
    closes = [float(candle.close_price) for candle in candles]
    current_fast = _average(closes[-fast_period:])
    current_slow = _average(closes[-slow_period:])
    latest_close = closes[-1]
    if current_fast > current_slow and latest_close >= current_slow:
        bias = "bullish"
    elif current_fast < current_slow and latest_close <= current_slow:
        bias = "bearish"
    else:
        bias = "neutral"
    return bias, {
        "latest_close": latest_close,
        "current_fast": current_fast,
        "current_slow": current_slow,
    }


def _find_liquidity_sweep_retest_setup(
    *,
    action: str,
    levels: list[SupportResistanceLevel],
    opposite_levels: list[SupportResistanceLevel],
    candles: list[ProjectXMarketCandle],
    tolerance_percent: float,
    reclaim_within_bars: int,
    retest_within_bars: int,
    stop_beyond_sweep_percent: float,
    take_profit_mode: str,
) -> LiquiditySweepRetestSetup | None:
    if len(candles) < 2:
        return None

    latest_index = len(candles) - 1
    latest = candles[latest_index]
    latest_timestamp = _as_utc(latest.candle_timestamp)
    entry_price = float(latest.close_price)
    candidates: list[LiquiditySweepRetestSetup] = []

    for level in levels:
        if level.timestamp >= latest_timestamp:
            continue
        if not _liquidity_retest_holds(
            candle=latest,
            action=action,
            level_price=level.price,
            tolerance_percent=tolerance_percent,
        ):
            continue

        reclaim_start_index = max(0, latest_index - retest_within_bars)
        for reclaim_index in range(latest_index - 1, reclaim_start_index - 1, -1):
            reclaim_candle = candles[reclaim_index]
            if _as_utc(reclaim_candle.candle_timestamp) <= level.timestamp:
                continue
            if action == "BUY" and float(reclaim_candle.close_price) < level.price:
                continue
            if action == "SELL" and float(reclaim_candle.close_price) > level.price:
                continue

            sweep_start_index = max(0, reclaim_index - reclaim_within_bars)
            sweep_candidates = [
                candles[index]
                for index in range(sweep_start_index, reclaim_index + 1)
                if _as_utc(candles[index].candle_timestamp) > level.timestamp
                and _is_liquidity_sweep_candle(candles[index], action=action, level_price=level.price)
            ]
            if not sweep_candidates:
                continue

            sweep_candle = (
                min(sweep_candidates, key=lambda candle: float(candle.low_price))
                if action == "BUY"
                else max(sweep_candidates, key=lambda candle: float(candle.high_price))
            )
            sweep_extreme = _strategy_candle_extreme(sweep_candle, action)
            latest_extreme = _strategy_candle_extreme(latest, action)
            if action == "BUY" and latest_extreme < sweep_extreme:
                continue
            if action == "SELL" and latest_extreme > sweep_extreme:
                continue

            stop_loss = (
                sweep_extreme * (1 - stop_beyond_sweep_percent / 100)
                if action == "BUY"
                else sweep_extreme * (1 + stop_beyond_sweep_percent / 100)
            )
            risk = entry_price - stop_loss if action == "BUY" else stop_loss - entry_price
            if risk <= 0:
                continue

            take_profit, target_level, target_source = _resolve_liquidity_sweep_take_profit(
                action=action,
                entry_price=entry_price,
                risk=risk,
                take_profit_mode=take_profit_mode,
                opposite_levels=opposite_levels,
            )
            if take_profit is None:
                continue

            reward = take_profit - entry_price if action == "BUY" else entry_price - take_profit
            if reward <= 0:
                continue

            candidates.append(
                LiquiditySweepRetestSetup(
                    action=action,
                    trigger_level=level,
                    sweep_candle=sweep_candle,
                    reclaim_candle=reclaim_candle,
                    retest_candle=latest,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    risk=risk,
                    reward_r=reward / risk,
                    target_mode=take_profit_mode,
                    target_source=target_source,
                    target_level=target_level,
                )
            )
            break

    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (
            item.trigger_level.score,
            item.reward_r,
            _as_utc(item.reclaim_candle.candle_timestamp).timestamp(),
        ),
    )


def _liquidity_retest_holds(
    *,
    candle: ProjectXMarketCandle,
    action: str,
    level_price: float,
    tolerance_percent: float,
) -> bool:
    tolerance_multiplier = tolerance_percent / 100
    if action == "BUY":
        return float(candle.low_price) <= level_price * (1 + tolerance_multiplier) and float(candle.close_price) >= level_price
    return float(candle.high_price) >= level_price * (1 - tolerance_multiplier) and float(candle.close_price) <= level_price


def _is_liquidity_sweep_candle(
    candle: ProjectXMarketCandle,
    *,
    action: str,
    level_price: float,
) -> bool:
    if action == "BUY":
        return float(candle.low_price) < level_price
    return float(candle.high_price) > level_price


def _resolve_liquidity_sweep_take_profit(
    *,
    action: str,
    entry_price: float,
    risk: float,
    take_profit_mode: str,
    opposite_levels: list[SupportResistanceLevel],
) -> tuple[float | None, SupportResistanceLevel | None, str]:
    if take_profit_mode == _LIQUIDITY_SWEEP_TARGET_MODE_NEXT_POOL:
        if action == "BUY":
            candidates = [level for level in opposite_levels if level.price > entry_price]
            if not candidates:
                return None, None, "next_liquidity_unavailable"
            target_level = min(candidates, key=lambda level: (level.price, -level.score))
        else:
            candidates = [level for level in opposite_levels if level.price < entry_price]
            if not candidates:
                return None, None, "next_liquidity_unavailable"
            target_level = max(candidates, key=lambda level: (level.price, level.score))
        return target_level.price, target_level, f"next_{target_level.timeframe.lower()}_{target_level.side}"

    reward_multiple = 3.0 if take_profit_mode == _LIQUIDITY_SWEEP_TARGET_MODE_3R else 2.0
    take_profit = entry_price + risk * reward_multiple if action == "BUY" else entry_price - risk * reward_multiple
    return take_profit, None, f"{int(reward_multiple)}r"


def _liquidity_target_label(setup: LiquiditySweepRetestSetup) -> str:
    if setup.target_level is None:
        return "3R" if setup.target_mode == _LIQUIDITY_SWEEP_TARGET_MODE_3R else "2R"
    side_name = "support" if setup.target_level.side == "support" else "resistance"
    return f"next {setup.target_level.timeframe} {side_name}"


def _strategy_candle_extreme(candle: ProjectXMarketCandle, action: str) -> float:
    return float(candle.low_price) if action == "BUY" else float(candle.high_price)


def _serialize_strategy_candle(candle: ProjectXMarketCandle) -> dict[str, Any]:
    return {
        "timestamp": _as_utc(candle.candle_timestamp).isoformat(),
        "open": float(candle.open_price),
        "high": float(candle.high_price),
        "low": float(candle.low_price),
        "close": float(candle.close_price),
        "volume": float(candle.volume),
    }


def _macd_trigger_description(*, signal_cross: bool, zero_cross: bool) -> str:
    if signal_cross and zero_cross:
        return "signal-line and zero-line crossover"
    if signal_cross:
        return "signal-line crossover"
    return "zero-line crossover"


def _build_macd_support_resistance_trailing_stop(
    *,
    action: str,
    price: float,
    level: SupportResistanceLevel,
    atr: float,
    atr_period: int,
    trailing_stop_mode: str,
    trailing_atr_multiplier: float,
    trailing_ma_period: int,
    closes: list[float],
    swing_window: int,
) -> dict[str, Any]:
    if trailing_stop_mode == _TRAILING_STOP_MODE_SWING:
        return {
            "mode": trailing_stop_mode,
            "swing_window": swing_window,
            "reference_level": _serialize_support_resistance_level(level),
            "activation_price": price,
        }
    if trailing_stop_mode == _TRAILING_STOP_MODE_MOVING_AVERAGE:
        ema_values = _ema_series(closes, period=trailing_ma_period)
        reference_value = next((value for value in reversed(ema_values) if value is not None), None)
        return {
            "mode": trailing_stop_mode,
            "ma_type": "ema",
            "ma_period": trailing_ma_period,
            "reference_price": reference_value,
            "activation_price": price,
        }
    return {
        "mode": _TRAILING_STOP_MODE_ATR,
        "atr_period": atr_period,
        "atr_multiplier": trailing_atr_multiplier,
        "trail_offset": atr * trailing_atr_multiplier,
        "activation_price": price,
        "direction": action,
    }


def _format_trailing_stop_mode(value: str) -> str:
    if value == _TRAILING_STOP_MODE_MOVING_AVERAGE:
        return "moving average"
    return value


def _count_trailing_matching_candles(
    candles: list[ProjectXMarketCandle],
    *,
    predicate: Any,
) -> tuple[int, list[ProjectXMarketCandle]]:
    matched: list[ProjectXMarketCandle] = []
    for candle in reversed(candles):
        if not predicate(candle):
            break
        matched.append(candle)
    matched.reverse()
    return len(matched), matched


def _orb_take_profit(
    *,
    action: str,
    entry_price: float,
    risk: float,
    opening_range_size: float,
    target_mode: str,
) -> float:
    if target_mode == _ORB_TARGET_MODE_3R:
        return entry_price + risk * 3 if action == "BUY" else entry_price - risk * 3
    if target_mode == _ORB_TARGET_MODE_MEASURED_MOVE:
        return entry_price + opening_range_size if action == "BUY" else entry_price - opening_range_size
    return entry_price + risk * 2 if action == "BUY" else entry_price - risk * 2


def _orb_fibonacci_take_profit(
    *,
    action: str,
    entry_price: float,
    risk: float,
    target_mode: str,
    day_extreme: float,
) -> float:
    if target_mode == _ORB_TARGET_MODE_3R:
        return entry_price + risk * 3 if action == "BUY" else entry_price - risk * 3
    if target_mode == _ORB_TARGET_MODE_DAY_EXTREME:
        return day_extreme
    return entry_price + risk * 2 if action == "BUY" else entry_price - risk * 2


def _find_orb_breakout(
    candles: list[ProjectXMarketCandle],
    *,
    opening_range_high: float,
    opening_range_low: float,
) -> tuple[str, int] | None:
    for index, candle in enumerate(candles):
        high = float(candle.high_price)
        low = float(candle.low_price)
        close = float(candle.close_price)
        broke_above = high > opening_range_high and close >= opening_range_high
        broke_below = low < opening_range_low and close <= opening_range_low
        if broke_above and broke_below:
            return ("NONE", index)
        if broke_above:
            return ("BUY", index)
        if broke_below:
            return ("SELL", index)
    return None


def _price_range_overlaps_zone(*, low: float, high: float, zone_low: float, zone_high: float) -> bool:
    lower_bound = min(zone_low, zone_high)
    upper_bound = max(zone_low, zone_high)
    return high >= lower_bound and low <= upper_bound


def _nearest_orb_fib_trigger_level(
    *,
    action: str,
    latest_candle: ProjectXMarketCandle,
    fib_50: float,
    fib_618: float,
) -> dict[str, Any]:
    reference_price = float(latest_candle.low_price) if action == "BUY" else float(latest_candle.high_price)
    distances = {
        "fib_50": abs(reference_price - fib_50),
        "fib_61_8": abs(reference_price - fib_618),
    }
    if distances["fib_50"] <= distances["fib_61_8"]:
        return {"name": "fib_50", "price": fib_50}
    return {"name": "fib_61_8", "price": fib_618}


def _session_start_utc_for_reference(reference: datetime, session_start_time: str) -> datetime:
    session_start = _parse_session_time(session_start_time)
    local_reference = _as_utc(reference).astimezone(TRADING_TZ)
    return datetime.combine(local_reference.date(), session_start, tzinfo=TRADING_TZ).astimezone(timezone.utc)


def _is_session_opening_candle(candle: ProjectXMarketCandle, *, session_start_time: str) -> bool:
    timestamp = _as_utc(candle.candle_timestamp)
    return timestamp == _session_start_utc_for_reference(timestamp, session_start_time)


def _opening_session_candles(
    candles: list[ProjectXMarketCandle],
    *,
    session_start_time: str,
) -> list[ProjectXMarketCandle]:
    output: list[ProjectXMarketCandle] = []
    seen: set[datetime] = set()
    for candle in candles:
        if not _is_session_opening_candle(candle, session_start_time=session_start_time):
            continue
        timestamp = _as_utc(candle.candle_timestamp)
        if timestamp in seen:
            continue
        seen.add(timestamp)
        output.append(candle)
    return output


def _serialize_strategy_candle(candle: ProjectXMarketCandle) -> dict[str, Any]:
    return {
        "timestamp": _as_utc(candle.candle_timestamp).isoformat(),
        "open": float(candle.open_price),
        "high": float(candle.high_price),
        "low": float(candle.low_price),
        "close": float(candle.close_price),
        "volume": float(candle.volume),
    }


def _session_window_utc_for_reference(
    reference: datetime,
    *,
    start_text: str,
    end_text: str,
) -> tuple[datetime, datetime]:
    session_start = _parse_session_time(start_text)
    session_end = _parse_session_time(end_text)
    local_reference = _as_utc(reference).astimezone(TRADING_TZ)
    local_date = local_reference.date()

    if session_start <= session_end:
        start_local = datetime.combine(local_date, session_start, tzinfo=TRADING_TZ)
        end_local = datetime.combine(local_date, session_end, tzinfo=TRADING_TZ)
        return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)

    if local_reference.time() >= session_start:
        start_local = datetime.combine(local_date, session_start, tzinfo=TRADING_TZ)
        end_local = datetime.combine(local_date + timedelta(days=1), session_end, tzinfo=TRADING_TZ)
    else:
        start_local = datetime.combine(local_date - timedelta(days=1), session_start, tzinfo=TRADING_TZ)
        end_local = datetime.combine(local_date, session_end, tzinfo=TRADING_TZ)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _mean_reversion_take_profit(
    *,
    action: str,
    price: float,
    session_vwap: float,
    risk: float,
    mode: str,
    r_multiple: float,
) -> float:
    if mode == "half_vwap_distance":
        return price + (session_vwap - price) * 0.5
    if mode == "r_multiple":
        return price + risk * r_multiple if action == "BUY" else price - risk * r_multiple
    return session_vwap


def _bollinger_rsi_take_profit(
    *,
    action: str,
    price: float,
    middle_band: float | None,
    session_vwap: float | None,
    risk: float,
    mode: str,
    r_multiple: float,
) -> float | None:
    if mode == "vwap":
        return session_vwap
    if mode in {"two_r", "fixed_r"}:
        return price + risk * r_multiple if action == "BUY" else price - risk * r_multiple
    return middle_band


def _session_vwap_values(
    candles: list[ProjectXMarketCandle],
    *,
    session_start_time: str | None = None,
) -> tuple[list[str], list[float | None]]:
    cache = _sequence_indicator_cache(candles)
    cache_key = ("session_vwap", session_start_time)
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached

    session_keys: list[str] = []
    values: list[float | None] = []
    current_session_key: str | None = None
    cumulative_volume = 0.0
    cumulative_price_volume = 0.0
    current_vwap: float | None = None

    for candle in candles:
        session_key = _session_key_for_candle(candle, session_start_time=session_start_time)
        if session_key != current_session_key:
            current_session_key = session_key
            cumulative_volume = 0.0
            cumulative_price_volume = 0.0
            current_vwap = None

        volume = float(candle.volume or 0)
        if volume > 0:
            typical_price = (float(candle.high_price) + float(candle.low_price) + float(candle.close_price)) / 3
            cumulative_volume += volume
            cumulative_price_volume += typical_price * volume
            current_vwap = cumulative_price_volume / cumulative_volume

        session_keys.append(session_key)
        values.append(current_vwap)

    result = (session_keys, values)
    if cache is not None:
        cache[cache_key] = result
    return result


def _regular_session_date(candle: ProjectXMarketCandle) -> Any:
    return _as_utc(candle.candle_timestamp).astimezone(TRADING_TZ).date()


def _is_regular_session_candle(candle: ProjectXMarketCandle) -> bool:
    local_time = _as_utc(candle.candle_timestamp).astimezone(TRADING_TZ).time()
    return _REGULAR_SESSION_OPEN <= local_time <= _REGULAR_SESSION_CLOSE


def _regular_session_minutes_from_open(candle: ProjectXMarketCandle) -> int:
    local_time = _as_utc(candle.candle_timestamp).astimezone(TRADING_TZ).time()
    return (local_time.hour * 60 + local_time.minute) - (_REGULAR_SESSION_OPEN.hour * 60 + _REGULAR_SESSION_OPEN.minute)


def _has_recent_regular_session_vwap_bias(
    candles: list[ProjectXMarketCandle],
    session_vwaps: list[float | None],
    *,
    direction: str,
    lookback: int = 3,
) -> bool:
    if len(candles) < 2 or len(candles) != len(session_vwaps):
        return False

    start_index = max(0, len(candles) - lookback - 1)
    rows = list(zip(candles[start_index:-1], session_vwaps[start_index:-1]))
    if direction == "up":
        return any(vwap is not None and float(candle.close_price) > vwap for candle, vwap in rows)
    return any(vwap is not None and float(candle.close_price) < vwap for candle, vwap in rows)


def _session_key_for_candle(
    candle: ProjectXMarketCandle,
    *,
    session_start_time: str | None = None,
) -> str:
    timestamp = _as_utc(candle.candle_timestamp)
    if not session_start_time:
        return trading_day_date(timestamp).isoformat()

    session_time = _parse_session_time(session_start_time)
    local_timestamp = timestamp.astimezone(TRADING_TZ)
    session_date = local_timestamp.date()
    if local_timestamp.timetz().replace(tzinfo=None) < session_time:
        session_date -= timedelta(days=1)
    return session_date.isoformat()


def _bollinger_band_values(
    closes: list[float],
    *,
    period: int,
    stddev_multiplier: float,
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    normalized_period = max(1, int(period))
    cache = _sequence_indicator_cache(closes)
    cache_key = ("bollinger", normalized_period, float(stddev_multiplier))
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached

    middle: list[float | None] = [None] * len(closes)
    upper: list[float | None] = [None] * len(closes)
    lower: list[float | None] = [None] * len(closes)
    if len(closes) < normalized_period:
        result = (middle, upper, lower)
        if cache is not None:
            cache[cache_key] = result
        return result

    for index in range(normalized_period - 1, len(closes)):
        window = closes[index - normalized_period + 1 : index + 1]
        average = _average(window)
        variance = sum((value - average) ** 2 for value in window) / normalized_period
        deviation = variance ** 0.5
        middle[index] = average
        upper[index] = average + deviation * stddev_multiplier
        lower[index] = average - deviation * stddev_multiplier

    result = (middle, upper, lower)
    if cache is not None:
        cache[cache_key] = result
    return result


def _bollinger_band_at(
    closes: list[float],
    *,
    index: int,
    period: int,
    stddev_multiplier: float,
) -> tuple[float | None, float | None, float | None]:
    """Calculate one band point without rebuilding the unused historical series."""

    normalized_period = max(1, int(period))
    normalized_index = index if index >= 0 else len(closes) + index
    if normalized_index < normalized_period - 1 or normalized_index >= len(closes):
        return None, None, None

    cache = _sequence_indicator_cache(closes)
    cache_key = (
        "bollinger_at",
        normalized_index,
        normalized_period,
        float(stddev_multiplier),
    )
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached

    window = closes[
        normalized_index - normalized_period + 1 : normalized_index + 1
    ]
    average = _average(window)
    variance = sum((value - average) ** 2 for value in window) / normalized_period
    deviation = variance ** 0.5
    result = (
        average,
        average + deviation * stddev_multiplier,
        average - deviation * stddev_multiplier,
    )
    if cache is not None:
        cache[cache_key] = result
    return result


def _ema_series(values: list[float], *, period: int) -> list[float]:
    if not values:
        return []
    normalized_period = max(1, int(period))
    alpha = 2 / (normalized_period + 1)
    output = [float(values[0])]
    for value in values[1:]:
        output.append((float(value) * alpha) + (output[-1] * (1 - alpha)))
    return output


def _normalized_strategy_period_values(strategy_type: str, *, fast_period: int, slow_period: int) -> tuple[int, int]:
    if strategy_type == _STRATEGY_EMA_SCALPING:
        return 9, 15
    if strategy_type == _STRATEGY_EMA_TREND_PULLBACK:
        return _EMA_TREND_PULLBACK_FAST_PERIOD, _EMA_TREND_PULLBACK_SLOW_PERIOD
    return int(fast_period), int(slow_period)


def _ema_trend_pullback_stop_from_ema(*, action: str, ema_value: float, stop_buffer_percent: float) -> float:
    multiplier = stop_buffer_percent / 100
    if action == "BUY":
        return ema_value * (1 - multiplier)
    return ema_value * (1 + multiplier)


def _ema_trend_pullback_stop_from_swing(*, action: str, swing_level: float, stop_buffer_percent: float) -> float:
    multiplier = stop_buffer_percent / 100
    if action == "BUY":
        return swing_level * (1 - multiplier)
    return swing_level * (1 + multiplier)


def _select_ema_trend_pullback_stop(
    *,
    action: str,
    stop_reference: str,
    ema_stop: float,
    micro_swing_stop: float,
) -> tuple[str, float]:
    if stop_reference == "ema19":
        return "ema19", ema_stop
    if stop_reference == "micro_swing":
        return "micro_swing", micro_swing_stop
    if action == "BUY":
        return ("ema19", ema_stop) if ema_stop <= micro_swing_stop else ("micro_swing", micro_swing_stop)
    return ("ema19", ema_stop) if ema_stop >= micro_swing_stop else ("micro_swing", micro_swing_stop)


def _select_ema_trend_pullback_target(
    *,
    action: str,
    entry_price: float,
    target_mode: str,
    target_candidates: dict[str, float],
) -> tuple[str | None, float | None]:
    ordered_modes = [target_mode, "recent_swing", "2r", "3r"]
    seen: set[str] = set()
    for mode in ordered_modes:
        if mode in seen:
            continue
        seen.add(mode)
        candidate = target_candidates.get(mode)
        if candidate is None:
            continue
        if action == "BUY" and candidate > entry_price:
            return mode, candidate
        if action == "SELL" and candidate < entry_price:
            return mode, candidate
    return None, None


def _fisher_transform_series(candles: list[ProjectXMarketCandle], *, length: int) -> list[float]:
    normalized_length = max(2, int(length))
    medians = [(float(candle.high_price) + float(candle.low_price)) / 2 for candle in candles]
    values: list[float] = []
    fishers: list[float] = []
    for index, median in enumerate(medians):
        start = max(0, index - normalized_length + 1)
        window = medians[start : index + 1]
        highest = max(window)
        lowest = min(window)
        previous_value = values[-1] if values else 0.0
        if highest == lowest:
            transformed = previous_value
        else:
            normalized = ((median - lowest) / (highest - lowest)) - 0.5
            transformed = 0.66 * normalized + 0.67 * previous_value
        transformed = max(min(transformed, 0.999), -0.999)
        values.append(transformed)
        previous_fisher = fishers[-1] if fishers else 0.0
        fishers.append(0.5 * previous_fisher + 0.5 * math.log((1 + transformed) / (1 - transformed)))
    return fishers


def _percent_change(start: float, end: float) -> float:
    if start == 0:
        return 0.0 if end == 0 else float("inf")
    return ((end - start) / abs(start)) * 100


def _align_candles_by_timestamp(
    asset_candles: list[ProjectXMarketCandle],
    benchmark_candles: list[ProjectXMarketCandle],
) -> tuple[list[ProjectXMarketCandle], list[ProjectXMarketCandle]]:
    asset_by_timestamp = {_as_utc(candle.candle_timestamp): candle for candle in asset_candles}
    benchmark_by_timestamp = {_as_utc(candle.candle_timestamp): candle for candle in benchmark_candles}
    timestamps = sorted(set(asset_by_timestamp).intersection(benchmark_by_timestamp))
    return (
        [asset_by_timestamp[timestamp] for timestamp in timestamps],
        [benchmark_by_timestamp[timestamp] for timestamp in timestamps],
    )


def _relative_volume_ratio(candles: list[ProjectXMarketCandle], *, lookback_bars: int) -> float:
    if len(candles) < lookback_bars + 1:
        return 0.0
    latest_volume = float(candles[-1].volume or 0)
    history = [float(candle.volume or 0) for candle in candles[-lookback_bars - 1 : -1] if float(candle.volume or 0) > 0]
    if not history:
        return 0.0
    baseline = _average(history)
    if baseline <= 0:
        return 0.0
    return latest_volume / baseline


def _nearest_directional_level(
    levels: list[SupportResistanceLevel],
    *,
    price: float,
    side: str,
) -> SupportResistanceLevel | None:
    if side == "support":
        candidates = [level for level in levels if level.price <= price]
    else:
        candidates = [level for level in levels if level.price >= price]
    if not candidates:
        return None
    return min(candidates, key=lambda level: (abs(level.price - price), -level.score))


def _nearest_entry_reference(
    *,
    candle: ProjectXMarketCandle,
    price: float,
    side: str,
    tolerance_percent: float,
    candidates: list[tuple[str, float | None]],
) -> tuple[str, float] | None:
    touches: list[tuple[str, float, float]] = []
    candle_low = float(candle.low_price)
    candle_high = float(candle.high_price)
    for label, candidate_price in candidates:
        if candidate_price is None or candidate_price <= 0:
            continue
        distance_percent = _level_distance_percent(price, candidate_price)
        if distance_percent > tolerance_percent:
            continue
        if side == "BUY":
            if candle_low > candidate_price * (1 + tolerance_percent / 100):
                continue
            if price < candidate_price * (1 - tolerance_percent / 100):
                continue
        else:
            if candle_high < candidate_price * (1 - tolerance_percent / 100):
                continue
            if price > candidate_price * (1 + tolerance_percent / 100):
                continue
        touches.append((label, candidate_price, distance_percent))
    if not touches:
        return None
    label, candidate_price, _distance_percent = min(touches, key=lambda item: item[2])
    return label, candidate_price


def _long_stop_anchor(
    *,
    latest: ProjectXMarketCandle,
    support: SupportResistanceLevel | None,
    session_vwap: float | None,
    ema_value: float | None,
) -> float:
    price = float(latest.close_price)
    candidates = [
        candidate
        for candidate in [
            support.price if support is not None else None,
            session_vwap,
            ema_value,
            float(latest.low_price),
        ]
        if candidate is not None and candidate < price
    ]
    if not candidates:
        return float(latest.low_price)
    return min(candidates)


def _short_stop_anchor(
    *,
    latest: ProjectXMarketCandle,
    resistance: SupportResistanceLevel | None,
    session_vwap: float | None,
    ema_value: float | None,
) -> float:
    price = float(latest.close_price)
    candidates = [
        candidate
        for candidate in [
            resistance.price if resistance is not None else None,
            session_vwap,
            ema_value,
            float(latest.high_price),
        ]
        if candidate is not None and candidate > price
    ]
    if not candidates:
        return float(latest.high_price)
    return max(candidates)


def _mean_stretch_hit(price: float, *, mean: float | None, threshold_percent: float, side: str) -> bool:
    if mean is None:
        return False
    if side == "below":
        return price <= mean * (1 - threshold_percent / 100)
    return price >= mean * (1 + threshold_percent / 100)


def _mean_source_label(*, vwap_hit: bool, ema_hit: bool) -> str:
    if vwap_hit and ema_hit:
        return "VWAP and mean EMA"
    if vwap_hit:
        return "VWAP"
    return "mean EMA"


def evaluate_donchian_breakout(
    candles: list[ProjectXMarketCandle],
    *,
    strategy_params: dict[str, Any] | None = None,
    position_state: OpenPositionState | None = None,
    latest_entry_plan: dict[str, Any] | None = None,
    base_order_size: float = 1.0,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_DONCHIAN_BREAKOUT, strategy_params)
    closed = _closed_candles(candles)
    latest = closed[-1] if closed else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    entry_period = int(params["entry_period"])
    exit_period = int(params["exit_period"])
    atr_period = int(params["atr_period"])
    atr_stop_multiple = float(params["atr_stop_multiple"])
    reward_multiple = float(params["take_profit_r_multiple"])
    atr_trail_multiple = float(params["atr_trail_multiple"])
    reference_atr_percent = float(params["atr_size_reference_percent"])
    min_size_scale = float(params["min_size_scale"])
    current_position = position_state or OpenPositionState(net_qty=0.0, avg_entry_price=None, opened_at=None)
    minimum_required = max(entry_period + 1, exit_period + 1, atr_period + 1)
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_DONCHIAN_BREAKOUT,
        "settings": params,
        "closed_count": len(closed),
        "current_position_qty": current_position.net_qty,
        "position_side": current_position.side,
        "avg_entry_price": current_position.avg_entry_price,
        "opened_at": current_position.opened_at.isoformat() if current_position.opened_at is not None else None,
    }
    if latest_entry_plan:
        raw_payload["latest_entry_plan"] = latest_entry_plan

    if len(closed) < minimum_required:
        return SignalResult(
            action="HOLD",
            reason=f"Need at least {minimum_required} closed candles; found {len(closed)}.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    assert latest is not None
    previous = closed[-2]
    price = float(latest.close_price)
    latest_high = float(latest.high_price)
    latest_low = float(latest.low_price)
    previous_close = float(previous.close_price)
    upper_entry = max(float(candle.high_price) for candle in closed[-entry_period - 1 : -1])
    lower_entry = min(float(candle.low_price) for candle in closed[-entry_period - 1 : -1])
    upper_exit = max(float(candle.high_price) for candle in closed[-exit_period - 1 : -1])
    lower_exit = min(float(candle.low_price) for candle in closed[-exit_period - 1 : -1])
    atr = _atr_series(closed, period=atr_period)[-1]
    raw_payload["channels"] = {
        "entry_high": upper_entry,
        "entry_low": lower_entry,
        "exit_high": upper_exit,
        "exit_low": lower_exit,
    }
    if atr is None or atr <= 0:
        return SignalResult(
            action="HOLD",
            reason="ATR is not available on the latest closed candle for Donchian breakout evaluation.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    atr_percent = (atr / price * 100) if price > 0 else 0.0
    desired_entry_size, size_scale = _scaled_donchian_entry_size(
        base_order_size=base_order_size,
        atr_percent=atr_percent,
        reference_percent=reference_atr_percent,
        min_size_scale=min_size_scale,
    )
    raw_payload.update(
        {
            "atr": atr,
            "atr_percent": atr_percent,
            "desired_entry_size": desired_entry_size,
            "size_scale": size_scale,
            "base_order_size": float(base_order_size),
        }
    )
    long_breakout = price > upper_entry and previous_close <= upper_entry
    short_breakout = price < lower_entry and previous_close >= lower_entry

    def build_entry_payload(*, action: str, signal_category: str) -> dict[str, Any]:
        is_buy = action == "BUY"
        stop_loss = price - (atr * atr_stop_multiple) if is_buy else price + (atr * atr_stop_multiple)
        risk = abs(price - stop_loss)
        take_profit = price + (risk * reward_multiple) if is_buy else price - (risk * reward_multiple)
        effective_order_size = float(desired_entry_size)
        if signal_category == "reversal":
            effective_order_size = float(current_position.abs_qty + desired_entry_size)
        return {
            **raw_payload,
            "signal_category": signal_category,
            "entry_price": price,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "risk": risk,
            "trail_amount": atr * atr_trail_multiple,
            "exit_channel_price": lower_exit if is_buy else upper_exit,
            "effective_order_size": effective_order_size,
            "target_position_qty": float(desired_entry_size if is_buy else -desired_entry_size),
            "current_position_qty": float(current_position.net_qty),
        }

    def build_exit_payload(*, action: str, exit_reason: str, trigger_price: float, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = {
            **raw_payload,
            "signal_category": "exit",
            "exit_reason": exit_reason,
            "trigger_price": trigger_price,
            "effective_order_size": float(current_position.abs_qty),
            "target_position_qty": 0.0,
            "current_position_qty": float(current_position.net_qty),
        }
        if extra:
            payload.update(extra)
        return payload

    if current_position.side == "flat":
        if long_breakout:
            entry_payload = build_entry_payload(action="BUY", signal_category="entry")
            size_text = "" if size_scale >= 0.999 else f" Size scaled to {desired_entry_size} ({size_scale:.2f}x) because ATR is elevated."
            return SignalResult(
                action="BUY",
                reason=(
                    f"BUY on {entry_period}-bar Donchian breakout above {_format_strategy_price(upper_entry)}. "
                    f"ATR {_format_strategy_price(atr)} sets SL {_format_strategy_price(entry_payload['stop_loss'])}, "
                    f"TP {_format_strategy_price(entry_payload['take_profit'])}, exit channel {_format_strategy_price(lower_exit)}."
                    f"{size_text}"
                ),
                candle_timestamp=_as_utc(latest.candle_timestamp),
                price=price,
                raw_payload=entry_payload,
            )
        if short_breakout:
            entry_payload = build_entry_payload(action="SELL", signal_category="entry")
            size_text = "" if size_scale >= 0.999 else f" Size scaled to {desired_entry_size} ({size_scale:.2f}x) because ATR is elevated."
            return SignalResult(
                action="SELL",
                reason=(
                    f"SELL on {entry_period}-bar Donchian breakout below {_format_strategy_price(lower_entry)}. "
                    f"ATR {_format_strategy_price(atr)} sets SL {_format_strategy_price(entry_payload['stop_loss'])}, "
                    f"TP {_format_strategy_price(entry_payload['take_profit'])}, exit channel {_format_strategy_price(upper_exit)}."
                    f"{size_text}"
                ),
                candle_timestamp=_as_utc(latest.candle_timestamp),
                price=price,
                raw_payload=entry_payload,
            )
        return SignalResult(
            action="HOLD",
            reason=(
                f"No Donchian breakout: close {_format_strategy_price(price)} remains inside the "
                f"{entry_period}-bar channel {_format_strategy_price(lower_entry)}-{_format_strategy_price(upper_entry)}."
            ),
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=raw_payload,
        )

    entry_context = _candles_since_timestamp(closed, current_position.opened_at)
    highest_since_entry = max(float(candle.high_price) for candle in entry_context) if entry_context else latest_high
    lowest_since_entry = min(float(candle.low_price) for candle in entry_context) if entry_context else latest_low
    plan_stop_loss = _optional_float(latest_entry_plan.get("stop_loss")) if isinstance(latest_entry_plan, dict) else None
    plan_take_profit = _optional_float(latest_entry_plan.get("take_profit")) if isinstance(latest_entry_plan, dict) else None

    if current_position.side == "long":
        long_stop_loss = (
            plan_stop_loss
            if plan_stop_loss is not None
            else (current_position.avg_entry_price or price) - (atr * atr_stop_multiple)
        )
        long_trail_stop = highest_since_entry - (atr * atr_trail_multiple)
        if short_breakout:
            if current_position.abs_qty > desired_entry_size:
                return SignalResult(
                    action="SELL",
                    reason=f"SELL exit: price breached the {exit_period}-bar lower exit channel at {_format_strategy_price(lower_exit)}.",
                    candle_timestamp=_as_utc(latest.candle_timestamp),
                    price=price,
                    raw_payload=build_exit_payload(
                        action="SELL",
                        exit_reason="opposite_exit_channel",
                        trigger_price=lower_exit,
                        extra={"exit_channel_price": lower_exit},
                    ),
                )
            entry_payload = build_entry_payload(action="SELL", signal_category="reversal")
            return SignalResult(
                action="SELL",
                reason=(
                    f"SELL reversal on {entry_period}-bar downside breakout below {_format_strategy_price(lower_entry)}; "
                    f"the current long exits and flips short with SL {_format_strategy_price(entry_payload['stop_loss'])}."
                ),
                candle_timestamp=_as_utc(latest.candle_timestamp),
                price=price,
                raw_payload=entry_payload,
            )
        if latest_low <= long_stop_loss:
            return SignalResult(
                action="SELL",
                reason=f"SELL exit: ATR stop {_format_strategy_price(long_stop_loss)} was breached.",
                candle_timestamp=_as_utc(latest.candle_timestamp),
                price=price,
                raw_payload=build_exit_payload(
                    action="SELL",
                    exit_reason="atr_stop",
                    trigger_price=long_stop_loss,
                    extra={"stop_loss": long_stop_loss},
                ),
            )
        if plan_take_profit is not None and latest_high >= plan_take_profit:
            return SignalResult(
                action="SELL",
                reason=f"SELL exit: fixed-R target {_format_strategy_price(plan_take_profit)} was hit.",
                candle_timestamp=_as_utc(latest.candle_timestamp),
                price=price,
                raw_payload=build_exit_payload(
                    action="SELL",
                    exit_reason="fixed_r_target",
                    trigger_price=plan_take_profit,
                    extra={"take_profit": plan_take_profit},
                ),
            )
        if latest_low <= long_trail_stop:
            return SignalResult(
                action="SELL",
                reason=f"SELL exit: ATR trailing stop {_format_strategy_price(long_trail_stop)} was breached.",
                candle_timestamp=_as_utc(latest.candle_timestamp),
                price=price,
                raw_payload=build_exit_payload(
                    action="SELL",
                    exit_reason="atr_trail",
                    trigger_price=long_trail_stop,
                    extra={"trail_stop": long_trail_stop},
                ),
            )
        if latest_low <= lower_exit:
            return SignalResult(
                action="SELL",
                reason=f"SELL exit: price breached the {exit_period}-bar lower exit channel at {_format_strategy_price(lower_exit)}.",
                candle_timestamp=_as_utc(latest.candle_timestamp),
                price=price,
                raw_payload=build_exit_payload(
                    action="SELL",
                    exit_reason="opposite_exit_channel",
                    trigger_price=lower_exit,
                    extra={"exit_channel_price": lower_exit},
                ),
            )
        return SignalResult(
            action="HOLD",
            reason=(
                f"Long remains open. Exit channel {_format_strategy_price(lower_exit)}, "
                f"ATR stop {_format_strategy_price(long_stop_loss)}, trail {_format_strategy_price(long_trail_stop)}."
            ),
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=raw_payload,
        )

    short_stop_loss = (
        plan_stop_loss
        if plan_stop_loss is not None
        else (current_position.avg_entry_price or price) + (atr * atr_stop_multiple)
    )
    short_trail_stop = lowest_since_entry + (atr * atr_trail_multiple)
    if long_breakout:
        if current_position.abs_qty > desired_entry_size:
            return SignalResult(
                action="BUY",
                reason=f"BUY exit: price breached the {exit_period}-bar upper exit channel at {_format_strategy_price(upper_exit)}.",
                candle_timestamp=_as_utc(latest.candle_timestamp),
                price=price,
                raw_payload=build_exit_payload(
                    action="BUY",
                    exit_reason="opposite_exit_channel",
                    trigger_price=upper_exit,
                    extra={"exit_channel_price": upper_exit},
                ),
            )
        entry_payload = build_entry_payload(action="BUY", signal_category="reversal")
        return SignalResult(
            action="BUY",
            reason=(
                f"BUY reversal on {entry_period}-bar upside breakout above {_format_strategy_price(upper_entry)}; "
                f"the current short exits and flips long with SL {_format_strategy_price(entry_payload['stop_loss'])}."
            ),
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=entry_payload,
        )
    if latest_high >= short_stop_loss:
        return SignalResult(
            action="BUY",
            reason=f"BUY exit: ATR stop {_format_strategy_price(short_stop_loss)} was breached.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=build_exit_payload(
                action="BUY",
                exit_reason="atr_stop",
                trigger_price=short_stop_loss,
                extra={"stop_loss": short_stop_loss},
            ),
        )
    if plan_take_profit is not None and latest_low <= plan_take_profit:
        return SignalResult(
            action="BUY",
            reason=f"BUY exit: fixed-R target {_format_strategy_price(plan_take_profit)} was hit.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=build_exit_payload(
                action="BUY",
                exit_reason="fixed_r_target",
                trigger_price=plan_take_profit,
                extra={"take_profit": plan_take_profit},
            ),
        )
    if latest_high >= short_trail_stop:
        return SignalResult(
            action="BUY",
            reason=f"BUY exit: ATR trailing stop {_format_strategy_price(short_trail_stop)} was breached.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=build_exit_payload(
                action="BUY",
                exit_reason="atr_trail",
                trigger_price=short_trail_stop,
                extra={"trail_stop": short_trail_stop},
            ),
        )
    if latest_high >= upper_exit:
        return SignalResult(
            action="BUY",
            reason=f"BUY exit: price breached the {exit_period}-bar upper exit channel at {_format_strategy_price(upper_exit)}.",
            candle_timestamp=_as_utc(latest.candle_timestamp),
            price=price,
            raw_payload=build_exit_payload(
                action="BUY",
                exit_reason="opposite_exit_channel",
                trigger_price=upper_exit,
                extra={"exit_channel_price": upper_exit},
            ),
        )
    return SignalResult(
        action="HOLD",
        reason=(
            f"Short remains open. Exit channel {_format_strategy_price(upper_exit)}, "
            f"ATR stop {_format_strategy_price(short_stop_loss)}, trail {_format_strategy_price(short_trail_stop)}."
        ),
        candle_timestamp=_as_utc(latest.candle_timestamp),
        price=price,
        raw_payload=raw_payload,
    )


def evaluate_supertrend_pivot_points(
    *,
    signal_timeframe_candles: list[ProjectXMarketCandle],
    daily_candles: list[ProjectXMarketCandle],
    strategy_params: dict[str, Any] | None = None,
) -> SignalResult:
    params = _normalize_strategy_params(_STRATEGY_SUPERTREND_PIVOT, strategy_params)
    signal_closed = _closed_candles(signal_timeframe_candles)
    daily_closed = _closed_candles(daily_candles)[-int(params["daily_bars"]) :]
    latest = signal_closed[-1] if signal_closed else None
    previous = signal_closed[-2] if len(signal_closed) >= 2 else None
    latest_timestamp = _as_utc(latest.candle_timestamp) if latest is not None else None
    latest_price = float(latest.close_price) if latest is not None else None
    minimum_signal_candles = max(
        int(params["supertrend_period"]) + 2,
        int(params["chop_lookback_bars"]) + 1,
        5,
    )
    if len(signal_closed) < minimum_signal_candles or len(daily_closed) < 1:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Need at least {minimum_signal_candles} closed signal candles and 1 daily candle; "
                f"found {len(signal_closed)} signal and {len(daily_closed)} daily."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload={
                "strategy_type": _STRATEGY_SUPERTREND_PIVOT,
                "settings": params,
                "closed_counts": {"signal": len(signal_closed), "1D": len(daily_closed)},
            },
        )

    previous_day = daily_closed[-1]
    previous_day_high = float(previous_day.high_price)
    previous_day_low = float(previous_day.low_price)
    previous_day_close = float(previous_day.close_price)
    raw_payload: dict[str, Any] = {
        "strategy_type": _STRATEGY_SUPERTREND_PIVOT,
        "settings": params,
        "closed_counts": {"signal": len(signal_closed), "1D": len(daily_closed)},
        "daily_pivot_source": {
            "timestamp": _as_utc(previous_day.candle_timestamp).isoformat(),
            "high": previous_day_high,
            "low": previous_day_low,
            "close": previous_day_close,
        },
    }
    if previous_day_high <= previous_day_low:
        return SignalResult(
            action="HOLD",
            reason="Previous daily candle range is not usable for pivot calculations.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    pivot_levels = _build_classic_pivot_levels(previous_day)
    raw_payload["pivot_levels"] = [_serialize_pivot_level(level) for level in pivot_levels]
    supertrend_states = _compute_supertrend_states(
        signal_closed,
        period=int(params["supertrend_period"]),
        multiplier=float(params["supertrend_multiplier"]),
    )
    if len(supertrend_states) < 2:
        return SignalResult(
            action="HOLD",
            reason="Not enough signal candles to calculate Supertrend.",
            candle_timestamp=latest_timestamp,
            price=latest_price,
            raw_payload=raw_payload,
        )

    latest_signal = signal_closed[-1]
    latest_close = float(latest_signal.close_price)
    latest_state = supertrend_states[-1]
    raw_payload["supertrend"] = {
        "direction": latest_state.direction,
        "value": latest_state.value,
        "upper_band": latest_state.upper_band,
        "lower_band": latest_state.lower_band,
    }
    chop_metrics = _supertrend_chop_metrics(
        supertrend_states,
        signal_closed,
        lookback_bars=int(params["chop_lookback_bars"]),
        max_flips=int(params["chop_max_flips"]),
        max_range_percent=float(params["chop_max_range_percent"]),
    )
    raw_payload["chop"] = chop_metrics
    if chop_metrics["is_choppy"]:
        return SignalResult(
            action="HOLD",
            reason=(
                f"Skipping trade: Supertrend flipped {chop_metrics['flip_count']} times over the last "
                f"{chop_metrics['lookback_bars']} bars while price stayed within "
                f"{_format_percent(chop_metrics['range_percent'])}%."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_close,
            raw_payload=raw_payload,
        )

    tolerance_percent = float(params["pivot_tolerance_percent"])
    stop_beyond_percent = float(params["stop_beyond_level_percent"])
    reward_multiple = float(params["take_profit_r_multiple"])

    if latest_state.direction == "bullish":
        reclaim = _find_long_pivot_reclaim(
            pivot_levels,
            latest_signal,
            previous,
            tolerance_percent=tolerance_percent,
        )
        if reclaim is None:
            return SignalResult(
                action="HOLD",
                reason="Supertrend is bullish, but price did not reclaim a daily pivot or support level on the latest candle.",
                candle_timestamp=latest_timestamp,
                price=latest_close,
                raw_payload=raw_payload,
            )

        level, distance_percent = reclaim
        stop_loss = level.price * (1 - stop_beyond_percent / 100)
        risk = latest_close - stop_loss
        raw_payload.update(
            {
                "trigger_level": _serialize_pivot_level(level),
                "distance_percent": distance_percent,
                "stop_loss": stop_loss,
            }
        )
        if risk <= 0:
            return SignalResult(
                action="HOLD",
                reason="Bullish reclaim was detected, but the calculated long risk was not positive.",
                candle_timestamp=latest_timestamp,
                price=latest_close,
                raw_payload=raw_payload,
            )

        take_profit, next_level, r_target_price = _resolve_pivot_take_profit(
            pivot_levels,
            action="BUY",
            entry_price=latest_close,
            risk=risk,
            reward_multiple=reward_multiple,
        )
        take_profit_source = _describe_take_profit_source(next_level, selected_price=take_profit, r_target_price=r_target_price)
        raw_payload.update(
            {
                "take_profit": take_profit,
                "risk": risk,
                "r_target_price": r_target_price,
                "take_profit_source": take_profit_source,
                "next_target_level": _serialize_pivot_level(next_level) if next_level is not None else None,
            }
        )
        return SignalResult(
            action="BUY",
            reason=(
                f"BUY with Supertrend bullish after reclaiming daily {level.name} "
                f"{_format_strategy_price(level.price)}. SL {_format_strategy_price(stop_loss)}, "
                f"TP {_format_strategy_price(take_profit)} ({take_profit_source})."
            ),
            candle_timestamp=latest_timestamp,
            price=latest_close,
            raw_payload=raw_payload,
        )

    rejection = _find_short_pivot_rejection(
        pivot_levels,
        latest_signal,
        tolerance_percent=tolerance_percent,
    )
    if rejection is None:
        return SignalResult(
            action="HOLD",
            reason="Supertrend is bearish, but price did not reject a daily pivot or resistance level on the latest candle.",
            candle_timestamp=latest_timestamp,
            price=latest_close,
            raw_payload=raw_payload,
        )

    level, distance_percent = rejection
    stop_loss = level.price * (1 + stop_beyond_percent / 100)
    risk = stop_loss - latest_close
    raw_payload.update(
        {
            "trigger_level": _serialize_pivot_level(level),
            "distance_percent": distance_percent,
            "stop_loss": stop_loss,
        }
    )
    if risk <= 0:
        return SignalResult(
            action="HOLD",
            reason="Bearish rejection was detected, but the calculated short risk was not positive.",
            candle_timestamp=latest_timestamp,
            price=latest_close,
            raw_payload=raw_payload,
        )

    take_profit, next_level, r_target_price = _resolve_pivot_take_profit(
        pivot_levels,
        action="SELL",
        entry_price=latest_close,
        risk=risk,
        reward_multiple=reward_multiple,
    )
    take_profit_source = _describe_take_profit_source(next_level, selected_price=take_profit, r_target_price=r_target_price)
    raw_payload.update(
        {
            "take_profit": take_profit,
            "risk": risk,
            "r_target_price": r_target_price,
            "take_profit_source": take_profit_source,
            "next_target_level": _serialize_pivot_level(next_level) if next_level is not None else None,
        }
    )
    return SignalResult(
        action="SELL",
        reason=(
            f"SELL with Supertrend bearish after rejecting daily {level.name} "
            f"{_format_strategy_price(level.price)}. SL {_format_strategy_price(stop_loss)}, "
            f"TP {_format_strategy_price(take_profit)} ({take_profit_source})."
        ),
        candle_timestamp=latest_timestamp,
        price=latest_close,
        raw_payload=raw_payload,
    )


def _build_classic_pivot_levels(previous_day: ProjectXMarketCandle) -> list[PivotLevel]:
    high = float(previous_day.high_price)
    low = float(previous_day.low_price)
    close = float(previous_day.close_price)
    pivot = (high + low + close) / 3
    range_size = high - low
    return sorted(
        [
            PivotLevel(name="S3", kind="support", price=pivot - 2 * range_size),
            PivotLevel(name="S2", kind="support", price=pivot - range_size),
            PivotLevel(name="S1", kind="support", price=2 * pivot - high),
            PivotLevel(name="P", kind="pivot", price=pivot),
            PivotLevel(name="R1", kind="resistance", price=2 * pivot - low),
            PivotLevel(name="R2", kind="resistance", price=pivot + range_size),
            PivotLevel(name="R3", kind="resistance", price=pivot + 2 * range_size),
        ],
        key=lambda level: level.price,
    )


def _compute_supertrend_states(
    candles: list[ProjectXMarketCandle],
    *,
    period: int,
    multiplier: float,
) -> list[SupertrendState]:
    if len(candles) < period:
        return []

    true_ranges: list[float] = []
    previous_close: float | None = None
    for candle in candles:
        high = float(candle.high_price)
        low = float(candle.low_price)
        close = float(candle.close_price)
        if previous_close is None:
            true_ranges.append(high - low)
        else:
            true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
        previous_close = close

    atr_values: list[float | None] = [None] * len(candles)
    atr = _average(true_ranges[:period])
    atr_values[period - 1] = atr
    for index in range(period, len(candles)):
        atr = ((atr * (period - 1)) + true_ranges[index]) / period
        atr_values[index] = atr

    states: list[SupertrendState] = []
    previous_final_upper: float | None = None
    previous_final_lower: float | None = None
    previous_supertrend: float | None = None
    previous_close = None
    for index, candle in enumerate(candles):
        atr_value = atr_values[index]
        if atr_value is None:
            previous_close = float(candle.close_price)
            continue

        high = float(candle.high_price)
        low = float(candle.low_price)
        close = float(candle.close_price)
        hl2 = (high + low) / 2
        basic_upper = hl2 + multiplier * atr_value
        basic_lower = hl2 - multiplier * atr_value

        if previous_final_upper is None or previous_final_lower is None or previous_supertrend is None or previous_close is None:
            final_upper = basic_upper
            final_lower = basic_lower
            supertrend = final_lower if close >= hl2 else final_upper
        else:
            final_upper = basic_upper if basic_upper < previous_final_upper or previous_close > previous_final_upper else previous_final_upper
            final_lower = basic_lower if basic_lower > previous_final_lower or previous_close < previous_final_lower else previous_final_lower
            if previous_supertrend == previous_final_upper:
                supertrend = final_upper if close <= final_upper else final_lower
            else:
                supertrend = final_lower if close >= final_lower else final_upper

        direction = "bullish" if supertrend == final_lower else "bearish"
        states.append(
            SupertrendState(
                timestamp=_as_utc(candle.candle_timestamp),
                value=supertrend,
                direction=direction,
                upper_band=final_upper,
                lower_band=final_lower,
            )
        )
        previous_final_upper = final_upper
        previous_final_lower = final_lower
        previous_supertrend = supertrend
        previous_close = close

    return states


def _supertrend_chop_metrics(
    states: list[SupertrendState],
    candles: list[ProjectXMarketCandle],
    *,
    lookback_bars: int,
    max_flips: int,
    max_range_percent: float,
) -> dict[str, Any]:
    window_size = min(len(states), max(2, int(lookback_bars)))
    window_states = states[-window_size:]
    window_candles = candles[-window_size:]
    flip_count = sum(1 for index in range(1, len(window_states)) if window_states[index].direction != window_states[index - 1].direction)
    high = max(float(candle.high_price) for candle in window_candles)
    low = min(float(candle.low_price) for candle in window_candles)
    reference = float(window_candles[-1].close_price)
    range_percent = ((high - low) / abs(reference) * 100) if abs(reference) > 1e-9 else 0.0
    return {
        "lookback_bars": window_size,
        "flip_count": flip_count,
        "range_percent": range_percent,
        "is_choppy": flip_count >= max_flips and range_percent <= max_range_percent,
    }


def _find_long_pivot_reclaim(
    levels: list[PivotLevel],
    latest: ProjectXMarketCandle,
    previous: ProjectXMarketCandle | None,
    *,
    tolerance_percent: float,
) -> tuple[PivotLevel, float] | None:
    latest_open = float(latest.open_price)
    latest_low = float(latest.low_price)
    latest_close = float(latest.close_price)
    if latest_close <= latest_open:
        return None

    previous_close = float(previous.close_price) if previous is not None else None
    candidates: list[tuple[PivotLevel, float]] = []
    for level in levels:
        if level.kind not in {"pivot", "support"}:
            continue
        if latest_close <= level.price:
            continue
        if latest_low > level.price * (1 + tolerance_percent / 100):
            continue
        if previous_close is not None and previous_close > level.price and latest_open > level.price:
            continue
        distance_percent = _level_distance_percent(latest_close, level.price)
        candidates.append((level, distance_percent))

    if not candidates:
        return None
    return min(candidates, key=lambda item: (item[1], -item[0].price))


def _find_short_pivot_rejection(
    levels: list[PivotLevel],
    latest: ProjectXMarketCandle,
    *,
    tolerance_percent: float,
) -> tuple[PivotLevel, float] | None:
    latest_open = float(latest.open_price)
    latest_high = float(latest.high_price)
    latest_close = float(latest.close_price)
    if latest_close >= latest_open:
        return None

    candidates: list[tuple[PivotLevel, float]] = []
    for level in levels:
        if level.kind not in {"pivot", "resistance"}:
            continue
        if latest_close >= level.price:
            continue
        if latest_high < level.price * (1 - tolerance_percent / 100):
            continue
        distance_percent = _level_distance_percent(level.price, latest_close)
        candidates.append((level, distance_percent))

    if not candidates:
        return None
    return min(candidates, key=lambda item: (item[1], item[0].price))


def _resolve_pivot_take_profit(
    levels: list[PivotLevel],
    *,
    action: str,
    entry_price: float,
    risk: float,
    reward_multiple: float,
) -> tuple[float, PivotLevel | None, float]:
    r_target_price = entry_price + risk * reward_multiple if action == "BUY" else entry_price - risk * reward_multiple
    if action == "BUY":
        candidates = [level for level in levels if level.price > entry_price]
        next_level = min(candidates, key=lambda level: level.price) if candidates else None
        take_profit = min(next_level.price, r_target_price) if next_level is not None else r_target_price
        return take_profit, next_level, r_target_price

    candidates = [level for level in levels if level.price < entry_price]
    next_level = max(candidates, key=lambda level: level.price) if candidates else None
    take_profit = max(next_level.price, r_target_price) if next_level is not None else r_target_price
    return take_profit, next_level, r_target_price


def _describe_take_profit_source(
    next_level: PivotLevel | None,
    *,
    selected_price: float,
    r_target_price: float,
) -> str:
    if next_level is not None and abs(selected_price - next_level.price) <= 1e-9:
        return f"next daily {next_level.name}"
    if abs(selected_price - r_target_price) <= 1e-9:
        return "2R"
    return "next pivot / 2R"


def _serialize_pivot_level(level: PivotLevel) -> dict[str, Any]:
    return {
        "name": level.name,
        "kind": level.kind,
        "price": level.price,
    }


def _closed_candles(candles: list[ProjectXMarketCandle]) -> list[ProjectXMarketCandle]:
    if getattr(candles, "_topsignal_sorted_closed", False):
        return candles
    observed_at = datetime.now(timezone.utc)
    inferred_interval = _inferred_candle_interval(candles)
    closed: list[ProjectXMarketCandle] = []
    for candle in candles:
        nominal_close = _validate_market_candle_for_strategy(
            candle,
            fallback_interval=inferred_interval,
        )
        fetched_at = getattr(candle, "fetched_at", None)
        fetched_before_close = (
            fetched_at is not None and _as_utc(fetched_at) < nominal_close
        )
        if (
            not bool(candle.is_partial)
            and not fetched_before_close
            and nominal_close <= observed_at
        ):
            closed.append(candle)
    closed.sort(key=lambda candle: _as_utc(candle.candle_timestamp))
    # A provider contract roll must not stitch prices from separate deliveries
    # into a strategy warmup. Match the descriptive analysis' latest identified
    # stream. Engine-owned, verified replay sequences keep the fast path above.
    identified = [row for row in closed if getattr(row, "contract_id", None)]
    if identified:
        contract_id = str(identified[-1].contract_id)
        closed = [row for row in closed if str(getattr(row, "contract_id", "")) == contract_id]
    if closed:
        unit, number = getattr(closed[-1], "unit", None), getattr(closed[-1], "unit_number", None)
        if unit is not None and number is not None:
            closed = [row for row in closed if getattr(row, "unit", unit) == unit and getattr(row, "unit_number", number) == number]
    return closed


def _validate_market_candle_for_strategy(
    candle: ProjectXMarketCandle,
    *,
    fallback_interval: timedelta | None = None,
) -> datetime:
    timestamp_value = getattr(candle, "candle_timestamp", None)
    if timestamp_value is None or not callable(
        getattr(timestamp_value, "astimezone", None)
    ):
        raise ValueError("invalid_market_candle: candle timestamp is missing or invalid")
    timestamp = _as_utc(timestamp_value)
    values: dict[str, float] = {}
    for name, attribute in (
        ("open", "open_price"),
        ("high", "high_price"),
        ("low", "low_price"),
        ("close", "close_price"),
        ("volume", "volume"),
    ):
        raw_value = getattr(candle, attribute, None)
        if raw_value is None or isinstance(raw_value, bool):
            raise ValueError(
                f"invalid_market_candle: {name} is missing or non-numeric at {timestamp.isoformat()}"
            )
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"invalid_market_candle: {name} is non-numeric at {timestamp.isoformat()}"
            ) from exc
        if not math.isfinite(value):
            raise ValueError(
                f"invalid_market_candle: {name} is non-finite at {timestamp.isoformat()}"
            )
        values[name] = value
    if min(values[name] for name in ("open", "high", "low", "close")) <= 0:
        raise ValueError(
            f"invalid_market_candle: prices must be positive at {timestamp.isoformat()}"
        )
    if values["high"] < max(values["open"], values["low"], values["close"]):
        raise ValueError(f"invalid_market_candle: invalid high at {timestamp.isoformat()}")
    if values["low"] > min(values["open"], values["high"], values["close"]):
        raise ValueError(f"invalid_market_candle: invalid low at {timestamp.isoformat()}")
    if values["volume"] < 0:
        raise ValueError(f"invalid_market_candle: negative volume at {timestamp.isoformat()}")
    unit = getattr(candle, "unit", None)
    unit_number = getattr(candle, "unit_number", None)
    if unit is not None and unit_number is not None:
        return _market_candle_nominal_close(
            timestamp,
            unit=str(unit),
            unit_number=int(unit_number),
        )
    if fallback_interval is not None and fallback_interval > timedelta(0):
        return timestamp + fallback_interval
    raise ValueError("invalid_market_candle: candle timeframe is missing or invalid")


def _inferred_candle_interval(
    candles: Iterable[ProjectXMarketCandle],
) -> timedelta | None:
    timestamps = sorted(
        {
            _as_utc(value)
            for candle in candles
            if (value := getattr(candle, "candle_timestamp", None)) is not None
            and callable(getattr(value, "astimezone", None))
        }
    )
    intervals = [
        current - previous
        for previous, current in zip(timestamps, timestamps[1:])
        if current > previous
    ]
    return min(intervals) if intervals else None


def _sequence_indicator_cache(sequence: Any) -> dict[tuple[Any, ...], Any] | None:
    """Return a cache only for immutable, engine-owned replay sequences."""

    cache = getattr(sequence, "_topsignal_indicator_cache", None)
    if isinstance(cache, dict):
        return cache
    if not (
        getattr(sequence, "_topsignal_sorted_closed", False)
        or isinstance(sequence, _IndicatorValues)
    ):
        return None
    cache = {}
    try:
        setattr(sequence, "_topsignal_indicator_cache", cache)
    except (AttributeError, TypeError):
        return None
    return cache


def _candle_close_values(candles: list[ProjectXMarketCandle]) -> list[float]:
    cache = _sequence_indicator_cache(candles)
    cache_key = ("close_values",)
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached
    prices = _mmap_price_values(candles, "close_nano_values")
    values = _IndicatorValues(
        prices.tolist() if prices is not None else (float(candle.close_price) for candle in candles)
    )
    if cache is not None:
        cache[cache_key] = values
    return values


def _aligned_candle_pairs_by_timestamp(
    left: list[ProjectXMarketCandle],
    right: list[ProjectXMarketCandle],
) -> list[tuple[ProjectXMarketCandle, ProjectXMarketCandle]]:
    right_by_timestamp = {_as_utc(candle.candle_timestamp): candle for candle in right}
    pairs: list[tuple[ProjectXMarketCandle, ProjectXMarketCandle]] = []
    for candle in left:
        paired = right_by_timestamp.get(_as_utc(candle.candle_timestamp))
        if paired is not None:
            pairs.append((candle, paired))
    return pairs


def _ema_series(values: list[float], *, period: int) -> list[float | None]:
    normalized_period = max(1, int(period))
    output: list[float | None] = [None] * len(values)
    if len(values) < normalized_period:
        return output

    multiplier = 2.0 / (normalized_period + 1)
    ema = _average(values[:normalized_period])
    output[normalized_period - 1] = ema
    for index in range(normalized_period, len(values)):
        ema = (values[index] - ema) * multiplier + ema
        output[index] = ema
    return output


def _macd_state(
    closes: list[float],
    *,
    fast_period: int,
    slow_period: int,
    signal_period: int,
) -> dict[str, Any] | None:
    fast_ema = _ema_series(closes, period=fast_period)
    slow_ema = _ema_series(closes, period=slow_period)
    macd_line: list[float | None] = []
    for fast_value, slow_value in zip(fast_ema, slow_ema):
        if fast_value is None or slow_value is None:
            macd_line.append(None)
        else:
            macd_line.append(fast_value - slow_value)

    compact_macd = [value for value in macd_line if value is not None]
    aligned_signal: list[float | None] = [None] * len(macd_line)
    if compact_macd:
        compact_signal = _ema_series(compact_macd, period=signal_period)
        compact_index = 0
        for index, value in enumerate(macd_line):
            if value is None:
                continue
            aligned_signal[index] = compact_signal[compact_index]
            compact_index += 1

    aligned_pairs = [
        (macd_value, signal_value)
        for macd_value, signal_value in zip(macd_line, aligned_signal)
        if macd_value is not None and signal_value is not None
    ]
    if len(aligned_pairs) < 2:
        return None

    previous_macd, previous_signal = aligned_pairs[-2]
    current_macd, current_signal = aligned_pairs[-1]
    bullish_signal_cross = previous_macd <= previous_signal and current_macd > current_signal
    bearish_signal_cross = previous_macd >= previous_signal and current_macd < current_signal
    bullish_zero_cross = previous_macd <= 0 < current_macd
    bearish_zero_cross = previous_macd >= 0 > current_macd
    return {
        "previous_macd": previous_macd,
        "previous_signal": previous_signal,
        "current_macd": current_macd,
        "current_signal": current_signal,
        "bullish_signal_cross": bullish_signal_cross,
        "bearish_signal_cross": bearish_signal_cross,
        "bullish_zero_cross": bullish_zero_cross,
        "bearish_zero_cross": bearish_zero_cross,
    }


def _atr_series(candles: list[ProjectXMarketCandle], *, period: int) -> list[float | None]:
    normalized_period = max(1, int(period))
    cache = _sequence_indicator_cache(candles)
    cache_key = ("atr", normalized_period)
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached
    output: list[float | None] = [None] * len(candles)
    if len(candles) < normalized_period:
        if cache is not None:
            cache[cache_key] = output
        return output

    highs = _mmap_price_values(candles, "high_nano_values")
    lows = _mmap_price_values(candles, "low_nano_values")
    closes = _mmap_price_values(candles, "close_nano_values")
    if highs is not None and lows is not None and closes is not None:
        ranges = highs - lows
        ranges[1:] = np.maximum(
            ranges[1:], np.maximum(np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1]))
        )
        true_ranges = ranges.tolist()
    else:
        true_ranges = []
        previous_close: float | None = None
        for candle in candles:
            high = float(candle.high_price)
            low = float(candle.low_price)
            if previous_close is None:
                true_range = high - low
            else:
                true_range = max(high - low, abs(high - previous_close), abs(low - previous_close))
            true_ranges.append(true_range)
            previous_close = float(candle.close_price)

    atr = _average(true_ranges[:normalized_period])
    output[normalized_period - 1] = atr
    for index in range(normalized_period, len(candles)):
        atr = ((atr * (normalized_period - 1)) + true_ranges[index]) / normalized_period
        output[index] = atr
    if cache is not None:
        cache[cache_key] = output
    return output


def _relative_volume_ratio(
    candles: list[ProjectXMarketCandle],
    *,
    period: int | None = None,
    lookback_bars: int | None = None,
) -> float | None:
    fallback_zero = lookback_bars is not None and period is None
    normalized_period = max(1, int(period if period is not None else lookback_bars if lookback_bars is not None else 1))
    if len(candles) < normalized_period + 1:
        return 0.0 if fallback_zero else None

    latest_volume = float(candles[-1].volume or 0)
    baseline_volumes = [float(candle.volume or 0) for candle in candles[-(normalized_period + 1) : -1]]
    average_baseline_volume = _average(baseline_volumes)
    if average_baseline_volume <= 0:
        return 0.0 if fallback_zero else None
    return latest_volume / average_baseline_volume


def _rsi_series(closes: list[float], *, period: int) -> list[float | None]:
    normalized_period = max(1, int(period))
    cache = _sequence_indicator_cache(closes)
    cache_key = ("rsi", normalized_period)
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached
    output: list[float | None] = [None] * len(closes)
    if len(closes) < normalized_period + 1:
        if cache is not None:
            cache[cache_key] = output
        return output

    gains: list[float] = []
    losses: list[float] = []
    for index in range(1, len(closes)):
        change = closes[index] - closes[index - 1]
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))

    average_gain = _average(gains[:normalized_period])
    average_loss = _average(losses[:normalized_period])
    output[normalized_period] = _wilder_rsi(average_gain, average_loss)
    for index in range(normalized_period, len(gains)):
        average_gain = ((average_gain * (normalized_period - 1)) + gains[index]) / normalized_period
        average_loss = ((average_loss * (normalized_period - 1)) + losses[index]) / normalized_period
        output[index + 1] = _wilder_rsi(average_gain, average_loss)

    if cache is not None:
        cache[cache_key] = output
    return output


def _adx_series(candles: list[ProjectXMarketCandle], *, period: int) -> list[float | None]:
    normalized_period = max(1, int(period))
    cache = _sequence_indicator_cache(candles)
    cache_key = ("adx", normalized_period)
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached
    output: list[float | None] = [None] * len(candles)
    if len(candles) < normalized_period * 2:
        if cache is not None:
            cache[cache_key] = output
        return output

    true_ranges = [0.0] * len(candles)
    plus_dm = [0.0] * len(candles)
    minus_dm = [0.0] * len(candles)
    highs = _mmap_price_values(candles, "high_nano_values")
    lows = _mmap_price_values(candles, "low_nano_values")
    closes = _mmap_price_values(candles, "close_nano_values")
    if highs is not None and lows is not None and closes is not None:
        up = highs[1:] - highs[:-1]
        down = lows[:-1] - lows[1:]
        plus_dm[1:] = np.where((up > down) & (up > 0), up, 0.0).tolist()
        minus_dm[1:] = np.where((down > up) & (down > 0), down, 0.0).tolist()
        true_ranges[1:] = np.maximum(
            highs[1:] - lows[1:],
            np.maximum(np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])),
        ).tolist()
    else:
        for index in range(1, len(candles)):
            current_high = float(candles[index].high_price)
            current_low = float(candles[index].low_price)
            previous_high = float(candles[index - 1].high_price)
            previous_low = float(candles[index - 1].low_price)
            previous_close = float(candles[index - 1].close_price)

            up_move = current_high - previous_high
            down_move = previous_low - current_low
            plus_dm[index] = up_move if up_move > down_move and up_move > 0 else 0.0
            minus_dm[index] = down_move if down_move > up_move and down_move > 0 else 0.0
            true_ranges[index] = max(
                current_high - current_low,
                abs(current_high - previous_close),
                abs(current_low - previous_close),
            )

    smoothed_tr = sum(true_ranges[1 : normalized_period + 1])
    smoothed_plus_dm = sum(plus_dm[1 : normalized_period + 1])
    smoothed_minus_dm = sum(minus_dm[1 : normalized_period + 1])
    dx_values: list[float | None] = [None] * len(candles)
    dx_values[normalized_period] = _directional_movement_dx(
        smoothed_tr,
        smoothed_plus_dm,
        smoothed_minus_dm,
    )

    for index in range(normalized_period + 1, len(candles)):
        smoothed_tr = smoothed_tr - (smoothed_tr / normalized_period) + true_ranges[index]
        smoothed_plus_dm = smoothed_plus_dm - (smoothed_plus_dm / normalized_period) + plus_dm[index]
        smoothed_minus_dm = smoothed_minus_dm - (smoothed_minus_dm / normalized_period) + minus_dm[index]
        dx_values[index] = _directional_movement_dx(
            smoothed_tr,
            smoothed_plus_dm,
            smoothed_minus_dm,
        )

    first_adx_index = normalized_period * 2 - 1
    first_window = [value for value in dx_values[normalized_period : first_adx_index + 1] if value is not None]
    if len(first_window) < normalized_period:
        if cache is not None:
            cache[cache_key] = output
        return output

    adx = _average(first_window)
    output[first_adx_index] = adx
    for index in range(first_adx_index + 1, len(candles)):
        dx = dx_values[index]
        if dx is None:
            continue
        adx = ((adx * (normalized_period - 1)) + dx) / normalized_period
        output[index] = adx

    if cache is not None:
        cache[cache_key] = output
    return output


def _wilder_rsi(average_gain: float, average_loss: float) -> float:
    if average_loss <= 0:
        return 100.0 if average_gain > 0 else 50.0
    relative_strength = average_gain / average_loss
    return 100 - (100 / (1 + relative_strength))


def _directional_movement_dx(smoothed_tr: float, smoothed_plus_dm: float, smoothed_minus_dm: float) -> float:
    if smoothed_tr <= 0:
        return 0.0
    plus_di = 100 * smoothed_plus_dm / smoothed_tr
    minus_di = 100 * smoothed_minus_dm / smoothed_tr
    denominator = plus_di + minus_di
    if denominator <= 0:
        return 0.0
    return abs(plus_di - minus_di) / denominator * 100


def _detect_support_resistance_levels(
    candles: Sequence[ProjectXMarketCandle],
    *,
    timeframe: str,
    window_size: int,
) -> list[SupportResistanceLevel]:
    span = max(3, int(window_size))
    if span % 2 == 0:
        span += 1
    radius = span // 2
    if len(candles) < span:
        return []

    levels: list[SupportResistanceLevel] = []
    timeframe_weight = 2.0 if timeframe == "4H" else 1.0
    last_index = len(candles) - 1
    high_nano = _mmap_replay_array(candles, "high_nano_values")
    low_nano = _mmap_replay_array(candles, "low_nano_values")
    start_ns = _mmap_replay_array(candles, "start_ns")
    if high_nano is not None and low_nano is not None and start_ns is not None:
        high_windows = np.lib.stride_tricks.sliding_window_view(high_nano, span)
        low_windows = np.lib.stride_tricks.sliding_window_view(low_nano, span)
        center_highs = high_nano[radius : len(candles) - radius]
        center_lows = low_nano[radius : len(candles) - radius]
        resistance = (center_highs == np.max(high_windows, axis=1)) & (
            np.count_nonzero(high_windows == center_highs[:, None], axis=1) == 1
        )
        support = (center_lows == np.min(low_windows, axis=1)) & (
            np.count_nonzero(low_windows == center_lows[:, None], axis=1) == 1
        )
        for relative_index in np.flatnonzero(resistance | support):
            offset = int(relative_index)
            index = radius + offset
            recency_score = index / last_index if last_index > 0 else 0
            score = timeframe_weight + recency_score
            timestamp = _datetime_from_epoch_ns(int(start_ns[index]))
            if bool(resistance[offset]):
                levels.append(
                    SupportResistanceLevel(
                        side="resistance",
                        price=int(high_nano[index]) / _NANO_PRICE_SCALE,
                        timestamp=timestamp,
                        timeframe=timeframe,
                        source_index=index,
                        score=score,
                    )
                )
            if bool(support[offset]):
                levels.append(
                    SupportResistanceLevel(
                        side="support",
                        price=int(low_nano[index]) / _NANO_PRICE_SCALE,
                        timestamp=timestamp,
                        timeframe=timeframe,
                        source_index=index,
                        score=score,
                    )
                )
        return levels

    for index in range(radius, len(candles) - radius):
        center = candles[index]
        window = candles[index - radius : index + radius + 1]
        highs = [float(candle.high_price) for candle in window]
        lows = [float(candle.low_price) for candle in window]
        center_high = float(center.high_price)
        center_low = float(center.low_price)
        recency_score = index / last_index if last_index > 0 else 0
        score = timeframe_weight + recency_score
        timestamp = _as_utc(center.candle_timestamp)

        if center_high == max(highs) and highs.count(center_high) == 1:
            levels.append(
                SupportResistanceLevel(
                    side="resistance",
                    price=center_high,
                    timestamp=timestamp,
                    timeframe=timeframe,
                    source_index=index,
                    score=score,
                )
            )
        if center_low == min(lows) and lows.count(center_low) == 1:
            levels.append(
                SupportResistanceLevel(
                    side="support",
                    price=center_low,
                    timestamp=timestamp,
                    timeframe=timeframe,
                    source_index=index,
                    score=score,
                )
            )

    return levels


def _filter_clustered_levels(
    levels: list[SupportResistanceLevel],
    *,
    tolerance_percent: float,
) -> list[SupportResistanceLevel]:
    kept: list[SupportResistanceLevel] = []
    for level in sorted(levels, key=lambda item: (-item.score, -item.timestamp.timestamp())):
        if any(_level_distance_percent(level.price, existing.price) <= tolerance_percent for existing in kept):
            continue
        kept.append(level)
    return sorted(kept, key=lambda item: item.price)


def _nearest_level_touch(
    *,
    levels: list[SupportResistanceLevel],
    price: float,
    side: str,
    tolerance_percent: float,
) -> tuple[SupportResistanceLevel, float] | None:
    touches: list[tuple[SupportResistanceLevel, float]] = []
    for level in levels:
        if side == "support" and price < level.price:
            continue
        if side == "resistance" and price > level.price:
            continue
        distance_percent = _level_distance_percent(price, level.price)
        if distance_percent <= tolerance_percent:
            touches.append((level, distance_percent))
    if not touches:
        return None
    return min(touches, key=lambda item: (item[1], -item[0].score))


def _choose_nearest_touch(
    support_touch: tuple[SupportResistanceLevel, float] | None,
    resistance_touch: tuple[SupportResistanceLevel, float] | None,
) -> tuple[SupportResistanceLevel, float] | None:
    if support_touch is None:
        return resistance_touch
    if resistance_touch is None:
        return support_touch
    return min([support_touch, resistance_touch], key=lambda item: (item[1], -item[0].score))


def _level_distance_percent(left: float, right: float) -> float:
    denominator = (abs(left) + abs(right)) / 2
    if denominator <= 0:
        return 0.0 if left == right else float("inf")
    return abs(left - right) / denominator * 100


def _serialize_support_resistance_level(level: SupportResistanceLevel) -> dict[str, Any]:
    return {
        "side": level.side,
        "price": level.price,
        "timestamp": level.timestamp.isoformat(),
        "timeframe": level.timeframe,
        "source_index": level.source_index,
        "score": level.score,
    }


def _format_strategy_price(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _format_percent(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _candles_timeframe_label(candles: list[ProjectXMarketCandle]) -> str | None:
    if not candles:
        return None
    first = candles[0]
    return _format_timeframe_label(str(first.unit), int(first.unit_number))


def _format_timeframe_label(unit: str, unit_number: int) -> str:
    normalized_unit = str(unit).strip().lower()
    normalized_unit_number = max(1, int(unit_number))
    unit_suffix = {
        "second": "s",
        "minute": "m",
        "hour": "H",
        "day": "D",
        "week": "W",
        "month": "M",
    }
    suffix = unit_suffix.get(normalized_unit, normalized_unit[:1].upper())
    return f"{normalized_unit_number}{suffix}"


def _derive_lower_timeframe(*, base_unit: str, base_unit_number: int) -> tuple[str, int]:
    normalized_unit = str(base_unit).strip().lower()
    normalized_unit_number = max(1, int(base_unit_number))
    total_seconds = _UNIT_SECONDS_BY_NAME[normalized_unit] * normalized_unit_number
    for divisor in (4, 3, 5, 2):
        if total_seconds % divisor != 0:
            continue
        candidate_seconds = total_seconds // divisor
        candidate = _timeframe_from_seconds(
            candidate_seconds,
            allow_seconds=normalized_unit == "second",
        )
        if candidate is not None:
            return candidate
    return normalized_unit, normalized_unit_number


def _timeframe_from_seconds(seconds: int, *, allow_seconds: bool) -> tuple[str, int] | None:
    normalized_seconds = max(1, int(seconds))
    for unit in ("month", "week", "day", "hour", "minute"):
        unit_seconds = _UNIT_SECONDS_BY_NAME[unit]
        if normalized_seconds % unit_seconds == 0:
            return unit, normalized_seconds // unit_seconds
    if allow_seconds:
        return "second", normalized_seconds
    return None


def _ema_series(values: list[float], period: int) -> list[float | None]:
    normalized_period = max(1, int(period))
    cache = _sequence_indicator_cache(values)
    cache_key = ("ema", normalized_period)
    if cache is not None:
        cached = cache.get(cache_key, _INDICATOR_CACHE_MISS)
        if cached is not _INDICATOR_CACHE_MISS:
            return cached
    if len(values) < normalized_period:
        output: list[float | None] = [None] * len(values)
        if cache is not None:
            cache[cache_key] = output
        return output

    seed = _average(values[:normalized_period])
    multiplier = 2 / (normalized_period + 1)
    output: list[float | None] = [None] * (normalized_period - 1)
    output.append(seed)
    current = seed
    for value in values[normalized_period:]:
        current = ((value - current) * multiplier) + current
        output.append(current)
    if cache is not None:
        cache[cache_key] = output
    return output


def _absolute_percent_delta(left: float, right: float, *, reference: float) -> float:
    denominator = abs(reference)
    if denominator <= 1e-9:
        return 0.0
    return abs(left - right) / denominator * 100


def _classify_ema_signal_candle(candle: ProjectXMarketCandle) -> tuple[str, str, str] | None:
    open_price = float(candle.open_price)
    high_price = float(candle.high_price)
    low_price = float(candle.low_price)
    close_price = float(candle.close_price)
    candle_range = high_price - low_price
    if candle_range <= 0:
        return None

    body = abs(close_price - open_price)
    upper_wick = high_price - max(open_price, close_price)
    lower_wick = min(open_price, close_price) - low_price
    body_percent = body / candle_range
    upper_wick_percent = upper_wick / candle_range
    lower_wick_percent = lower_wick / candle_range
    close_position = (close_price - low_price) / candle_range
    is_bullish = close_price > open_price
    is_bearish = close_price < open_price

    if is_bullish and body_percent >= 0.8 and upper_wick_percent <= 0.1 and lower_wick_percent <= 0.1:
        return ("bullish_marubozu", "bullish marubozu", "bullish")
    if is_bearish and body_percent >= 0.8 and upper_wick_percent <= 0.1 and lower_wick_percent <= 0.1:
        return ("bearish_marubozu", "bearish marubozu", "bearish")
    if (
        is_bullish
        and body_percent <= 0.4
        and lower_wick_percent >= 0.4
        and lower_wick >= body * 1.5
        and upper_wick <= max(body, candle_range * 0.1)
        and close_position >= 0.65
    ):
        return ("bullish_pin_bar", "bullish pin bar", "bullish")
    if (
        is_bearish
        and body_percent <= 0.4
        and upper_wick_percent >= 0.4
        and upper_wick >= body * 1.5
        and lower_wick <= max(body, candle_range * 0.1)
        and close_position <= 0.35
    ):
        return ("bearish_pin_bar", "bearish pin bar", "bearish")
    if is_bullish and body_percent >= 0.6:
        return ("strong_bullish_candle", "strong bullish candle", "bullish")
    if is_bearish and body_percent >= 0.6:
        return ("strong_bearish_candle", "strong bearish candle", "bearish")
    return None


def _determine_pullback_trap_trend_direction(
    *,
    fast_ema: list[float | None],
    slow_ema: list[float | None],
    closes: list[float],
    confirmation_bars: int,
) -> str:
    span = max(2, int(confirmation_bars))
    if len(closes) < span or len(fast_ema) < span or len(slow_ema) < span:
        return "none"

    recent_fast = fast_ema[-span:]
    recent_slow = slow_ema[-span:]
    if any(value is None for value in [*recent_fast, *recent_slow]):
        return "none"

    recent_fast_values = [float(value) for value in recent_fast if value is not None]
    recent_slow_values = [float(value) for value in recent_slow if value is not None]
    latest_close = closes[-1]

    is_uptrend = (
        all(fast > slow for fast, slow in zip(recent_fast_values, recent_slow_values))
        and _series_is_strictly_rising(recent_fast_values)
        and _series_is_strictly_rising(recent_slow_values)
        and latest_close >= recent_slow_values[-1]
    )
    is_downtrend = (
        all(fast < slow for fast, slow in zip(recent_fast_values, recent_slow_values))
        and _series_is_strictly_falling(recent_fast_values)
        and _series_is_strictly_falling(recent_slow_values)
        and latest_close <= recent_slow_values[-1]
    )
    if is_uptrend and not is_downtrend:
        return "uptrend"
    if is_downtrend and not is_uptrend:
        return "downtrend"
    return "none"


def _series_is_strictly_rising(values: list[float]) -> bool:
    return len(values) >= 2 and all(current > previous for previous, current in zip(values, values[1:]))


def _series_is_strictly_falling(values: list[float]) -> bool:
    return len(values) >= 2 and all(current < previous for previous, current in zip(values, values[1:]))


def _requires_live_execution_preflight(
    *,
    config: BotConfig,
    account: Account,
    dry_run: bool,
    confirm_live_order_routing: bool,
) -> bool:
    return (
        not dry_run
        and str(config.execution_mode) == "live"
        and confirm_live_order_routing
        and not running_under_tests()
        and live_execution_environment_enabled()
        and bool(config.enabled)
        and not _looks_like_live_funded_account(account)
    )


def evaluate_risk_gates(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    account: Account,
    latest_candle: ProjectXMarketCandle | None,
    contract_id: str,
    symbol: str | None,
    action: str,
    requested_order_size: float | None = None,
    current_position_qty: float = 0.0,
    target_position_qty: float | None = None,
    dry_run: bool,
    confirm_live_order_routing: bool,
    client: ProjectXClient | None = None,
    ignore_order_attempt_id: int | None = None,
    order_attempt: BotOrderAttempt | None = None,
    decision: BotDecision | None = None,
    instrument_spec: InstrumentSpec | None = None,
    perform_live_preflight: bool = True,
    reconcile_live_submissions: bool = True,
    observe_daily_guard: bool = True,
    dispatch: _DispatchAuthority | None = None,
    now: datetime | None = None,
) -> list[RiskBlock]:
    # Explicit clocks remain deterministic for replay/tests. Live DOM must read
    # its clock with the book, after the database/provider checks below.
    depth_check_clock = _as_utc(now) if now is not None else None
    now = _as_utc(now or datetime.now(timezone.utc))
    order_size = float(requested_order_size if requested_order_size is not None else config.order_size)
    signed_change = order_size if action == "BUY" else -order_size
    resulting_position_qty = (
        float(target_position_qty)
        if target_position_qty is not None
        else float(current_position_qty) + signed_change
    )
    daily_pnl = _todays_account_net_pnl(db, user_id=user_id, account_id=int(config.account_id))
    trades_today = _todays_account_entry_trade_count(
        db,
        user_id=user_id,
        account_id=int(config.account_id),
    )
    account_state = str(account.account_state)
    account_can_trade = account.can_trade
    account_automation_eligible: bool | None = None
    require_account_classification = False
    account_unrealized_pnl = 0.0
    unrealized_pnl_complete = True
    account_gross_position_qty = abs(resulting_position_qty)
    position_reducing = _is_strict_position_reduction(
        current_position_qty=float(current_position_qty),
        resulting_position_qty=resulting_position_qty,
    )
    additional_blocks: list[RiskBlock] = []
    from .topbot_strategy import selected as dom_selected
    dom_strategy = str(config.strategy_type) == "topbot_adaptive" and dom_selected(config.strategy_params)
    if not dry_run:
        shared_account_block = _shared_broker_account_block(
            db, user_id=user_id, account_id=int(config.account_id)
        )
        if shared_account_block is not None:
            additional_blocks.append(shared_account_block)
    if not dry_run and target_position_qty != 0:
        from .topbot_time_exit import pending_exits
        pending = pending_exits(db).filter(BotOrderAttempt.account_id == int(config.account_id))
        if ignore_order_attempt_id is not None:
            pending = pending.filter(BotOrderAttempt.id != ignore_order_attempt_id)
        if pending.first() is not None:
            additional_blocks.append(RiskBlock(
                code="mathematical_exit_pending",
                message="The previous experimental Practice entry must be verified flat before another entry.",
                severity="critical",
            ))
    from .topbot_mathematical import selected as mathematical_selected
    if not position_reducing and mathematical_selected(config.strategy_params):
        from .topbot_session import entry_boundary_reason
        boundary = entry_boundary_reason(now, decision_at=_market_candle_close_timestamp(latest_candle) if latest_candle is not None else now, symbol=symbol or "MNQ")
        if boundary:
            additional_blocks.append(RiskBlock(code=boundary, message=boundary.replace("_", " ")))
        if latest_candle is None or not 0 <= (now-_market_candle_close_timestamp(latest_candle)).total_seconds() <= min(120, int(config.max_data_staleness_seconds)):
            additional_blocks.append(RiskBlock(code='stale_market_data', message='Mathematical entries require a decision close within 120 seconds.'))
    cooldown_block = _cooldown_block(db, user_id=user_id, config=config, now=now, ignore_order_attempt_id=ignore_order_attempt_id)

    live_preflight_required = _requires_live_execution_preflight(
        config=config,
        account=account,
        dry_run=dry_run,
        confirm_live_order_routing=confirm_live_order_routing,
    )
    preflight: LiveExecutionPreflight | None = None
    if live_preflight_required and perform_live_preflight:
        preflight_error: Exception | None = None
        if client is None:
            preflight_error = ProjectXClientError(
                "Authoritative provider risk data is unavailable for live routing."
            )
        else:
            try:
                # A delivery can change between the worker's periodic checks.
                # Never retarget an already-qualified signal to another book.
                if dom_strategy and not position_reducing and config.strategy_params.get("auto_roll_mnq") is True:
                    from .topbot_rollover import active_delivery
                    if active_delivery(client) != contract_id:
                        raise ProjectXClientError("ProjectX did not confirm this entry's active MNQ delivery.")
                preflight = _fetch_live_execution_preflight(
                    client,
                    account_id=int(config.account_id),
                    contract_id=contract_id,
                    symbol=symbol,
                    mark_price=(
                        float(latest_candle.close_price)
                        if latest_candle is not None
                        else None
                    ),
                    point_value=(
                        instrument_spec.point_value
                        if instrument_spec is not None
                        else None
                    ),
                    cached_account_automation_eligible=(
                        _fresh_cached_account_automation_eligibility(account)
                    ),
                )
            except Exception as exc:
                preflight_error = exc

        if preflight_error is not None:
            additional_blocks.append(
                RiskBlock(
                    code="live_preflight_unavailable",
                    message=(
                        "Authoritative provider position, tradability, and daily P&L checks failed: "
                        f"{sanitize_error(preflight_error, max_length=240)}"
                    ),
                    severity="critical",
                )
            )
        if preflight is not None:
            from .topbot_mathematical import selected
            if (str(config.strategy_type) == "topbot_adaptive" and selected(config.strategy_params)
                    and abs(preflight.current_position_qty) > 1e-9):
                additional_blocks.append(RiskBlock(
                    code="mathematical_entry_requires_flat",
                    message="Experimental Practice entries require a flat contract; existing positions are not adopted.",
                    severity="critical",
                ))
            account_state = preflight.account_state
            account_can_trade = preflight.account_can_trade
            account_automation_eligible = preflight.account_automation_eligible
            require_account_classification = True
            account_unrealized_pnl = preflight.account_unrealized_pnl
            unrealized_pnl_complete = preflight.unrealized_pnl_complete
            adjustment_block: RiskBlock | None = None
            # A position can open after the worker's account poll. Entry targets
            # are sized from flat and must never be applied to that exposure.
            waiting_for_flat = dom_strategy and target_position_qty != 0 and preflight.account_has_open_position
            flat_block = RiskBlock(
                code="dom_entry_requires_flat",
                message="TopBot is waiting for the account to be flat before entering.",
            ) if waiting_for_flat else None
            if target_position_qty is not None:
                adjustment_block = _apply_authoritative_target_to_order_attempt(
                    order_attempt,
                    decision=decision,
                    signal_action=action,
                    target_position_qty=float(target_position_qty),
                    provider_position_qty=preflight.current_position_qty,
                    flat_block=flat_block,
                )
                if adjustment_block is not None:
                    additional_blocks.append(adjustment_block)
                    signed_change = 0.0
                else:
                    adjusted_size = (
                        order_attempt.size
                        if order_attempt is not None
                        else decision.quantity if decision is not None else None
                    )
                    if adjusted_size is None:
                        additional_blocks.append(
                            RiskBlock(
                                code="authoritative_target_audit_unavailable",
                                message="The authoritative target size could not be attached to the order audit.",
                                severity="critical",
                            )
                        )
                        signed_change = 0.0
                        adjustment_block = additional_blocks[-1]
                    else:
                        order_size = float(adjusted_size)
                        signed_change = order_size if action == "BUY" else -order_size
            elif flat_block is not None:
                additional_blocks.append(flat_block)
                signed_change = 0.0
            # Non-target-aware signals remain deltas. Target-aware signals are
            # rewritten above from the authoritative provider position.
            resulting_position_qty = preflight.current_position_qty + signed_change
            daily_pnl = preflight.daily_pnl
            trades_today = preflight.entry_trades_today
            position_reducing = _is_strict_position_reduction(
                current_position_qty=preflight.current_position_qty,
                resulting_position_qty=resulting_position_qty,
            )
            positive_working = sum(
                max(0.0, size) for size in preflight.working_order_signed_sizes
            )
            negative_working = sum(
                min(0.0, size) for size in preflight.working_order_signed_sizes
            )
            proposed_contract_worst_case_gross = max(
                abs(resulting_position_qty),
                abs(resulting_position_qty + positive_working),
                abs(resulting_position_qty + negative_working),
            )
            account_gross_position_qty = (
                preflight.account_gross_position_qty
                - preflight.current_contract_worst_case_gross_qty
                + proposed_contract_worst_case_gross
            )
            if (
                preflight.latest_account_loss_at is not None
                and int(config.cooldown_seconds) > 0
                and preflight.latest_account_loss_at
                >= datetime.now(timezone.utc) - timedelta(seconds=int(config.cooldown_seconds))
            ):
                cooldown_block = RiskBlock(
                    code="cooldown_after_loss",
                    message="Cooldown is active after an authoritative provider-reported account loss.",
                )
            if position_reducing:
                _mark_order_attempt_reduce_only(order_attempt, decision=decision)
            if preflight.prior_delivery_contract_ids and not position_reducing and not waiting_for_flat:
                prior_deliveries = ", ".join(preflight.prior_delivery_contract_ids)
                additional_blocks.append(
                    RiskBlock(
                        code="prior_delivery_exposure",
                        message=(
                            "A prior delivery of this futures root still has an open position or working "
                            f"order ({prior_deliveries}); new-entry routing is blocked until it is managed."
                        ),
                        severity="critical",
                    )
                )
                if decision is not None:
                    payload = (
                        dict(decision.raw_payload)
                        if isinstance(decision.raw_payload, dict)
                        else {}
                    )
                    payload["prior_delivery_contract_ids"] = list(
                        preflight.prior_delivery_contract_ids
                    )
                    decision.raw_payload = payload
            if position_reducing and adjustment_block is None:
                if abs(resulting_position_qty) <= 1e-9:
                    if dispatch is not None:
                        try:
                            position = bot_exposure.identity(preflight.positions, int(config.account_id), contract_id)
                            dispatch.close = bot_exposure.CloseAuthority(
                                int(config.account_id), contract_id, preflight.current_position_qty,
                                position, 1 if preflight.current_position_qty > 0 else 0,
                            )
                        except ValueError as exc:
                            additional_blocks.append(RiskBlock(
                                code="position_ownership_unverified", message=str(exc), severity="critical",
                            ))
                    additional_blocks.append(
                        RiskBlock(
                            code=(
                                "working_orders_require_cancel_for_exit"
                                if preflight.working_order_signed_sizes
                                else "verified_flatten_required"
                            ),
                            message=(
                                "The reduce-only position exit must use the provider close endpoint "
                                "and be verified flat."
                            ),
                            severity="critical",
                        )
                    )
                else:
                    additional_blocks.append(
                        RiskBlock(
                            code="partial_reduction_not_supported",
                            message=(
                                "ProjectX Order/place has no authoritative reduce-only flag; "
                                "partial automated reductions are blocked."
                            ),
                            severity="critical",
                        )
                    )
            if (
                preflight.working_order_signed_sizes
                and adjustment_block is None
                and not position_reducing
            ):
                current_provider_position = preflight.current_position_qty
                safe_combined_reduction = (
                    abs(current_provider_position) > 1e-9
                    and signed_change * current_provider_position < 0
                    and all(
                        size * current_provider_position < 0
                        for size in preflight.working_order_signed_sizes
                    )
                    and (
                        abs(signed_change)
                        + sum(abs(size) for size in preflight.working_order_signed_sizes)
                        <= abs(current_provider_position) + 1e-9
                    )
                )
                worst_case_position = max(
                    abs(resulting_position_qty),
                    abs(resulting_position_qty + positive_working),
                    abs(resulting_position_qty + negative_working),
                )
                position_limit = min(float(config.max_contracts), float(config.max_open_position))
                if not safe_combined_reduction:
                    additional_blocks.append(
                        RiskBlock(
                            code="working_order_direction_conflict",
                            message=(
                                "A working provider order already has the proposed side; routing another order "
                                "could duplicate or reverse the intended trade."
                            ),
                            severity="critical",
                        )
                    )
                elif worst_case_position > position_limit:
                    additional_blocks.append(
                        RiskBlock(
                            code="working_order_exposure",
                            message=(
                                "Working provider orders plus the proposed order could exceed the configured "
                                "position limit."
                            ),
                            severity="critical",
                        )
                    )

        if client is not None and reconcile_live_submissions:
            reconciliation = reconcile_unresolved_order_attempts(
                db,
                user_id=user_id,
                account_id=int(config.account_id),
                client=client,
                ignore_order_attempt_id=ignore_order_attempt_id,
            )
            unresolved_count, reconciliation_error = reconciliation
            if reconciliation.resolved_count:
                additional_blocks.append(
                    RiskBlock(
                        code="order_reconciliation_settling",
                        message=(
                            f"{reconciliation.resolved_count} prior order submission(s) were reconciled during "
                            "this preflight; provider positions must be refreshed before routing."
                        ),
                        severity="critical",
                    )
                )
            if unresolved_count:
                suffix = (
                    f" Provider reconciliation failed: {sanitize_error(reconciliation_error, max_length=180)}"
                    if reconciliation_error is not None
                    else ""
                )
                additional_blocks.append(
                    RiskBlock(
                        code="unresolved_order_submission",
                        message=(
                            f"{unresolved_count} prior live order submission(s) remain unresolved; "
                            f"new routing is blocked until reconciled.{suffix}"
                        ),
                        severity="critical",
                    )
                )
            settling_count = _recent_live_submission_count(
                db,
                user_id=user_id,
                account_id=int(config.account_id),
                ignore_order_attempt_id=ignore_order_attempt_id,
            )
            if settling_count:
                additional_blocks.append(
                    RiskBlock(
                        code="recent_live_submission_settling",
                        message=(
                            f"{settling_count} recent live order submission(s) may not yet be reflected in "
                            "provider positions; new routing is temporarily blocked."
                        ),
                        severity="critical",
                    )
                )

    latest_candle_age_seconds = _candle_delivery_delay_seconds(latest_candle, symbol=symbol or contract_id, now=now)
    if dom_strategy and not position_reducing:
        from .topbot_depth import feed, utc
        from .topbot_session import runner_entry_boundary_reason
        from .practice_session import reviewed_until
        from . import topbot_reclaim as reclaim
        depth = (reclaim.snapshot(user_id, config.account_id, contract_id, now=depth_check_clock)
                 if reclaim.selected(config.strategy_params) else feed.snapshot(user_id, contract_id, now=depth_check_clock))
        now = utc(depth["checked_at"]) if depth.get("checked_at") else depth_check_clock or datetime.now(timezone.utc)
        trading_hours = (config.trading_start_time, config.trading_end_time)
        end = reviewed_until(config) if not dry_run and reclaim.selected(config.strategy_params) else None
        boundary = runner_entry_boundary_reason(now, symbol=symbol or "MNQ", trading_hours=trading_hours,
                                                reviewed_until=end)
        if boundary:
            additional_blocks.append(RiskBlock(
                code=boundary,
                message="The TopBot entry window is closed. Check the session hours and any early close.",
            ))
        signal_depth = (decision.raw_payload or {}).get("depth_entry", {}) if decision is not None else {}
        latest_candle_age_seconds = (now-utc(depth["observed_at"])).total_seconds() if depth.get("ready") else None
        params = _normalize_strategy_params("topbot_adaptive", config.strategy_params)
        from .topbot_strategy import exit_mode, entry_recheck_failures
        if decision is not None and (decision.raw_payload or {}).get("exit_mode", "trailing") != exit_mode(params, now):
            additional_blocks.append(RiskBlock(code="dom_exit_policy_changed",
                message="The session exit settings changed; wait for a fresh entry signal."))
        failed_checks = entry_recheck_failures(depth, signal_depth.get("episode_at"), action, params)
        if decision is not None:
            decision.raw_payload = {**(decision.raw_payload or {}), "depth_recheck": {
                "checked_at": now.isoformat(), "observed_at": depth.get("observed_at"),
                "age_seconds": latest_candle_age_seconds, "ready": bool(depth.get("ready")),
                "reason": depth.get("reason"), "episode_at": depth.get("episode_at"),
                "signal_episode_at": signal_depth.get("episode_at"), "imbalance": depth.get("imbalance"),
                "persistence_seconds": depth.get("persistence_seconds"),
                "required_imbalance": None if reclaim.selected(params) else params["imbalance_threshold"],
                "required_persistence_seconds": params["persistence_seconds"],
                "bid": depth.get("bid"), "ask": depth.get("ask"), "evidence": depth.get("evidence"),
                "failed_checks": failed_checks, "phase": "final" if perform_live_preflight else "initial",
            }}
        if failed_checks:
            details = ", ".join(check.replace("_", " ") for check in failed_checks)
            if "depth_unavailable" in failed_checks:
                details += f" ({depth.get('reason', 'No valid depth')})"
            additional_blocks.append(RiskBlock(code="dom_signal_expired", message=f"Depth no longer qualifies; entry skipped: {details}."))
        contracts = params.get("entry_contracts", 1)
        if order_size != contracts or float(config.max_contracts) != contracts or float(config.order_size) != contracts:
            additional_blocks.append(RiskBlock(code="dom_size_invalid", message="Order size must match the configured MNQ entry size and contract limit."))
    if order_attempt is not None and not position_reducing:
        protection_block = _order_attempt_protection_block(
            config=config,
            order_attempt=order_attempt,
        )
        if protection_block is not None:
            additional_blocks.append(protection_block)
    authoritative_entry_risk_required = bool(
        live_preflight_required and perform_live_preflight and preflight is not None
    )
    if authoritative_entry_risk_required and not position_reducing and account_automation_eligible is True:
        from .practice_session import settings_match
        try:
            approval = practice_accounts.verify(user_id, int(config.account_id), preflight.provider_accounts,
                                                preflight.provider_probe_started,
                                                config_id=practice_accounts.review_config(config))
            if account.name != approval.provider_name or account.archived_at is not None or not settings_match(config):
                raise ValueError(practice_accounts.DENIED)
            if dispatch is not None:
                dispatch.entry = approval
        except ValueError:
            additional_blocks.append(_practice_entry_block())
    bot_loss_pnl = None
    if not dry_run and not position_reducing and dom_strategy:
        from . import topbot_profit_guard as profit_guard
        from .topbot_reclaim import selected as wall_selected
        from .topbot_wall_loss import WallLoss
        try:
            limit = profit_guard.configured_limits(config.strategy_params)
            profit_state = profit_guard.read(user_id, int(config.account_id), limit=limit, now=now)
            if observe_daily_guard and authoritative_entry_risk_required and not profit_state["trigger"]:
                if (not preflight.unrealized_pnl_complete
                        or trading_day_date(preflight.observed_at) != trading_day_date(now)):
                    raise ValueError("Complete current-session P&L is required")
                def load_loss_scope(at):
                    return WallLoss.load(db, user_id, int(config.account_id), int(config.id), at,
                                         exclude=ignore_order_attempt_id)
                wall = wall_selected(config.strategy_params)
                if abs(preflight.current_position_qty) > 1e-9 or (wall and preflight.account_has_open_position):
                    # The common entry preflight may value an existing position
                    # at a candle close. Profit exits require current executable
                    # quotes (or the broker's current unrealized P&L) instead.
                    profit_state = profit_guard.poll(user_id, int(config.account_id), contract_id, client, limit,
                                                     load_loss_scope=load_loss_scope if wall else None)
                else:
                    loss_scope = load_loss_scope(now) if wall else None
                    profit_state = profit_guard.observe(user_id, int(config.account_id),
                        preflight.daily_pnl + preflight.account_unrealized_pnl, limit=limit, now=now,
                        loss_pnl=loss_scope.pnl(preflight.daily_fills, [], now) if loss_scope else None,
                        loss_config_id=loss_scope.config_id if loss_scope else None)
            if wall_selected(config.strategy_params) and profit_state.get("loss_config_id") == config.id:
                bot_loss_pnl = profit_state["loss_pnl"]
            profit_block = profit_guard.risk_block(profit_state)
            if profit_block is not None:
                additional_blocks.append(profit_block)
        except Exception:
            additional_blocks.append(RiskBlock(code="daily_profit_guard_unavailable",
                message="Daily profit protection could not be verified. New entries are blocked.", severity="critical"))
    proposed_stop_risk = _proposed_order_stop_risk(
        order_attempt=order_attempt,
        decision=decision,
        order_size=order_size,
        instrument_spec=instrument_spec,
    )
    from .topbot_strategy import daily_entry_limit_enabled
    blocks = additional_blocks + evaluate_risk(
        RiskEvaluationContext(
            bot_enabled=bool(config.enabled),
            account_state=account_state,
            account_can_trade=account_can_trade,
            live_funded_account=_looks_like_live_funded_account(account),
            configured_execution_mode=str(config.execution_mode),
            dry_run=dry_run,
            confirm_live_order_routing=confirm_live_order_routing,
            running_under_tests=running_under_tests(),
            live_environment_enabled=live_execution_environment_enabled(),
            contract_allowed=_is_contract_allowed(config, contract_id=contract_id, symbol=symbol),
            action=action,
            order_size=order_size,
            resulting_position_qty=resulting_position_qty,
            max_contracts=float(config.max_contracts),
            max_open_position=float(config.max_open_position),
            trades_today=trades_today,
            max_trades_per_day=int(config.max_trades_per_day),
            daily_entry_limit_enabled=daily_entry_limit_enabled(config),
            daily_pnl=daily_pnl,
            bot_loss_pnl=bot_loss_pnl,
            max_daily_loss=float(config.max_daily_loss),
            latest_candle_age_seconds=latest_candle_age_seconds,
            max_data_staleness_seconds=int(config.max_data_staleness_seconds),
            inside_trading_session=str(config.strategy_type) == "topbot_adaptive" or _is_inside_trading_session(
                str(config.trading_start_time),
                str(config.trading_end_time),
                now=now,
            ),
            delayed_session_block=_delayed_orb_session_loss_block(db, user_id=user_id, config=config),
            cooldown_block=cooldown_block,
            position_reducing=position_reducing,
            defer_entry_risk_until_authoritative=bool(
                live_preflight_required and not perform_live_preflight
            ),
            account_automation_eligible=account_automation_eligible,
            require_account_classification=authoritative_entry_risk_required,
            account_gross_position_qty=account_gross_position_qty,
            max_account_gross_position=(
                min(float(config.max_contracts), float(config.max_open_position))
                if authoritative_entry_risk_required
                else None
            ),
            account_unrealized_pnl=account_unrealized_pnl,
            unrealized_pnl_complete=unrealized_pnl_complete,
            proposed_stop_risk=proposed_stop_risk,
            require_proposed_stop_risk=bool(
                authoritative_entry_risk_required and not position_reducing
            ),
            exchange_session_open=futures_session_is_open(
                now,
                symbol=symbol or contract_id,
            ),
        )
    )

    if decision is not None and dom_strategy and not position_reducing:
        from .topbot_entry_checks import snapshot
        if authoritative_entry_risk_required and blocks:
            decision.raw_payload["depth_recheck"]["account_entries_today"] = trades_today
        decision.raw_payload = {**(decision.raw_payload or {}), "entry_checks": snapshot(
            blocks, checked_at=now,
            episode_at=(decision.raw_payload or {}).get("depth_entry", {}).get("episode_at"),
            authoritative=authoritative_entry_risk_required,
        )}
    return blocks


def _is_strict_position_reduction(
    *,
    current_position_qty: float,
    resulting_position_qty: float,
) -> bool:
    if not math.isfinite(current_position_qty) or not math.isfinite(resulting_position_qty):
        return False
    epsilon = 1e-9
    if abs(current_position_qty) <= epsilon:
        return False
    if abs(resulting_position_qty) >= abs(current_position_qty) - epsilon:
        return False
    return (
        abs(resulting_position_qty) <= epsilon
        or resulting_position_qty * current_position_qty > 0
    )


def _mark_order_attempt_reduce_only(
    order_attempt: BotOrderAttempt | None,
    *,
    decision: BotDecision | None,
) -> None:
    if decision is not None:
        payload = dict(decision.raw_payload) if isinstance(decision.raw_payload, dict) else {}
        payload["execution_classification"] = "reduce_only"
        decision.raw_payload = payload
    if order_attempt is None:
        return
    request = dict(order_attempt.raw_request) if isinstance(order_attempt.raw_request, dict) else {}
    # ProjectX does not expose a reduce-only flag for Order/place.  Exact
    # authoritative sizing supplies that invariant; attached entry brackets
    # must be removed because they could create fresh exposure after a flatten.
    request.pop("stopLossBracket", None)
    request.pop("takeProfitBracket", None)
    request["executionIntent"] = "reduce_only"
    plan = request.get("strategyOrderPlan")
    plan = dict(plan) if isinstance(plan, dict) else {}
    plan["execution_classification"] = "reduce_only"
    request["strategyOrderPlan"] = plan
    order_attempt.raw_request = request


def _proposed_order_stop_risk(
    *,
    order_attempt: BotOrderAttempt | None,
    decision: BotDecision | None,
    order_size: float,
    instrument_spec: InstrumentSpec | None,
) -> float | None:
    if instrument_spec is None or not math.isfinite(instrument_spec.tick_value) or instrument_spec.tick_value <= 0:
        return None
    if not math.isfinite(order_size) or order_size <= 0:
        return None

    if order_attempt is not None and isinstance(order_attempt.raw_request, dict):
        bracket = order_attempt.raw_request.get("stopLossBracket")
        if _valid_bracket_payload(bracket, expected_type=4):
            from .probabilistic_strategy import Costs
            return round((float(bracket["ticks"]) * float(instrument_spec.tick_value)
                    + Costs().describe()["fees_usd"] + 2 * float(instrument_spec.tick_value)) * float(order_size), 8)

    payload = decision.raw_payload if decision is not None and isinstance(decision.raw_payload, dict) else {}
    entry_price = _finite_optional_float(decision.price if decision is not None else payload.get("entry_price"))
    stop_loss = _finite_optional_float(payload.get("stop_loss"))
    if (
        entry_price is None
        or stop_loss is None
        or not math.isfinite(instrument_spec.tick_size)
        or instrument_spec.tick_size <= 0
    ):
        return None
    stop_ticks = max(1, int(round(abs(entry_price - stop_loss) / instrument_spec.tick_size)))
    from .probabilistic_strategy import Costs
    return round((float(stop_ticks) * float(instrument_spec.tick_value)
            + Costs().describe()["fees_usd"] + 2 * float(instrument_spec.tick_value)) * float(order_size), 8)


def _fresh_cached_account_automation_eligibility(
    account: Account,
    *,
    now: datetime | None = None,
) -> bool | None:
    simulated = getattr(account, "provider_simulated", None)
    observed_at = getattr(account, "provider_classification_observed_at", None)
    if not isinstance(simulated, bool) or not isinstance(observed_at, datetime):
        return None
    age = _as_utc(now or datetime.now(timezone.utc)) - _as_utc(observed_at)
    if age < timedelta(seconds=-30) or age > _ACCOUNT_AUTOMATION_CLASSIFICATION_MAX_AGE:
        return None
    return simulated


def _projectx_contract_family(contract_id: str | None) -> str | None:
    value = str(contract_id or "").strip().upper()
    parts = value.split(".")
    if len(parts) < 5 or parts[:3] != ["CON", "F", "US"]:
        return None
    if not all(part.strip() for part in parts[3:]):
        return None
    # ProjectX outright IDs end with a delivery token (for example U26).
    # Comparing the provider-native prefix avoids UI/provider root aliases such
    # as NQ/ENQ and MGC/GMET.
    return ".".join(parts[:-1])


def _same_futures_contract_family(
    *,
    execution_contract_id: str,
    candidate_contract_id: str,
    execution_family: str | None,
    execution_root: str | None,
) -> bool:
    if str(candidate_contract_id) == str(execution_contract_id):
        return True
    candidate_family = _projectx_contract_family(candidate_contract_id)
    if execution_family is not None and candidate_family is not None:
        return candidate_family == execution_family
    return bool(
        execution_root is not None
        and normalize_symbol_key(candidate_contract_id) == execution_root
    )


def _fetch_account_daily_pnl(client, *, account_id: int, observed_at: datetime, fills=None):
    """Shared complete broker history and net-fee basis for entry and daily protection."""
    pnl_start, pnl_end = trading_day_bounds_utc(trading_day_date(observed_at))
    trade_fetch = fetch_trade_history_all_pages(
        client,
        account_id=int(account_id),
        start=pnl_start,
        end=min(pnl_end, observed_at),
        limit=_LIVE_PREFLIGHT_TRADE_PAGE_SIZE,
        max_pages=_LIVE_PREFLIGHT_TRADE_MAX_PAGES,
        require_valid_collection=True,
    )
    if trade_fetch.is_truncated:
        raise ProjectXClientError(
            "ProjectX Trade/search pagination was incomplete during live preflight."
        )
    trade_events = trade_fetch.events
    daily_pnl = 0.0
    entry_trades_today = 0
    latest_account_loss_at: datetime | None = None
    for event in trade_events:
        if not isinstance(event, dict) or int(event.get("account_id", -1)) != int(account_id):
            raise ProjectXClientError("ProjectX returned a trade for the wrong account.")
        if _trade_payload_is_voided(event):
            continue
        event_timestamp = event.get("timestamp")
        if not isinstance(event_timestamp, datetime):
            raise ProjectXClientError("ProjectX returned a trade without a valid timestamp.")
        event_timestamp = _as_utc(event_timestamp)
        if event_timestamp < pnl_start or event_timestamp > min(pnl_end, observed_at):
            continue
        # Canonical realized P&L is represented by the closing execution. Its
        # stored/provider fee is per-side, so the closed row is normalized to a
        # round turn and receives the same Topstep commission used by metrics.
        if event.get("pnl") is None:
            entry_trades_today += 1
            if fills is not None:
                fills.append((event, None))
            continue
        fees = _finite_optional_float(event.get("fees"))
        pnl = _finite_optional_float(event.get("pnl"))
        commissions = (
            _finite_optional_float(event.get("commissions"))
            if event.get("commissions") is not None
            else None
        )
        if fees is None or pnl is None or (event.get("commissions") is not None and commissions is None):
            raise ProjectXClientError("ProjectX returned non-finite daily P&L data.")
        effective_fee = effective_topstep_trade_fee(
            trade_timestamp=event_timestamp,
            pnl=pnl,
            fees=fees,
            symbol=_normalized_optional_text(event.get("symbol")),
            contract_id=_normalized_optional_text(event.get("contract_id")),
            size=_finite_optional_float(event.get("size")),
            raw_fee_is_per_side=str(event.get("fee_scope") or "per_side") != "round_turn",
            commissions=commissions,
        )
        daily_pnl += pnl - effective_fee
        if fills is not None:
            fills.append((event, pnl - effective_fee))
        if pnl - effective_fee < 0:
            latest_account_loss_at = max(latest_account_loss_at or event_timestamp, event_timestamp)
    if not math.isfinite(daily_pnl):
        raise ProjectXClientError("ProjectX daily P&L total is not finite.")

    return daily_pnl, entry_trades_today, latest_account_loss_at


def _fetch_live_execution_preflight(
    client: ProjectXClient,
    *,
    account_id: int,
    contract_id: str,
    symbol: str | None = None,
    mark_price: float | None = None,
    point_value: float | None = None,
    cached_account_automation_eligible: bool | None = None,
    now: datetime | None = None,
) -> LiveExecutionPreflight:
    observed_at = _as_utc(now or datetime.now(timezone.utc))
    provider_probe_started = practice_accounts.monotonic()
    accounts = client.list_accounts(only_active_accounts=False)
    provider_account = next(
        (
            row
            for row in accounts
            if isinstance(row, dict) and int(row.get("id", -1)) == int(account_id)
        ),
        None,
    )
    if provider_account is None:
        raise ProjectXClientError("ProjectX did not return the configured account during live preflight.")
    provider_can_trade = provider_account.get("can_trade")
    if not isinstance(provider_can_trade, bool):
        raise ProjectXClientError("ProjectX did not provide authoritative account tradability.")
    provider_account_state = str(provider_account.get("status") or "").strip().upper()
    if provider_account_state not in {"ACTIVE", "LOCKED_OUT", "HIDDEN"}:
        raise ProjectXClientError("ProjectX returned an unknown account state during live preflight.")
    provider_simulated = provider_account.get("simulated")
    account_automation_eligible = (
        provider_simulated
        if isinstance(provider_simulated, bool)
        else cached_account_automation_eligible
    )

    positions = client.search_open_positions(account_id=int(account_id))
    current_position_qty = 0.0
    position_qty_by_contract: dict[str, float] = {}
    account_unrealized_pnl = 0.0
    unrealized_pnl_complete = True
    execution_family = _projectx_contract_family(contract_id)
    execution_root = normalize_symbol_key(symbol) or normalize_symbol_key(contract_id)
    prior_delivery_contract_ids: set[str] = set()
    for position in positions:
        if not isinstance(position, dict) or int(position.get("account_id", -1)) != int(account_id):
            raise ProjectXClientError("ProjectX returned a position for the wrong account.")
        signed_size = _finite_optional_float(position.get("signed_size"))
        if signed_size is None:
            raise ProjectXClientError("ProjectX returned an invalid signed open-position size.")
        position_contract_id = str(position.get("contract_id") or "")
        if not position_contract_id:
            raise ProjectXClientError("ProjectX returned an open position without a contract ID.")
        position_qty_by_contract[position_contract_id] = (
            position_qty_by_contract.get(position_contract_id, 0.0) + signed_size
        )
        is_execution_contract = position_contract_id == str(contract_id)
        if (
            not is_execution_contract
            and _same_futures_contract_family(
                execution_contract_id=contract_id,
                candidate_contract_id=position_contract_id,
                execution_family=execution_family,
                execution_root=execution_root,
            )
        ):
            prior_delivery_contract_ids.add(position_contract_id)
        if is_execution_contract:
            current_position_qty += signed_size

        unrealized_pnl = _finite_optional_float(position.get("unrealized_pnl"))
        if unrealized_pnl is None and is_execution_contract:
            average_price = _finite_optional_float(position.get("average_price"))
            if (
                average_price is not None
                and mark_price is not None
                and math.isfinite(mark_price)
                and point_value is not None
                and math.isfinite(point_value)
                and point_value > 0
            ):
                unrealized_pnl = (
                    (float(mark_price) - average_price)
                    * abs(signed_size)
                    * float(point_value)
                    * (1.0 if signed_size > 0 else -1.0)
                )
        if unrealized_pnl is None:
            unrealized_pnl_complete = False
        else:
            account_unrealized_pnl += unrealized_pnl
    if not math.isfinite(current_position_qty) or any(
        not math.isfinite(value) for value in position_qty_by_contract.values()
    ):
        raise ProjectXClientError("ProjectX open-position total is not finite.")
    if not math.isfinite(account_unrealized_pnl):
        raise ProjectXClientError("ProjectX unrealized P&L total is not finite.")

    open_orders = client.search_open_orders(account_id=int(account_id))
    working_order_signed_sizes: list[float] = []
    working_orders: list[dict[str, Any]] = []
    working_sizes_by_contract: dict[str, list[float]] = {}
    for open_order in open_orders:
        if not isinstance(open_order, dict) or int(open_order.get("account_id", -1)) != int(account_id):
            raise ProjectXClientError("ProjectX returned an open order for the wrong account.")
        if open_order.get("status") not in {1, 6}:
            raise ProjectXClientError("ProjectX Order/searchOpen returned a non-working order status.")
        signed_size = _finite_optional_float(open_order.get("signed_size"))
        if signed_size is None or abs(signed_size) <= 0:
            raise ProjectXClientError("ProjectX returned an invalid working-order size.")
        open_order_contract_id = str(open_order.get("contract_id") or "")
        if not open_order_contract_id:
            raise ProjectXClientError("ProjectX returned an open order without a contract ID.")
        working_sizes_by_contract.setdefault(open_order_contract_id, []).append(signed_size)
        if open_order_contract_id == str(contract_id):
            working_order_signed_sizes.append(signed_size)
            working_orders.append(dict(open_order))
        elif (
            _same_futures_contract_family(
                execution_contract_id=contract_id,
                candidate_contract_id=open_order_contract_id,
                execution_family=execution_family,
                execution_root=execution_root,
            )
        ):
            prior_delivery_contract_ids.add(open_order_contract_id)

    def contract_worst_case_gross(contract_key: str) -> float:
        position_qty = position_qty_by_contract.get(contract_key, 0.0)
        working_sizes = working_sizes_by_contract.get(contract_key, [])
        positive_working = math.fsum(max(0.0, size) for size in working_sizes)
        negative_working = math.fsum(min(0.0, size) for size in working_sizes)
        return max(
            abs(position_qty),
            abs(position_qty + positive_working),
            abs(position_qty + negative_working),
        )

    exposure_contract_ids = set(position_qty_by_contract) | set(working_sizes_by_contract)
    account_gross_position_qty = math.fsum(
        contract_worst_case_gross(contract_key)
        for contract_key in exposure_contract_ids
    )
    current_contract_worst_case_gross_qty = contract_worst_case_gross(str(contract_id))
    if not math.isfinite(account_gross_position_qty):
        raise ProjectXClientError("ProjectX account-wide working exposure is not finite.")

    daily_fills = []
    daily_pnl, entry_trades_today, latest_account_loss_at = _fetch_account_daily_pnl(
        client, account_id=account_id, observed_at=observed_at, fills=daily_fills,
    )

    return LiveExecutionPreflight(
        account_state=provider_account_state,
        account_can_trade=provider_can_trade,
        account_automation_eligible=account_automation_eligible,
        current_position_qty=current_position_qty,
        account_has_open_position=any(abs(qty) > 1e-9 for qty in position_qty_by_contract.values()),
        working_order_signed_sizes=tuple(working_order_signed_sizes),
        working_orders=tuple(working_orders),
        account_gross_position_qty=account_gross_position_qty,
        current_contract_worst_case_gross_qty=current_contract_worst_case_gross_qty,
        account_unrealized_pnl=account_unrealized_pnl,
        unrealized_pnl_complete=unrealized_pnl_complete,
        daily_pnl=daily_pnl,
        entry_trades_today=entry_trades_today,
        prior_delivery_contract_ids=tuple(sorted(prior_delivery_contract_ids)),
        observed_at=observed_at,
        latest_account_loss_at=latest_account_loss_at,
        daily_fills=tuple(daily_fills),
        positions=tuple(positions),
        provider_accounts=tuple(accounts),
        provider_probe_started=provider_probe_started,
    )


def _matching_reconciled_order(entry: BotOrderAttempt, orders: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A tag alone is not proof: require one matching immutable order identity."""
    tag = _normalized_optional_text((entry.raw_request or {}).get("customTag"))
    if not tag:
        return None
    matches = [row for row in orders if isinstance(row, dict)
               and _normalized_optional_text(row.get("custom_tag")) == tag]
    if len(matches) != 1:
        return None
    row = matches[0]
    order_id = _normalized_optional_text(row.get("order_id"))
    if (order_id is None or row.get("account_id") != int(entry.account_id)
            or str(row.get("contract_id") or "") != str(entry.contract_id)
            or (entry.provider_order_id is not None and str(entry.provider_order_id) != order_id)):
        return None
    return row


def reconcile_unresolved_order_attempts(
    db: Session,
    *,
    user_id: str,
    account_id: int,
    client: ProjectXClient,
    now: datetime | None = None,
    ignore_order_attempt_id: int | None = None,
) -> ReconciliationOutcome:
    """Reconcile ambiguous/crash-window submissions by deterministic provider tag.

    A provider miss is intentionally not treated as proof that no order was
    accepted. Such attempts remain unresolved until a matching provider order
    is observed or an operator resolves the audit row.
    """

    query = (
        db.query(BotOrderAttempt)
        .filter(BotOrderAttempt.user_id == user_id)
        .filter(BotOrderAttempt.account_id == int(account_id))
        .filter(BotOrderAttempt.execution_mode == "live")
        .filter(BotOrderAttempt.status.in_(["pending", "submission_unknown"]))
    )
    if ignore_order_attempt_id is not None:
        query = query.filter(BotOrderAttempt.id != int(ignore_order_attempt_id))
    rows = query.order_by(BotOrderAttempt.created_at.asc(), BotOrderAttempt.id.asc()).all()
    if not rows:
        return ReconciliationOutcome(unresolved_count=0, error=None)

    observed_at = _as_utc(now or datetime.now(timezone.utc))
    created_values = [_as_utc(row.created_at) for row in rows if row.created_at is not None]
    search_start = (min(created_values) if created_values else observed_at) - timedelta(minutes=5)
    try:
        provider_orders = client.search_orders(
            account_id=int(account_id),
            start=search_start,
            end=observed_at,
        )
    except Exception as exc:
        return ReconciliationOutcome(unresolved_count=len(rows), error=exc)

    orders_by_tag: dict[str, list[dict[str, Any]]] = {}
    for provider_order in provider_orders:
        if not isinstance(provider_order, dict):
            continue
        custom_tag = _normalized_optional_text(provider_order.get("custom_tag"))
        if custom_tag:
            orders_by_tag.setdefault(custom_tag, []).append(provider_order)

    resolved_count = 0
    for row in rows:
        request_payload = row.raw_request if isinstance(row.raw_request, dict) else {}
        custom_tag = _normalized_optional_text(request_payload.get("customTag"))
        matches = orders_by_tag.get(custom_tag or "", [])
        if len(matches) != 1:
            continue
        match = _matching_reconciled_order(row, matches)
        # A deterministic tag is a lookup aid, not proof of order identity.
        # Never clear the ambiguity latch using an unrelated account/contract
        # or a previously recorded, conflicting provider order ID.
        if match is None:
            row.rejection_reason = "Provider tag matched an inconsistent order identity; reconciliation remains blocked."
            continue
        provider_order_id = _normalized_optional_text(match.get("order_id"))
        if provider_order_id is None:
            continue
        previous_status = row.status
        previous_provider_id = row.provider_order_id
        row.provider_order_id = provider_order_id
        row.raw_response = {
            "reconciled": True,
            "provider_order": match.get("raw_payload") or match,
        }
        provider_status = match.get("status")
        if provider_status in {1, 6}:
            # Open and Pending are still working orders. Preserve the unresolved
            # state so a later candle cannot route additional exposure.
            row.rejection_reason = "Provider order is still open or pending; live routing remains blocked."
        elif provider_status == 5:
            row.status = "rejected"
            row.rejection_reason = "Provider order was found by custom tag with rejected status."
            row.updated_at = observed_at
            resolved_count += 1
        elif provider_status in {2, 3, 4}:
            row.status = "cancelled" if provider_status in {3, 4} else "submitted"
            row.rejection_reason = None
            row.updated_at = observed_at
            resolved_count += 1

        if row.status != previous_status or row.provider_order_id != previous_provider_id:
            diagnostic_event(logger, "bot_order_reconciled",
                             order_attempt_id=row.id, bot_run_id=row.bot_run_id,
                             bot_config_id=row.bot_config_id, account_id=account_id,
                             correlation_id=row.correlation_id, previous_state=previous_status,
                             order_status=row.status, provider_order_id=row.provider_order_id,
                             persistence="pending_commit")

    unresolved_count = sum(str(row.status) in {"pending", "submission_unknown"} for row in rows)
    return ReconciliationOutcome(
        unresolved_count=int(unresolved_count),
        error=None,
        resolved_count=resolved_count,
    )


def _recent_live_submission_count(
    db: Session,
    *,
    user_id: str,
    account_id: int,
    ignore_order_attempt_id: int | None = None,
    now: datetime | None = None,
) -> int:
    cutoff = _as_utc(now or datetime.now(timezone.utc)) - _LIVE_SUBMISSION_SETTLEMENT_WINDOW
    query = (
        db.query(BotOrderAttempt.id)
        .filter(BotOrderAttempt.user_id == user_id)
        .filter(BotOrderAttempt.account_id == int(account_id))
        .filter(BotOrderAttempt.execution_mode == "live")
        .filter(BotOrderAttempt.status == "submitted")
        .filter(
            or_(
                BotOrderAttempt.created_at >= cutoff,
                BotOrderAttempt.updated_at >= cutoff,
            )
        )
    )
    if ignore_order_attempt_id is not None:
        query = query.filter(BotOrderAttempt.id != int(ignore_order_attempt_id))
    return int(query.count())


def _market_candle_close_timestamp(candle: ProjectXMarketCandle) -> datetime:
    from .bot_market_analysis import _candle_end
    opened_at = _as_utc(candle.candle_timestamp)
    unit = str(candle.unit).strip().lower()
    unit_number = max(1, int(candle.unit_number))
    if unit != "month" and unit not in _UNIT_SECONDS_BY_NAME:
        return opened_at
    return _candle_end(opened_at, unit, unit_number)


def _candle_delivery_delay_seconds(candle, *, symbol: str | None, now: datetime | None = None) -> float | None:
    """Apply the configured staleness grace only after the next bar is due.

    A quiet quote stream between scheduled closes is not stale candle data.
    Exchange closures pause this clock; the separate session gate still blocks
    entry during a closure. Analysis and routing share the same open-time clock.
    """
    if candle is None:
        return None
    from .bot_market_analysis import _candle_expected_interval_seconds, _open_session_seconds
    observed = _as_utc(now or datetime.now(timezone.utc))
    closed_at = _market_candle_close_timestamp(candle)
    if bool(candle.is_partial) or closed_at > observed:
        return None
    interval = _candle_expected_interval_seconds(closed_at, str(candle.unit), int(candle.unit_number), symbol=symbol)
    return max(0, _open_session_seconds(closed_at, observed, symbol=symbol) - interval)


def _trade_payload_is_voided(event: dict[str, Any]) -> bool:
    if bool(event.get("voided")):
        return True
    raw_payload = event.get("raw_payload")
    if not isinstance(raw_payload, dict):
        return False
    raw = raw_payload.get("voided", raw_payload.get("isVoided", raw_payload.get("is_voided")))
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(raw)


def _non_voided_trade_event_expr():
    voided_text = func.lower(
        func.coalesce(
            ProjectXTradeEvent.raw_payload.op("->>")("voided"),
            ProjectXTradeEvent.raw_payload.op("->>")("isVoided"),
            ProjectXTradeEvent.raw_payload.op("->>")("is_voided"),
            "false",
        )
    )
    return ~voided_text.in_(("true", "1", "yes", "y", "on"))


def serialize_bot_config(row: BotConfig) -> dict[str, Any]:
    return _bot_serialization.serialize_bot_config(row)


def serialize_bot_run(row: BotRun) -> dict[str, Any]:
    return _bot_serialization.serialize_bot_run(row)


def serialize_bot_decision(row: BotDecision) -> dict[str, Any]:
    return _bot_serialization.serialize_bot_decision(row)


def serialize_bot_order_attempt(row: BotOrderAttempt) -> dict[str, Any]:
    return _bot_serialization.serialize_bot_order_attempt(row)


def serialize_bot_risk_event(row: BotRiskEvent) -> dict[str, Any]:
    return _bot_serialization.serialize_bot_risk_event(row)


def serialize_market_candle(row: ProjectXMarketCandle) -> dict[str, Any]:
    return _bot_serialization.serialize_market_candle(row)


def serialize_evaluation(result: EvaluationResult) -> dict[str, Any]:
    return _bot_serialization.serialize_evaluation(result)


def serialize_bot_trade_levels(row: BotDecision) -> dict[str, float | None] | None:
    """Expose persisted strategy levels without reconstructing strategy math."""

    if row.action not in {"BUY", "SELL"}:
        return None

    payload = row.raw_payload if isinstance(row.raw_payload, dict) else {}
    entry = _finite_optional_float(payload.get("entry_price"))
    if entry is None:
        entry = _finite_optional_float(row.price)
    stop = _finite_optional_float(payload.get("stop_loss"))
    target = None
    for key in ("take_profit", "final_take_profit", "partial_take_profit"):
        target = _finite_optional_float(payload.get(key))
        if target is not None:
            break

    if entry is None and stop is None and target is None:
        return None
    return {"entry": entry, "stop": stop, "target": target}


def build_signal_trade_evaluation(
    *,
    candles: list[ProjectXMarketCandle],
    config: BotConfig,
    signal: SignalResult,
    analysis: dict[str, Any],
    current_day_pnl: float | None = None,
    collected_context: dict[str, Any] | None = None,
    tick_size: float | None = None,
    tick_value: float | None = None,
    point_value: float | None = None,
) -> dict[str, Any] | None:
    if signal.action not in {"BUY", "SELL"} or not isinstance(signal.raw_payload, dict):
        return None

    payload = signal.raw_payload
    entry_price = _optional_float(payload.get("entry_price")) or _optional_float(signal.price)
    stop_loss = _optional_float(payload.get("stop_loss"))
    take_profit = (
        _optional_float(payload.get("take_profit"))
        or _optional_float(payload.get("final_take_profit"))
        or _optional_float(payload.get("partial_take_profit"))
    )
    if entry_price is None or stop_loss is None or take_profit is None:
        return None

    quantity = (
        _optional_float(payload.get("effective_order_size"))
        or _optional_float(payload.get("order_size"))
        or float(config.order_size)
    )
    closed_candles = _closed_candles(candles)
    if not closed_candles:
        return None

    if signal.candle_timestamp is not None and _as_utc(signal.candle_timestamp) != _as_utc(closed_candles[-1].candle_timestamp):
        analysis.setdefault("risk_notes", []).append("Advisory plan omitted: the signal timestamp differs from the latest closed candle.")
        return None
    timestamp = _market_candle_close_timestamp(closed_candles[-1])

    market_context = build_market_context_from_ohlcv(
        [
            {
                "timestamp": candle.candle_timestamp,
                "open": float(candle.open_price),
                "high": float(candle.high_price),
                "low": float(candle.low_price),
                "close": float(candle.close_price),
                "volume": float(candle.volume) if candle.volume is not None else None,
            }
            for candle in closed_candles
        ],
        current_price=float(closed_candles[-1].close_price),
        timestamp=_market_candle_close_timestamp(closed_candles[-1]),
        timeframe_unit=str(closed_candles[-1].unit),
        timeframe_unit_number=int(closed_candles[-1].unit_number),
        market_regime=_infer_trade_plan_market_regime(config=config, signal=signal, analysis=analysis),
        news_risk=(collected_context or {}).get("events", {}).get("news_risk", "unknown"),
    )
    if market_context is None:
        return None

    plan = TradePlan(
        symbol=str(config.symbol or config.contract_id),
        direction="long" if signal.action == "BUY" else "short",
        entry_price=entry_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        quantity=quantity,
        timestamp=timestamp,
        current_day_pnl=current_day_pnl,
        max_daily_loss=float(config.max_daily_loss),
        tick_size=tick_size,
        tick_value=tick_value,
        point_value=point_value,
    )
    try:
        return TradePlanEvaluator().evaluate(plan, market_context).to_payload()
    except ValueError as exc:
        # Trade-plan scoring is advisory and must never change order-routing
        # behavior. Surface the invalid plan as missing analysis context while
        # leaving the existing signal/risk-gate path untouched.
        risk_notes = analysis.get("risk_notes")
        if isinstance(risk_notes, list):
            risk_notes.append(f"Trade-plan evaluation unavailable: {exc}")
        return None


def _infer_trade_plan_market_regime(
    *,
    config: BotConfig,
    signal: SignalResult,
    analysis: dict[str, Any],
) -> str:
    if isinstance(signal.raw_payload, dict):
        raw_regime = str(signal.raw_payload.get("market_regime") or "").strip().lower()
        if raw_regime in {"trend", "range", "chop", "breakout", "reversal", "unknown"}:
            return raw_regime
        chop_state = signal.raw_payload.get("chop")
        if isinstance(chop_state, dict) and bool(chop_state.get("is_choppy")):
            return "chop"

    analysis_regime = str(analysis.get("market_regime") or "").strip().lower()
    if analysis_regime in {"trend", "range", "chop"}:
        return analysis_regime
    if analysis_regime == "quiet":
        return "range"

    strategy_type = str(config.strategy_type)
    if strategy_type in {
        _STRATEGY_DONCHIAN_BREAKOUT,
        _STRATEGY_OPENING_RVOL_BREAKOUT,
        _STRATEGY_DELAYED_ORB_CONFIRMATION,
        _STRATEGY_ORB_FIBONACCI_PULLBACK,
        _STRATEGY_VWAP_GAP_RETRACE,
    }:
        return "breakout"
    if strategy_type in {
        _STRATEGY_BOLLINGER_MEAN_REVERSION,
        _STRATEGY_BOLLINGER_RSI_REVERSAL,
        _STRATEGY_FISHER_MEAN_REVERSION,
        _STRATEGY_VWAP_ATR_MEAN_REVERSION,
    }:
        return "reversal"
    if strategy_type in {
        _STRATEGY_EMA_SCALPING,
        _STRATEGY_EMA_TREND_PULLBACK,
        _STRATEGY_ATR_ADJUSTED_RELATIVE_STRENGTH,
        _STRATEGY_RELATIVE_STRENGTH_SPY,
        _STRATEGY_PULLBACK_TRAP_REVERSAL,
    }:
        return "trend"

    trend = str(analysis.get("trend") or "neutral")
    trend_strength = int(analysis.get("trend_strength") or 0)
    if trend in {"bullish", "bearish"} and trend_strength >= 65:
        return "trend"
    return "unknown"


def build_bot_market_analysis(
    *,
    candles: list[ProjectXMarketCandle],
    config: BotConfig,
    signal: SignalResult,
) -> dict[str, Any]:
    # Special strategies can request a fixed signal timeframe different from
    # the configuration's generic chart timeframe. Describe the actual input.
    candidates = []
    observed_at = datetime.now(timezone.utc)
    for row in candles:
        try:
            close_at = _market_candle_close_timestamp(row)
            fetched_at = getattr(row, "fetched_at", None)
            if not bool(row.is_partial) and close_at <= observed_at and (fetched_at is None or _as_utc(fetched_at) >= close_at):
                candidates.append(row)
        except (AttributeError, TypeError, ValueError):
            continue  # canonical normalization reports invalid input records
    identified = [row for row in candidates if getattr(row, "contract_id", None)]
    latest = max(identified or candidates, key=lambda row: _as_utc(row.candle_timestamp)) if candidates else None
    return build_canonical_market_analysis(
        candles=candles,
        timeframe_unit=str(latest.unit if latest is not None else config.timeframe_unit),
        timeframe_unit_number=int(latest.unit_number if latest is not None else config.timeframe_unit_number),
        fast_period=int(config.fast_period),
        slow_period=int(config.slow_period),
        signal_action=str(signal.action),
        stale_after_seconds=int(config.max_data_staleness_seconds),
        configured_contract_id=str(config.contract_id),
        configured_symbol=config.symbol,
    )


def _require_bot_config(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    lock_for_update: bool = False,
) -> BotConfig:
    query = (
        db.query(BotConfig)
        .filter(BotConfig.user_id == user_id)
        .filter(BotConfig.id == bot_config_id)
    )
    if lock_for_update and _session_dialect_name(db) == "postgresql":
        query = query.populate_existing().with_for_update()
    elif lock_for_update:
        query = query.populate_existing()
    row = query.one_or_none()
    if row is None:
        raise LookupError("bot_config_not_found")
    return row


def _find_bot_run(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    bot_run_id: int,
    lock_for_update: bool = False,
) -> BotRun | None:
    query = (
        db.query(BotRun)
        .filter(BotRun.user_id == user_id)
        .filter(BotRun.bot_config_id == bot_config_id)
        .filter(BotRun.id == bot_run_id)
    )
    if lock_for_update and _session_dialect_name(db) == "postgresql":
        query = query.populate_existing().with_for_update()
    elif lock_for_update:
        query = query.populate_existing()
    return query.one_or_none()


def _require_running_bot_run(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    bot_run_id: int,
    lock_for_update: bool = False,
) -> BotRun:
    run = _find_bot_run(
        db,
        user_id=user_id,
        bot_config_id=bot_config_id,
        bot_run_id=bot_run_id,
        lock_for_update=lock_for_update,
    )
    if run is None:
        raise LookupError("bot_run_not_found")
    if str(run.status) != "running":
        raise ValueError(f"Bot run {run.id} is {run.status} and cannot be evaluated.")
    return run


def _actionable_candle_timestamp(
    *,
    signal: SignalResult,
    candles: list[ProjectXMarketCandle],
    latest_candle: ProjectXMarketCandle | None,
) -> datetime | None:
    from .topbot_strategy import REVISION, reclaim
    payload = getattr(signal, "raw_payload", None) or {}
    if payload.get("strategy_revision") in (REVISION, reclaim.REVISION) and payload.get("depth_entry", {}).get("episode_at"):
        return _as_utc(signal.candle_timestamp) if signal.candle_timestamp is not None else None
    eligible = _closed_candles(candles)
    if signal.candle_timestamp is not None:
        signal_timestamp = _as_utc(signal.candle_timestamp)
        if eligible and _as_utc(eligible[-1].candle_timestamp) == signal_timestamp:
            return signal_timestamp
        return None
    if eligible:
        return _as_utc(eligible[-1].candle_timestamp)
    return None


def _find_order_attempt_by_idempotency_key(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    idempotency_key: str | None,
) -> BotOrderAttempt | None:
    if not idempotency_key:
        return None
    return (
        db.query(BotOrderAttempt)
        .filter(BotOrderAttempt.user_id == user_id)
        .filter(BotOrderAttempt.bot_config_id == bot_config_id)
        .filter(BotOrderAttempt.idempotency_key == idempotency_key)
        .one_or_none()
    )


def _require_order_attempt(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    order_attempt_id: int,
) -> BotOrderAttempt:
    row = (
        db.query(BotOrderAttempt)
        .filter(BotOrderAttempt.user_id == user_id)
        .filter(BotOrderAttempt.bot_config_id == bot_config_id)
        .filter(BotOrderAttempt.id == order_attempt_id)
        .one_or_none()
    )
    if row is None:
        raise LookupError("bot_order_attempt_not_found")
    return row


def _mark_duplicate_decision(
    decision: BotDecision,
    *,
    existing_attempt: BotOrderAttempt,
    idempotency_key: str | None,
) -> None:
    original_reason = str(decision.reason)
    decision.decision_type = "duplicate_skip"
    decision.reason = f"Duplicate actionable signal skipped; original attempt #{int(existing_attempt.id)} already claimed."
    payload = dict(decision.raw_payload) if isinstance(decision.raw_payload, dict) else {}
    payload.update(
        {
            "duplicate_skipped": True,
            "duplicate_of_order_attempt_id": int(existing_attempt.id),
            "duplicate_of_order_attempt_status": str(existing_attempt.status),
            "idempotency_key": idempotency_key,
            "original_signal_reason": original_reason,
        }
    )
    decision.raw_payload = payload


def _claim_order_attempt(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    run: BotRun | None,
    decision: BotDecision,
    contract_id: str,
    action: str,
    order_size: float,
    execution_mode: str,
    correlation_id: str,
    idempotency_key: str | None,
) -> tuple[BotOrderAttempt | None, BotOrderAttempt | None]:
    if not idempotency_key:
        raise ValueError("An actionable order attempt requires an idempotency key.")
    try:
        with db.begin_nested():
            row = _create_order_attempt(
                db,
                user_id=user_id,
                config=config,
                run=run,
                decision=decision,
                contract_id=contract_id,
                action=action,
                order_size=order_size,
                execution_mode=execution_mode,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
            )
            db.flush()
        return row, None
    except IntegrityError:
        # The SAVEPOINT contains the uniqueness failure, so the request can still
        # persist its duplicate-skip decision in the surrounding transaction.
        winner = _find_order_attempt_by_idempotency_key(
            db,
            user_id=user_id,
            bot_config_id=int(config.id),
            idempotency_key=idempotency_key,
        )
        if winner is None:
            raise
        return None, winner


def _practice_entry_block():
    return RiskBlock(code="practice_approval_required", message=practice_accounts.DENIED, severity="critical")


class _ProviderMutationFence:
    """Final database fence for live bot provider mutations.

    The account is intentionally not locked while the worker performs remote
    preflight reads.  Each provider mutation comes through ``require`` so a
    disconnect-driven classification invalidation or a newly-persisted account
    emergency intent can win before routing. For recurring evaluations, the
    deployment lease is also locked once, renewed before every mutation, and
    retained by this Session until the provider outcome and audit rows are
    committed. Synchronous starts deliberately carry no worker lease token.
    """

    def __init__(
        self,
        *,
        db: Session,
        token: BotWorkerLeaseToken | None,
        user_id: str,
        account_id: int,
        preflight_deadline: float | None = None,
    ) -> None:
        self.db = db
        self.token = token
        self.user_id = user_id
        self.account_id = int(account_id)
        self.preflight_deadline = preflight_deadline
        self._locked_lease: BotRuntimeLease | None = None

    def require(self, *, entry: practice_accounts.PracticeApproval | None = None) -> None:
        self._require_worker_mutation_allowed()
        self._require_preflight_fresh()
        # This SELECT FOR UPDATE occurs after remote preflight, not before it.
        # populate/refresh semantics are essential: the worker Session may have
        # loaded this identity before a streaming disconnect invalidated it.
        # Emergency intent insertion takes this same account lock before it
        # writes its latch, so locking Account first also closes the otherwise
        # unavoidable "checked no latch, then emergency inserts" race.
        account = _require_owned_account(
            self.db,
            user_id=self.user_id,
            account_id=self.account_id,
            lock_for_update=True,
            refresh_from_database=True,
        )
        _require_projectx_trade_data_source(account)
        if entry is not None and (not entry.current(self.user_id, self.account_id)
                or account.archived_at is not None or account.name != entry.provider_name):
            raise _ProviderMutationBlocked(_practice_entry_block())
        shared_account_block = _shared_broker_account_block(
            self.db, user_id=self.user_id, account_id=self.account_id
        )
        if shared_account_block is not None:
            raise _ProviderMutationBlocked(shared_account_block)
        if str(account.account_state) != "ACTIVE" or account.can_trade is not True:
            raise _ProviderMutationBlocked(
                RiskBlock(
                    code="account_tradability_changed",
                    message="The final account state is not explicitly active and tradable; routing was blocked.",
                    severity="critical",
                )
            )
        try:
            _require_account_emergency_latch_clear(
                self.db,
                user_id=self.user_id,
                account_id=self.account_id,
            )
        except AccountEmergencyLatchActiveError as exc:
            raise _ProviderMutationBlocked(
                RiskBlock(
                    code=exc.code,
                    message=(
                        "An account emergency flatten is pending or unconfirmed; "
                        "automatic provider routing is paused."
                    ),
                    severity="critical",
                )
            ) from exc

        observed_at = datetime.now(timezone.utc)
        automation_eligible = _fresh_cached_account_automation_eligibility(
            account,
            now=observed_at,
        )
        if automation_eligible is None:
            raise _ProviderMutationBlocked(
                RiskBlock(
                    code="account_automation_classification_unknown",
                    message=(
                        "The final provider-account classification is missing or stale; "
                        "automatic routing was not attempted."
                    ),
                    severity="critical",
                )
            )
        if automation_eligible is not True:
            raise _ProviderMutationBlocked(
                RiskBlock(
                    code="account_type_not_eligible_for_automation",
                    message=(
                        "ProjectX classifies this account as non-simulated; "
                        "automatic routing is blocked."
                    ),
                    severity="critical",
                )
            )

        if self.token is None:
            self._require_preflight_fresh()
            return

        lease_name = str(self.token.lease_name or "").strip()
        owner_id = str(self.token.owner_id or "").strip()
        ttl_seconds = float(self.token.lease_ttl_seconds)
        if not lease_name or not owner_id or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            self._raise_lease_lost()

        lease = (
            self.db.query(BotRuntimeLease)
            .filter(BotRuntimeLease.lease_name == lease_name)
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
        if lease is None or str(lease.owner_id) != owner_id:
            self._raise_lease_lost()
        if self._locked_lease is None and _as_utc(lease.expires_at) <= observed_at:
            self._raise_lease_lost()
        self._locked_lease = lease

        # Renewal is part of this still-uncommitted fenced transaction. A rival
        # owner cannot take over while provider I/O is in progress because its
        # lease update must wait for this row lock. A crash rolls the renewal
        # back, preserving ordinary expiry/takeover semantics.
        assert self._locked_lease is not None
        self._locked_lease.heartbeat_at = observed_at
        self._locked_lease.expires_at = observed_at + timedelta(seconds=ttl_seconds)
        self.db.flush()
        self._require_worker_mutation_allowed()
        self._require_preflight_fresh()

    def _require_preflight_fresh(self) -> None:
        if self.preflight_deadline is not None and monotonic() > self.preflight_deadline:
            raise _ProviderMutationBlocked(
                RiskBlock(
                    code="live_preflight_unavailable",
                    message="Provider reconciliation expired while waiting for execution locks; routing was blocked.",
                    severity="critical",
                )
            )

    def _require_worker_mutation_allowed(self) -> None:
        if self.token is not None and self.token.mutation_allowed is not None:
            if self.token.mutation_allowed() is not True:
                self._raise_lease_lost()

    @staticmethod
    def _raise_lease_lost() -> None:
        raise _ProviderMutationBlocked(
            RiskBlock(
                code="worker_lease_lost",
                message=(
                    "The recurring worker no longer owns an unexpired execution lease; "
                    "the provider mutation was not attempted."
                ),
                severity="critical",
            )
        )


def _shared_broker_account_block(
    db: Session, *, user_id: str, account_id: int
) -> RiskBlock | None:
    """Do not route an account whose execution state spans app identities.

    Locks and audit rows are scoped to an app identity. Fail closed before
    routing rather than claiming that separate tenant locks serialize the
    same physical account. Keep orphaned active/ambiguous state as a blocker
    even after a duplicate Account row is removed.
    """
    other_account = (
        db.query(Account.id)
        .filter(Account.provider == "projectx")
        .filter(Account.external_id == str(account_id))
        .filter(Account.user_id != user_id)
        .first()
    )
    other_run = (
        db.query(BotRun.id)
        .filter(BotRun.account_id == int(account_id))
        .filter(BotRun.user_id != user_id)
        .filter(BotRun.status == "running")
        .filter(BotRun.dry_run.is_(False))
        .first()
    )
    recent_cutoff = datetime.now(timezone.utc) - _LIVE_SUBMISSION_SETTLEMENT_WINDOW
    other_attempt = (
        db.query(BotOrderAttempt.id)
        .filter(BotOrderAttempt.account_id == int(account_id))
        .filter(BotOrderAttempt.user_id != user_id)
        .filter(BotOrderAttempt.execution_mode == "live")
        .filter(
            or_(
                BotOrderAttempt.status.in_(["pending", "submission_unknown"]),
                (
                    (BotOrderAttempt.status == "submitted")
                    & or_(
                        BotOrderAttempt.created_at >= recent_cutoff,
                        BotOrderAttempt.updated_at >= recent_cutoff,
                    )
                ),
            )
        )
        .first()
    )
    if other_account is None and other_run is None and other_attempt is None:
        return None
    return RiskBlock(
        code="shared_broker_account_ownership",
        message="This broker account has shared or unresolved app ownership; automatic routing is blocked until ownership is resolved.",
        severity="critical",
    )


def _require_owned_account(
    db: Session,
    *,
    user_id: str,
    account_id: int,
    lock_for_update: bool = False,
    refresh_from_database: bool = False,
) -> Account:
    account = get_projectx_account_row(
        db,
        account_id,
        user_id=user_id,
        lock_for_update=lock_for_update,
    )
    if account is None:
        raise LookupError("account_not_found")
    if refresh_from_database:
        db.refresh(account, with_for_update=lock_for_update)
    return account


def _latest_account_emergency_action(
    db: Session,
    *,
    user_id: str,
    account_id: int,
    lock_for_update: bool = False,
) -> AccountEmergencyAction | None:
    query = (
        db.query(AccountEmergencyAction)
        .filter(AccountEmergencyAction.user_id == user_id)
        .filter(AccountEmergencyAction.account_id == int(account_id))
        .order_by(AccountEmergencyAction.id.desc())
    )
    if lock_for_update:
        query = query.populate_existing().with_for_update()
    return query.first()


def _require_account_emergency_latch_clear(
    db: Session,
    *,
    user_id: str,
    account_id: int,
) -> None:
    action = _latest_account_emergency_action(
        db,
        user_id=user_id,
        account_id=account_id,
        lock_for_update=True,
    )
    if action is not None and str(action.status) in {"pending", "unconfirmed"}:
        raise AccountEmergencyLatchActiveError(
            action_id=int(action.id),
            status=str(action.status),
        )


def _require_projectx_trade_data_source(account: Account) -> None:
    if account.trade_data_source != TRADE_DATA_SOURCE_PROJECTX:
        raise ValueError("csv_import_accounts_cannot_run_bots")


def _create_risk_event(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    run: BotRun | None,
    block: RiskBlock,
    correlation_id: str | None = None,
    decision: BotDecision | None = None,
    order_attempt: BotOrderAttempt | None = None,
) -> BotRiskEvent:
    raw_payload: dict[str, Any] = {**block.__dict__, "correlation_id": correlation_id}
    if decision is not None:
        raw_payload["signal_decision_id"] = int(decision.id)
        raw_payload["effective_quantity"] = _finite_optional_float(decision.quantity)
        if isinstance(decision.raw_payload, dict):
            for key in (
                "planned_order_size",
                "authoritative_provider_position_qty",
                "authoritative_target_delta",
                "authoritative_required_side",
                "target_position_qty",
                "depth_recheck",
            ):
                if key in decision.raw_payload:
                    raw_payload[key] = decision.raw_payload[key]
    if order_attempt is not None:
        raw_payload["order_attempt_id"] = int(order_attempt.id)
        raw_payload["order_attempt_side"] = str(order_attempt.side)
    row = BotRiskEvent(
        user_id=user_id,
        bot_config_id=int(config.id),
        bot_run_id=int(run.id) if run is not None and run.id is not None else None,
        account_id=int(config.account_id),
        severity=block.severity,
        code=block.code,
        message=block.message,
        raw_payload=raw_payload,
    )
    db.add(row)
    return row


def _create_order_attempt(
    db: Session,
    *,
    user_id: str,
    config: BotConfig,
    run: BotRun | None,
    decision: BotDecision,
    contract_id: str,
    action: str,
    order_size: float,
    execution_mode: str,
    correlation_id: str,
    idempotency_key: str,
) -> BotOrderAttempt:
    request_payload = {
        "accountId": int(config.account_id),
        "contractId": contract_id,
        "type": _ORDER_TYPE_MARKET,
        "side": _SIDE_BY_ACTION[action],
        "size": int(round(float(order_size))),
        "customTag": provider_custom_tag(
            bot_config_id=int(config.id),
            idempotency_key=idempotency_key,
        ),
    }
    if isinstance(decision.raw_payload, dict):
        decision_payload = dict(decision.raw_payload)
        if str(config.strategy_type) == _STRATEGY_SMA_CROSS:
            sma_params = _normalize_strategy_params(
                _STRATEGY_SMA_CROSS,
                config.strategy_params,
            )
            decision_payload.setdefault("strategy_type", _STRATEGY_SMA_CROSS)
            decision_payload.setdefault(
                "protective_stop_ticks",
                int(sma_params["protective_stop_ticks"]),
            )
            decision_payload.setdefault(
                "take_profit_ticks",
                int(sma_params["take_profit_ticks"]),
            )
        strategy_order_plan = {
            key: decision_payload[key]
            for key in [
                "strategy_type",
                "signal_category",
                "signal_candle_pattern",
                "trigger_level",
                "entry_price",
                "stop_loss",
                "partial_take_profit",
                "take_profit",
                "take_profit_mode",
                "final_take_profit",
                "middle_band",
                "upper_band",
                "lower_band",
                "session_vwap",
                "risk",
                "reward_r_multiple",
                "trailing_stop",
                "trail_stop",
                "trail_amount",
                "exit_channel_price",
                "atr",
                "atr_percent",
                "current_position_qty",
                "target_position_qty",
                "effective_order_size",
                "exit_on_opposite_candle",
                "exit_deadline",
                "protective_stop_ticks",
                "take_profit_ticks",
                "exit_mode",
                "fixed_bracket_session",
            ]
            if key in decision_payload
        }
        if strategy_order_plan:
            request_payload["strategyOrderPlan"] = strategy_order_plan
        request_payload.update(
            _strategy_bracket_payloads(
                db,
                contract_id=contract_id,
                symbol=decision.symbol or config.symbol,
                action=action,
                entry_price=float(decision.price) if decision.price is not None else None,
                decision_payload=decision_payload,
            )
        )
    from .topbot_mathematical import selected
    if (execution_mode == "live" and str(config.strategy_type) == "topbot_adaptive"
            and selected(config.strategy_params)):
        from .topbot_time_exit import exit_plan
        request_payload["timeExit"] = exit_plan(decision_at=(
            _as_utc(decision.candle_timestamp) + timedelta(minutes=5) if decision.candle_timestamp else None))
    from .topbot_strategy import selected as dom_selected
    if execution_mode == "live" and str(config.strategy_type) == "topbot_adaptive" and dom_selected(config.strategy_params):
        from .topbot_runner import runner_plan
        request_payload["timeExit"] = runner_plan(exit_mode=(decision.raw_payload or {}).get("exit_mode", "trailing"),
                                                  params=config.strategy_params, config=config)
        from .topbot_evidence import binding
        payload = decision.raw_payload or {}
        request_payload["entryEvidence"] = {"implementation": binding(),
            "decision_id": decision.id, "decision_at": _as_utc(decision.created_at).isoformat() if decision.created_at else None,
            "signal": payload.get("depth_entry"), "recheck": payload.get("depth_recheck")}
        from .topbot_study import entry_snapshot
        request_payload["strategySnapshot"] = entry_snapshot(config, account=int(config.account_id),
            contract=contract_id, side=action, quantity=order_size, plan=request_payload["timeExit"])
        stop_points = request_payload["timeExit"]["runner"]["initial_stop_points"]
        request_payload["strategySnapshot"].update(initial_risk_points=stop_points, initial_risk_usd=stop_points*2*order_size)
    row = BotOrderAttempt(
        user_id=user_id,
        bot_config_id=int(config.id),
        bot_run_id=int(run.id) if run is not None and run.id is not None else None,
        bot_decision_id=int(decision.id),
        account_id=int(config.account_id),
        contract_id=contract_id,
        execution_mode=execution_mode,
        correlation_id=correlation_id,
        idempotency_key=idempotency_key,
        side=action,
        order_type="market",
        size=float(order_size),
        status="pending",
        raw_request=request_payload,
    )
    db.add(row)
    return row


def _submit_order_attempt(*, client: ProjectXClient, order_attempt: BotOrderAttempt,
                          approval: practice_accounts.PracticeApproval | None, decision=None) -> None:
    from .practice_session import permits_run
    from .projectx_client import OrderWindowClosed
    from .topbot_audit import EntrySignalExpired, client_for
    request_payload = order_attempt.raw_request or {}
    def permitted():
        return (approval is not None and order_attempt.account_id == request_payload.get("accountId")
                and (approval.config_id is None or approval.config_id == order_attempt.bot_config_id)
                and (approval.config_id is None or permits_run(approval.config_id, order_attempt.bot_run_id))
                and approval.current(order_attempt.user_id, order_attempt.account_id))

    if not permitted():
        raise _ProviderMutationBlocked(_practice_entry_block())
    submission_options = {}
    if isinstance(request_payload.get("timeExit", {}).get("runner"), dict):
        from .topbot_depth import feed
        from .topbot_strategy import entry_recheck_failures, normalize_params
        evidence = dict(request_payload.get("entryEvidence") or {})
        if decision is not None:
            evidence["recheck"] = (decision.raw_payload or {}).get("depth_recheck")
        from . import topbot_reclaim as reclaim
        rules = request_payload["strategySnapshot"]["rules"]["entry"]

        def current_depth():
            if reclaim.selected(rules):
                return reclaim.snapshot(order_attempt.user_id, order_attempt.account_id, order_attempt.contract_id)
            return feed.snapshot(order_attempt.user_id, order_attempt.contract_id)

        try:
            evidence["pre_submit"] = current_depth()
        except Exception as exc:
            evidence["pre_submit"] = {"ready": False, "error_type": type(exc).__name__}
        request_payload = {**request_payload, "entryEvidence": evidence}
        order_attempt.raw_request = request_payload
        submission_options["submit_before"] = _as_utc(datetime.fromisoformat(request_payload["timeExit"]["deadline"]))
        if reclaim.selected(rules):
            # ProjectX checks this even after authentication and on a permitted retry.
            # The detector admits the exact boundary, while submit_before is exclusive.
            plan = request_payload["timeExit"]
            prepared = _as_utc(datetime.fromisoformat(plan["prepared_at"]))
            reviewed = _as_utc(datetime.fromisoformat(plan.get("reviewed_entry_cutoff", plan["deadline"])))
            cutoff = reclaim.session_cutoff(prepared, reviewed_until=reviewed)
            submission_options["submit_before"] = min(
                submission_options["submit_before"],
                cutoff - timedelta(seconds=reclaim.LAST_ENTRY_BUFFER) + timedelta(microseconds=1),
            )

        def check_at_dispatch():
            params = normalize_params(rules)
            depth = current_depth()
            signal_episode = evidence["signal"]["episode_at"]
            failures = entry_recheck_failures(depth, signal_episode, order_attempt.side, params,
                                             confirm_entry_strength=True)
            if "entry_imbalance_threshold" in params or reclaim.selected(params):
                # Bind the two researched readings to the submitted plan. The fresh
                # dispatch read above also catches a weakening book during the audit write.
                for stage in ("signal", "pre_submit"):
                    failed = entry_recheck_failures(evidence[stage], signal_episode, order_attempt.side,
                                                    params, confirm_entry_strength=True)
                    failures.extend(f"{stage}_{failure}" for failure in failed)
            if datetime.now(timezone.utc) >= submission_options["submit_before"]:
                failures.append("outside_session")
            if not permitted():
                failures.append("practice_approval_required")
            check = {key: depth.get(key) for key in ("checked_at", "observed_at", "ready", "episode_at",
                                                      "imbalance", "persistence_seconds", "bid", "ask")}
            ref = depth.get("evidence") or {}
            return {**check, "signal_episode_at": signal_episode, "failed_checks": failures,
                    "capture_id": ref.get("capture_id"), "event_index": ref.get("event_index")}

        client = client_for(client, order_attempt, entry_check=check_at_dispatch,
                            reason="Confirmed DOM entry", entry_evidence=evidence,
                            strategy_snapshot=request_payload.get("strategySnapshot"))
    started = perf_counter()
    diagnostic_context = {
        key: getattr(order_attempt, attribute, None) for key, attribute in (
            ("user_id", "user_id"),
            ("order_attempt_id", "id"), ("bot_config_id", "bot_config_id"),
            ("bot_run_id", "bot_run_id"), ("account_id", "account_id"),
            ("correlation_id", "correlation_id"), ("contract_id", "contract_id"),
            ("execution_mode", "execution_mode"), ("quantity", "size"), ("action", "side"),
        )
    }
    diagnostic_event(logger, "bot_order_submission_started", **diagnostic_context)
    try:
        response = client.place_order(
            account_id=int(request_payload["accountId"]),
            contract_id=str(request_payload["contractId"]),
            order_type=int(request_payload["type"]),
            side=int(request_payload["side"]),
            size=int(request_payload["size"]),
            custom_tag=str(request_payload.get("customTag")) if request_payload.get("customTag") else None,
            stop_loss_bracket=request_payload.get("stopLossBracket"),
            take_profit_bracket=request_payload.get("takeProfitBracket"),
            **submission_options,
        )
        provider_order_id = _normalized_optional_text(response.get("order_id"))
        if provider_order_id is None:
            order_attempt.status = "submission_unknown"
            order_attempt.rejection_reason = (
                "ProjectX returned without a provider order ID; submission outcome requires reconciliation."
            )
            order_attempt.raw_response = response.get("raw_payload")
            return
        order_attempt.status = "submitted"
        order_attempt.provider_order_id = provider_order_id
        order_attempt.rejection_reason = None
        order_attempt.raw_response = response.get("raw_payload")
    except (EntrySignalExpired, OrderWindowClosed) as exc:
        order_attempt.status = "blocked"
        if isinstance(exc, EntrySignalExpired) and "practice_approval_required" in client.last_entry_check["failed_checks"]:
            raise _ProviderMutationBlocked(_practice_entry_block()) from exc
        if isinstance(exc, OrderWindowClosed) or "outside_session" in client.last_entry_check["failed_checks"]:
            raise _ProviderMutationBlocked(RiskBlock(code="outside_session",
                message="TopBot's entry window closed before broker dispatch.")) from exc
        raise _ProviderMutationBlocked(RiskBlock(code="dom_signal_expired",
            message=f"Depth signal expired before broker dispatch: {exc}.")) from exc
    except Exception as exc:
        safe_error = sanitize_error(exc)
        diagnostic_context.update(error_type=type(exc).__name__,
                                  reason_code=getattr(exc, "reason_code", None),
                                  status_code=getattr(exc, "status_code", None),
                                  error_frames=error_frames(exc))
        submission_outcome_unknown = (
            # An adapter bug or malformed successful response can happen after
            # the broker accepted the order. Only the typed provider adapter
            # can establish that an exception is a definite rejection.
            not isinstance(exc, ProjectXClientError)
            or bool(getattr(exc, "submission_outcome_unknown", False))
        )
        order_attempt.status = "submission_unknown" if submission_outcome_unknown else "error"
        order_attempt.rejection_reason = (
            f"Submission outcome is unknown and requires reconciliation: {safe_error}"
            if submission_outcome_unknown
            else safe_error
        )
        order_attempt.raw_response = {"error": safe_error, "error_type": type(exc).__name__}
        if isinstance(exc, ProjectXClientError) and not submission_outcome_unknown:
            order_attempt.raw_response["reason_code"] = exc.reason_code
    finally:
        if isinstance(request_payload.get("timeExit", {}).get("runner"), dict) and client.last_entry_check:
            order_attempt.raw_request = {**order_attempt.raw_request,
                                         "entryEvidence": {**evidence, "dispatch": client.last_entry_check}}
        if isinstance(request_payload.get("timeExit", {}).get("runner"), dict) and getattr(client, "last_call", None):
            order_attempt.raw_request = {**(order_attempt.raw_request or {}), "submissionTiming": dict(client.last_call)}
        diagnostic_event(logger, "bot_order_submission_finished", **diagnostic_context,
                         level=logging.WARNING if order_attempt.status in {"submission_unknown", "error"} else logging.INFO,
                         order_status=order_attempt.status,
                         provider_order_id=order_attempt.provider_order_id,
                         duration_ms=round((perf_counter() - started) * 1000, 3),
                         persistence="pending_commit")


def _execute_verified_reduce_only_flatten(
    *, client: ProjectXClient, account_id: int, contract_id: str,
    authority: bot_exposure.CloseAuthority | None,
    verify_partial: Callable[[float], None] | None = None,
    order_attempt: BotOrderAttempt | _BrokerActionAuditAttempt,
    before_provider_mutation: Callable[[], None] | None = None,
) -> RiskBlock | None:
    """Close with protection intact; cancel residual orders only after verified flat.

    Never retry an ambiguous mutation in this call. Broker readback determines
    success even after a timeout. A failed close leaves working stops untouched.
    """
    audit: dict[str, Any] = {"broker_action": "close_contract_then_cancel_orders",
        "account_id": int(account_id), "contract_id": str(contract_id),
        "cancelled_order_ids": [], "cancel_errors": []}
    order_attempt.raw_response = audit

    def unresolved(code: str, message: str) -> RiskBlock:
        order_attempt.status = "submission_unknown"
        order_attempt.rejection_reason = message
        order_attempt.raw_response = dict(audit)
        return RiskBlock(code=code, message=message, severity="critical")

    def fence() -> None:
        order_attempt.raw_response = dict(audit)
        if before_provider_mutation is not None:
            before_provider_mutation()

    def exposure():
        rows = client.search_open_positions(account_id=int(account_id))
        return rows, _provider_contract_position_qty(rows, account_id=int(account_id), contract_id=contract_id)

    def quantity():
        rows, amount = exposure()
        if not amount and bot_exposure.identity(rows, account_id, contract_id):
            raise ValueError("Ambiguous zero balance during close verification.")
        return amount

    def working() -> list[dict]:
        rows = client.search_open_orders(account_id=int(account_id))
        if any(not isinstance(row, dict) or row.get("account_id") != int(account_id) for row in rows):
            raise ValueError("Invalid account-scoped working orders during flatten.")
        return [r for r in rows if str(r.get("contract_id") or "") == str(contract_id)]

    try:
        # Validate the read before any mutation, without removing protection.
        if authority is None or (authority.account_id, authority.contract_id) != (account_id, contract_id):
            raise ValueError("Missing authorization for this delivery.")
        audit["authorized_position"] = authority.position
        audit["authorized_quantity"] = authority.quantity
        audit["entry_order_id"] = authority.entry_order_id
        children = {str(r["order_id"]) for r in working() if authority.owns_child(r)}
        rows, before = exposure()
        if not authority.matches(rows, before):
            raise ValueError("Position identity, direction or size changed before close.")
        if before and before != authority.quantity:
            if verify_partial is None:
                raise ValueError("Unverified partial fill before close.")
            verify_partial(before)
            rows, latest = exposure()
            if not authority.matches(rows, latest) or latest not in (0, before):
                raise ValueError("Exposure changed during fill verification.")
            before = latest
    except Exception as exc:
        audit["preflight_error"] = sanitize_error(exc, max_length=180)
        return unresolved("position_reconciliation_unavailable", "Unable to verify exposure before flatten.")
    audit["position_before_close"] = before
    if abs(before) > 1e-9:
        fence()
        try:
            audit["close_response"] = client.close_position(
                account_id=int(account_id), contract_id=str(contract_id)).get("raw_payload")
        except Exception as exc:
            audit["close_error"] = sanitize_error(exc, max_length=180)
        try:
            after = quantity()
        except Exception as exc:
            audit["position_verification_error"] = sanitize_error(exc, max_length=180)
            after = None
        audit["position_after_close"] = after
        if after is None or abs(after) > 1e-9:
            return unresolved("broker_flatten_unconfirmed",
                              "Close is unconfirmed; existing protective orders have been preserved.")
        audit["close_reconciled_after_error"] = "close_error" in audit
    else:
        audit["reconciled_noop"] = True
    try:
        remaining = working()
    except Exception as exc:
        audit["order_verification_error"] = sanitize_error(exc, max_length=180)
        return unresolved("working_order_reconciliation_unavailable", "Flat position observed; residual orders are unverified.")
    for row in remaining:
        if str(row.get("order_id")) not in children or not authority.owns_child(row):
            continue
        try:
            current = [r for r in working() if r.get("order_id") == row["order_id"]]
            if not current:
                continue
            if len(current) != 1 or not authority.owns_child(current[0]) or quantity():
                raise ValueError("Position or order ownership changed during cleanup.")
        except Exception as exc:
            audit["cleanup_error"] = sanitize_error(exc, max_length=180)
            return unresolved("broker_flatten_unconfirmed", "Residual order ownership or flatness is unconfirmed.")
        fence()
        try:
            response = client.cancel_order(account_id=int(account_id), order_id=row.get("order_id"))
            audit["cancelled_order_ids"].append(str(row.get("order_id")))
            audit.setdefault("cancel_responses", []).append(response.get("raw_payload"))
        except Exception as exc:
            audit["cancel_errors"].append({"order_id": str(row.get("order_id")), "error": sanitize_error(exc, max_length=180)})
    try:
        remaining = working()
        after = quantity()  # Detect a fill racing with residual-order cleanup.
    except Exception as exc:
        audit["final_verification_error"] = sanitize_error(exc, max_length=180)
        return unresolved("broker_flatten_unconfirmed", "Final position and working orders could not be verified.")
    audit["position_after_close"] = after
    audit["remaining_order_ids"] = [str(r.get("order_id")) for r in remaining]
    if abs(after) > 1e-9:
        return unresolved("broker_flatten_unconfirmed", "Exposure changed during cleanup; operator reconciliation required.")
    if remaining:
        return unresolved("working_order_cancellation_unconfirmed", "Position is flat but residual order cancellation is unconfirmed.")
    order_attempt.status = "submitted"
    order_attempt.rejection_reason = None
    order_attempt.raw_response = dict(audit)
    request = dict(order_attempt.raw_request or {})
    request.update(providerAction="reconciled_flat_noop" if abs(before) <= 1e-9 else "Position/closeContract", verifiedFlat=True)
    order_attempt.raw_request = request
    return None


def _execute_verified_account_flatten(
    *,
    client: ProjectXClient,
    account_id: int,
    order_attempt: _BrokerActionAuditAttempt,
    progress_heartbeat: Callable[[], None] | None = None,
) -> RiskBlock | None:
    """Close each exposed delivery once with protection intact, then clean up.

    ProjectX closes by account and contract. An acknowledgement does not prove
    flatness, bracket removal, or cancellation. Never cancel against an open
    delivery, including a position that appeared during cleanup.
    """
    audit = order_attempt.raw_response = {
        "broker_action": "close_then_reconcile_by_delivery", "scope": "entire_account",
        "account_id": account_id, "cancelled_order_ids": [], "cancel_errors": [],
        "close_contract_ids": [], "close_errors": [],
        "close_attempts": list(order_attempt.raw_request.get("priorCloseAttempts", [])),
        "cancel_attempts": list(order_attempt.raw_request.get("priorCancelAttempts", [])),
        "phase": "initial_read",
    }

    def unresolved(code, message):
        order_attempt.status = "submission_unknown"
        order_attempt.rejection_reason = message
        return RiskBlock(code=code, message=message, severity="critical")

    def checkpoint():
        if progress_heartbeat:
            progress_heartbeat()

    def read(callback):
        checkpoint()
        try:
            return callback(account_id=account_id)
        finally:
            checkpoint()

    def snapshot():
        audit["state_verified"] = False
        orders = _validated_account_open_orders(read(client.search_open_orders), account_id=account_id)
        positions = _provider_account_position_quantities(read(client.search_open_positions), account_id=account_id)
        current = {str(r["order_id"]): r for r in orders}
        if len(current) != len(orders):
            raise ValueError("Duplicate broker order identity.")
        classes = {}
        protected = {}
        for key, order in current.items():
            contract = order["contract_id"]
            quantity = positions.get(contract, 0)
            size = _finite_optional_float(order.get("signed_size"))
            raw = order.get("raw_payload") or {}
            linked = bool(order.get("parent_order_id") or raw.get("linkedOrderId") or raw.get("ocoId"))
            role = "linked" if linked else "unknown"
            if size and not linked and (not quantity or size * quantity > 0):
                role = "increasing"
            if size and size * quantity < 0 and order.get("order_type") == 4 and order.get("status") == 1:
                filled = _finite_optional_float(raw.get("fillVolume", 0))
                price = _finite_optional_float(raw.get("stopPrice"))
                if (filled is not None and 0 <= filled < abs(size) and price and price > 0
                        and order.get("side") == (1 if quantity > 0 else 0)):
                    role = "protective"
                    protected[contract] = protected.get(contract, 0) + abs(size) - filled
            classes[key] = dict(contract_id=contract, role=role, linked=linked)
        audit.update(remaining_order_ids=list(current), positions_after_close=positions,
                     orders=classes, state_verified=True,
                     protection_unverified=[c for c, q in positions.items() if protected.get(c) != abs(q)])
        return current, positions

    def mutate(kind, key):
        # Commit the exact dispatch intent under this lease before the call.
        # A reclaimed request can reconcile it, never send it a second time.
        audit["phase"] = kind
        audit[kind + "_attempts"].append(key)
        checkpoint()
        try:
            if kind == "close":
                client.close_position(account_id=account_id, contract_id=key)
                audit["close_contract_ids"].append(key)
            else:
                client.cancel_order(account_id=account_id, order_id=key)
                audit["cancelled_order_ids"].append(key)
        except Exception as exc:
            audit[kind + "_errors"].append({"id": key, "error": sanitize_error(exc, max_length=180)})
        audit["state_verified"] = False
        checkpoint()
        return snapshot()

    try:
        orders, positions = snapshot()
        audit.update(initial_order_ids=list(orders), positions_before_close=positions,
                     initial_orders=audit["orders"], initial_protection_unverified=audit["protection_unverified"])
        for contract in sorted(positions):
            if contract in positions and contract not in audit["close_attempts"]:
                orders, positions = mutate("close", contract)
        # Limit cleanup to one observed set. Each readback supersedes that
        # snapshot, including native sibling cancellation and racing fills.
        for key, original in list(orders.items()):
            current = orders.get(key)
            if (current is None or key in audit["cancel_attempts"]
                    or current["contract_id"] != original["contract_id"]
                    or current["contract_id"] in positions):
                continue
            if positions and audit["orders"][key]["role"] != "increasing":
                continue
            orders, positions = mutate("cancel", key)
        audit["phase"] = "final_verification"
        orders, positions = snapshot()
    except (_AccountEmergencyActionOwnershipLost, SQLAlchemyError):
        raise
    except Exception as exc:
        audit.update(state_verified=False, reconciliation_error=sanitize_error(exc, max_length=180))
        return unresolved("broker_account_flatten_unconfirmed",
                          "Broker state unknown. Verify exposure and protection directly with ProjectX.")

    audit["reconciled_after_mutation_error"] = bool(
        (audit["cancel_errors"] or audit["close_errors"]) and not positions and not orders)
    if positions or orders:
        message = f"Unresolved exposure on {len(positions)} deliveries and {len(orders)} working orders."
        if audit["protection_unverified"]:
            message += " Protective coverage unverified. Check ProjectX immediately."
        return unresolved("broker_account_flatten_unconfirmed" if positions
                          else "account_working_order_cancellation_unconfirmed", message)
    audit["reconciled_noop"] = not audit["initial_order_ids"] and not audit["positions_before_close"]
    order_attempt.status = "submitted"
    order_attempt.raw_request = dict(order_attempt.raw_request, providerAction="account_wide_emergency_flatten",
                                     verifiedAccountFlat=True)
    return None


def _validated_account_open_orders(
    rows: Iterable[dict[str, Any]],
    *,
    account_id: int,
) -> list[dict[str, Any]]:
    validated: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or int(row.get("account_id", -1)) != int(account_id):
            raise ProjectXClientError("ProjectX returned a working order for the wrong account.")
        if not _normalized_optional_text(row.get("order_id")) or not _normalized_optional_text(row.get("contract_id")):
            raise ProjectXClientError("ProjectX returned a working order without an order or delivery ID.")
        validated.append(row)
    return validated


def _provider_account_position_quantities(
    positions: Iterable[dict[str, Any]],
    *,
    account_id: int,
) -> dict[str, float]:
    totals: dict[str, float] = {}
    for row in positions:
        if not isinstance(row, dict) or int(row.get("account_id", -1)) != int(account_id):
            raise ProjectXClientError("ProjectX returned a position for the wrong account.")
        contract_id = _normalized_optional_text(row.get("contract_id"))
        size = _finite_optional_float(row.get("signed_size"))
        if not contract_id or not size or not size.is_integer() or contract_id in totals:
            raise ProjectXClientError("ProjectX returned an invalid account position.")
        totals[contract_id] = totals.get(contract_id, 0.0) + size
    if any(not math.isfinite(size) for size in totals.values()):
        raise ProjectXClientError("ProjectX account position total is not finite.")
    return {
        contract_id: size
        for contract_id, size in totals.items()
        if abs(size) > 1e-9
    }


def _provider_contract_position_qty(
    positions: Iterable[dict[str, Any]],
    *,
    account_id: int,
    contract_id: str,
) -> float:
    total = 0.0
    for row in positions:
        if not isinstance(row, dict) or int(row.get("account_id", -1)) != int(account_id):
            raise ProjectXClientError("ProjectX returned a position for the wrong account.")
        if str(row.get("contract_id") or "") != str(contract_id):
            continue
        size = _finite_optional_float(row.get("signed_size"))
        if size is None:
            raise ProjectXClientError("ProjectX returned an invalid signed open-position size.")
        total += size
    if not math.isfinite(total):
        raise ProjectXClientError("ProjectX open-position total is not finite.")
    return total


def _load_or_resolve_instrument_spec(
    db: Session,
    *,
    client: ProjectXClient,
    contract_id: str,
    symbol: str | None,
) -> InstrumentSpec | None:
    joined_existing_transaction = db.in_transaction()
    specs = load_instrument_specs(db)
    for candidate in _unique_text_values(
        [normalize_symbol_key(symbol), normalize_symbol_key(contract_id), symbol, contract_id]
    ):
        spec = specs.get(candidate)
        if spec is not None:
            if not joined_existing_transaction and db.in_transaction():
                db.rollback()
            return spec

    if not joined_existing_transaction and db.in_transaction():
        db.rollback()

    search_contracts = getattr(client, "search_contracts", None)
    if not callable(search_contracts):
        return None

    resolved: dict[str, Any] | None = None
    try:
        for candidate in _unique_text_values([contract_id, symbol]):
            rows = search_contracts(search_text=candidate, live=False)
            exact = next(
                (
                    row
                    for row in rows
                    if isinstance(row, dict) and str(row.get("id") or "") == str(contract_id)
                ),
                None,
            )
            resolved = exact or _pick_market_contract(rows, root=normalize_symbol_key(contract_id) or normalize_symbol_key(symbol))
            if resolved is not None:
                break
    except (ProjectXClientError, AttributeError, TypeError):
        return None
    if resolved is None:
        return None

    tick_size = _finite_optional_float(resolved.get("tick_size"))
    tick_value = _finite_optional_float(resolved.get("tick_value"))
    symbol_key = normalize_symbol_key(symbol) or normalize_symbol_key(
        _normalized_optional_text(resolved.get("symbol_id"))
    ) or normalize_symbol_key(contract_id)
    if symbol_key is None or tick_size is None or tick_size <= 0 or tick_value is None or tick_value <= 0:
        return None

    spec = InstrumentSpec(symbol=symbol_key, tick_size=tick_size, tick_value=tick_value)
    try:
        with db.begin_nested():
            row = db.query(InstrumentMetadata).filter(InstrumentMetadata.symbol == symbol_key).one_or_none()
            if row is None:
                db.add(
                    InstrumentMetadata(
                        symbol=symbol_key,
                        tick_size=tick_size,
                        tick_value=tick_value,
                    )
                )
            else:
                row.tick_size = tick_size
                row.tick_value = tick_value
            db.flush()
    except (IntegrityError, SQLAlchemyError):
        # Metadata persistence is an optimization. The resolved in-memory spec
        # remains authoritative for this evaluation; live submission still
        # independently verifies that its bracket payload was constructed.
        if not joined_existing_transaction and db.in_transaction():
            db.rollback()
    else:
        if not joined_existing_transaction and db.in_transaction():
            db.commit()
    return spec


def _planned_take_profit(decision_payload: dict[str, Any]) -> tuple[bool, float | None]:
    for key in ("take_profit", "final_take_profit", "partial_take_profit"):
        if key in decision_payload and decision_payload.get(key) is not None:
            return True, _finite_optional_float(decision_payload.get(key))
    return False, None


def _strategy_protection_block(
    db: Session,
    *,
    config: BotConfig,
    signal: SignalResult,
    contract_id: str,
    symbol: str | None,
    instrument_spec: InstrumentSpec | None = None,
) -> RiskBlock | None:
    payload = signal.raw_payload if isinstance(signal.raw_payload, dict) else {}
    if payload.get("signal_category") == "exit":
        return None

    strategy_type = str(payload.get("strategy_type") or config.strategy_type)
    if str(config.strategy_type) == "topbot_adaptive":
        from .topbot_strategy import CONFIGURED, MESSAGE, selected as dom_selected
        if not CONFIGURED or not dom_selected(config.strategy_params):
            return RiskBlock(code="strategy_not_configured", message=MESSAGE, severity="critical")
        from . import topbot_reclaim as reclaim
        if reclaim.selected(config.strategy_params) and (
                payload.get("strategy_revision") != reclaim.REVISION or not (payload.get("depth_entry") or {}).get("reclaim")
                or payload.get("exit_mode") != "fixed" or payload.get("effective_order_size") != 1):
            return RiskBlock(code="dom_signal_invalid", message="A confirmed one-contract wall reclaim is required.")
        if (payload.get("live_routing_allowed") is not True
                or payload.get("protective_stop_ticks") != config.strategy_params.get("initial_stop_points", 25)*4
                or (payload.get("exit_mode") == "fixed"
                    and payload.get("take_profit_ticks") != config.strategy_params.get("take_profit_points", 25)*4)):
            return RiskBlock(code="dom_signal_invalid", message="The signal must match the configured Orderflow Imbalance bracket.")
        if (not re.fullmatch(r"CON\.F\.US\.MNQ\.[A-Z]\d{2}", contract_id) or instrument_spec is None
                or float(instrument_spec.tick_size) != .25 or float(instrument_spec.tick_value) != .5):
            return RiskBlock(code="dom_instrument_invalid", message="The strategy requires verified MNQ tick metadata.")
    from .topbot_mathematical import selected
    if strategy_type == "topbot_adaptive" and selected(config.strategy_params) and payload.get("live_routing_allowed") is not True:
        return RiskBlock(code="model_validation_required", message="Live routing requires a passed experiment and reviewed model artifact.", severity="critical")
    if strategy_type == _STRATEGY_SMA_CROSS:
        params = _normalize_strategy_params(_STRATEGY_SMA_CROSS, config.strategy_params)
        stop_ticks = params.get("protective_stop_ticks")
        target_ticks = params.get("take_profit_ticks")
        if (
            not isinstance(stop_ticks, int)
            or isinstance(stop_ticks, bool)
            or stop_ticks <= 0
            or not isinstance(target_ticks, int)
            or isinstance(target_ticks, bool)
            or target_ticks <= 0
        ):
            return RiskBlock(
                code="strategy_protection_ticks_invalid",
                message="SMA Cross requires positive whole-tick stop and target distances.",
                severity="critical",
            )
        if instrument_spec is None or instrument_spec.tick_value <= 0:
            return RiskBlock(
                code="instrument_tick_metadata_missing",
                message="Valid instrument tick metadata is required to risk-check protective brackets.",
                severity="critical",
            )
        return None

    raw_stop = payload.get("stop_loss")
    stop_loss = _finite_optional_float(raw_stop)
    target_present, take_profit = _planned_take_profit(payload)
    if stop_loss is None:
        return RiskBlock(
            code="strategy_stop_loss_missing",
            message="This strategy requires a finite protective stop before an entry can be routed.",
            severity="critical",
        )
    if raw_stop is not None and stop_loss is None:
        return RiskBlock(
            code="strategy_stop_loss_invalid",
            message="The strategy supplied an invalid protective stop.",
            severity="critical",
        )
    if target_present and take_profit is None:
        return RiskBlock(
            code="strategy_take_profit_invalid",
            message="The strategy supplied an invalid take-profit target.",
            severity="critical",
        )
    entry_price = _finite_optional_float(signal.price)
    if entry_price is None:
        return RiskBlock(
            code="strategy_entry_price_invalid",
            message="A finite signal price is required to construct protective brackets.",
            severity="critical",
        )
    stop_is_valid = stop_loss < entry_price if signal.action == "BUY" else stop_loss > entry_price
    if not stop_is_valid:
        return RiskBlock(
            code="strategy_stop_geometry_invalid",
            message="The protective stop is on the wrong side of the signal price.",
            severity="critical",
        )
    if take_profit is not None:
        target_is_valid = take_profit > entry_price if signal.action == "BUY" else take_profit < entry_price
        if not target_is_valid:
            return RiskBlock(
                code="strategy_take_profit_geometry_invalid",
                message="The take-profit target is on the wrong side of the signal price.",
                severity="critical",
            )
    tick_size = (
        float(instrument_spec.tick_size)
        if instrument_spec is not None
        else _instrument_tick_size(db, symbol=symbol, contract_id=contract_id)
    )
    if tick_size is None or tick_size <= 0:
        return RiskBlock(
            code="instrument_tick_metadata_missing",
            message="Valid instrument tick metadata is required to construct protective brackets.",
            severity="critical",
        )
    return None


def _order_attempt_protection_block(
    *,
    config: BotConfig,
    order_attempt: BotOrderAttempt,
) -> RiskBlock | None:
    request = order_attempt.raw_request if isinstance(order_attempt.raw_request, dict) else {}
    plan = request.get("strategyOrderPlan") if isinstance(request.get("strategyOrderPlan"), dict) else {}
    if (
        plan.get("execution_classification") == "reduce_only"
        or request.get("executionIntent") == "reduce_only"
    ):
        return None
    stop_bracket = request.get("stopLossBracket")
    if not _valid_bracket_payload(stop_bracket, expected_type=4):
        return RiskBlock(
            code="protective_stop_bracket_missing",
            message="The live order is missing a valid protective stop bracket.",
            severity="critical",
        )
    runner = (request.get("timeExit") or {}).get("runner") or {}
    if runner.get("exit_mode") == "fixed" and (
            stop_bracket != {"ticks": runner.get("initial_stop_points", 25)*4, "type": 4}
            or request.get("takeProfitBracket") != {"ticks": runner.get("take_profit_points", 25)*4, "type": 1}
            or runner.get("initial_stop_points", 25) != (config.strategy_params or {}).get("initial_stop_points", 25)
            or runner.get("take_profit_points", 25) != (config.strategy_params or {}).get("take_profit_points", 25)):
        return RiskBlock(code="fixed_brackets_invalid",
                         message="Fixed exits require the current configured stop and target on the entry order.", severity="critical")
    target_present, _ = _planned_take_profit(plan)
    if target_present and not _valid_bracket_payload(request.get("takeProfitBracket"), expected_type=1):
        return RiskBlock(
            code="take_profit_bracket_missing",
            message="The live order is missing its planned take-profit bracket.",
            severity="critical",
        )
    return None


def _valid_bracket_payload(value: Any, *, expected_type: int) -> bool:
    if not isinstance(value, dict) or value.get("type") != expected_type:
        return False
    ticks = value.get("ticks")
    return isinstance(ticks, int) and not isinstance(ticks, bool) and ticks > 0


def _apply_authoritative_target_to_order_attempt(
    order_attempt: BotOrderAttempt | None,
    *,
    decision: BotDecision | None,
    signal_action: str,
    target_position_qty: float,
    provider_position_qty: float,
    flat_block: RiskBlock | None,
) -> RiskBlock | None:
    if not math.isfinite(target_position_qty) or not math.isfinite(provider_position_qty):
        return RiskBlock(
            code="authoritative_target_invalid",
            message="The target or authoritative provider position is not finite.",
            severity="critical",
        )
    epsilon = 1e-9
    delta = target_position_qty - provider_position_qty
    action = "BUY" if delta > 0 else "SELL"

    decision_payload = (
        dict(decision.raw_payload)
        if decision is not None and isinstance(decision.raw_payload, dict)
        else {}
    )
    planned_order_size = _finite_optional_float(decision_payload.get("planned_order_size"))
    if planned_order_size is None:
        planned_order_size = _finite_optional_float(
            decision.quantity
            if decision is not None
            else order_attempt.size if order_attempt is not None else None
        )

    def record_audit(*, effective_order_size: float) -> None:
        audit_fields = {
            "planned_order_size": planned_order_size,
            "authoritative_provider_position_qty": provider_position_qty,
            "authoritative_target_delta": delta,
            "authoritative_required_side": action,
            "effective_order_size": effective_order_size,
            "target_position_qty": target_position_qty,
        }
        if decision is not None:
            payload = dict(decision_payload)
            payload.update(audit_fields)
            decision.raw_payload = payload
            decision.quantity = effective_order_size
        if order_attempt is not None:
            request = dict(order_attempt.raw_request) if isinstance(order_attempt.raw_request, dict) else {}
            plan = request.get("strategyOrderPlan")
            plan = dict(plan) if isinstance(plan, dict) else {}
            plan.update(audit_fields)
            request["strategyOrderPlan"] = plan
            order_attempt.raw_request = request

    if flat_block is not None:
        record_audit(effective_order_size=0.0)
        return flat_block
    if target_position_qty * provider_position_qty < -(epsilon**2):
        record_audit(effective_order_size=0.0)
        return RiskBlock(
            code="atomic_reversal_not_supported",
            message=(
                "A position reversal cannot be routed atomically because provider bracket-child "
                "quantity semantics are not authoritative; flatten first and enter on a later evaluation."
            ),
            severity="critical",
        )

    if abs(delta) <= epsilon:
        record_audit(effective_order_size=0.0)
        return RiskBlock(
            code="authoritative_target_already_reached",
            message="The authoritative provider position already matches the strategy target; no order was sent.",
            severity="critical",
        )
    if action != str(signal_action).strip().upper():
        record_audit(effective_order_size=0.0)
        return RiskBlock(
            code="authoritative_target_direction_conflict",
            message=(
                "Reaching the strategy target from the authoritative provider position would require the "
                "opposite side; routing was blocked."
            ),
            severity="critical",
        )
    size = abs(delta)
    if size > 10_000 or abs(size - round(size)) > epsilon:
        record_audit(effective_order_size=0.0)
        return RiskBlock(
            code="authoritative_target_size_invalid",
            message="The authoritative target delta is not a supported whole-contract quantity.",
            severity="critical",
        )

    record_audit(effective_order_size=size)
    if order_attempt is None:
        return None
    request = dict(order_attempt.raw_request) if isinstance(order_attempt.raw_request, dict) else {}
    request["side"] = _SIDE_BY_ACTION[action]
    request["size"] = int(round(size))
    order_attempt.side = action
    order_attempt.size = size
    order_attempt.raw_request = request
    return None


def _strategy_bracket_payloads(
    db: Session,
    *,
    contract_id: str,
    symbol: str | None,
    action: str,
    entry_price: float | None,
    decision_payload: dict[str, Any],
) -> dict[str, Any]:
    if decision_payload.get("signal_category") == "exit":
        return {}
    direct_stop_ticks = decision_payload.get("protective_stop_ticks")
    direct_target_ticks = decision_payload.get("take_profit_ticks")
    if (
        isinstance(direct_stop_ticks, int)
        and not isinstance(direct_stop_ticks, bool)
        and direct_stop_ticks > 0
    ):
        payload: dict[str, Any] = {
            "stopLossBracket": {"ticks": direct_stop_ticks, "type": 4}
        }
        if (
            isinstance(direct_target_ticks, int)
            and not isinstance(direct_target_ticks, bool)
            and direct_target_ticks > 0
        ):
            payload["takeProfitBracket"] = {
                "ticks": direct_target_ticks,
                "type": 1,
            }
        return payload
    stop_loss = _finite_optional_float(decision_payload.get("stop_loss"))
    _, take_profit = _planned_take_profit(decision_payload)
    if entry_price is None or stop_loss is None:
        return {}

    tick_size = _instrument_tick_size(db, symbol=symbol, contract_id=contract_id)
    if tick_size is None or tick_size <= 0:
        return {}

    stop_ticks = max(1, int(round(abs(float(entry_price) - stop_loss) / tick_size)))
    payload: dict[str, Any] = {"stopLossBracket": {"ticks": stop_ticks, "type": 4}}
    if take_profit is not None:
        take_profit_ticks = max(1, int(round(abs(take_profit - float(entry_price)) / tick_size)))
        payload["takeProfitBracket"] = {"ticks": take_profit_ticks, "type": 1}
    return payload


def _signal_order_size(*, config: BotConfig, signal: SignalResult) -> float:
    if isinstance(signal.raw_payload, dict):
        value = _optional_float(signal.raw_payload.get("effective_order_size"))
        if value is not None and value > 0:
            return value
    return float(config.order_size)


def _signal_current_position_qty(signal: SignalResult) -> float:
    if isinstance(signal.raw_payload, dict):
        value = _optional_float(signal.raw_payload.get("current_position_qty"))
        if value is not None:
            return value
    return 0.0


def _signal_target_position_qty(signal: SignalResult) -> float | None:
    if isinstance(signal.raw_payload, dict):
        return _optional_float(signal.raw_payload.get("target_position_qty"))
    return None


def load_open_position_state(
    db: Session,
    *,
    user_id: str,
    account_id: int,
    contract_id: str,
    symbol: str | None,
) -> OpenPositionState:
    # Futures positions are delivery-contract specific. A same-root fallback can
    # misattribute an open M26 lot to U26 and cause an exit to open the opposite
    # side in the new delivery. Keep `symbol` for API compatibility/audit only.
    del symbol
    rows = (
        db.query(ProjectXTradeEvent)
        .filter(ProjectXTradeEvent.user_id == user_id)
        .filter(ProjectXTradeEvent.account_id == account_id)
        .filter(ProjectXTradeEvent.contract_id == contract_id)
        .filter(_non_voided_trade_event_expr())
        .order_by(ProjectXTradeEvent.trade_timestamp.asc(), ProjectXTradeEvent.id.asc())
        .all()
    )
    return _open_position_state_from_trade_rows(rows)


def _open_position_state_from_trade_rows(rows: list[ProjectXTradeEvent]) -> OpenPositionState:
    epsilon = 1e-9
    lots: list[OpenPositionLot] = []

    for row in rows:
        if _trade_payload_is_voided({"raw_payload": row.raw_payload}):
            continue
        qty = abs(float(row.size) if row.size is not None else 0.0)
        sign = _trade_side_sign(row.side)
        if qty <= epsilon or sign == 0:
            continue

        remaining = sign * qty
        trade_ts = _as_utc(row.trade_timestamp)
        trade_price = float(row.price) if row.price is not None else 0.0

        while abs(remaining) > epsilon and lots and _sign(remaining) != _sign(lots[0].qty):
            lot = lots[0]
            close_qty = min(abs(remaining), abs(lot.qty))
            next_qty = lot.qty - (_sign(lot.qty) * close_qty)
            remaining -= _sign(remaining) * close_qty
            if abs(next_qty) <= epsilon:
                lots.pop(0)
            else:
                lots[0] = OpenPositionLot(qty=next_qty, timestamp=lot.timestamp, price=lot.price)

        if abs(remaining) > epsilon:
            lots.append(OpenPositionLot(qty=remaining, timestamp=trade_ts, price=trade_price))

    if not lots:
        return OpenPositionState(net_qty=0.0, avg_entry_price=None, opened_at=None)

    net_qty = sum(lot.qty for lot in lots)
    if abs(net_qty) <= epsilon:
        return OpenPositionState(net_qty=0.0, avg_entry_price=None, opened_at=None)

    weighted_qty = sum(abs(lot.qty) for lot in lots)
    avg_entry_price = (
        sum(abs(lot.qty) * lot.price for lot in lots) / weighted_qty if weighted_qty > epsilon else None
    )
    opened_at = min(lot.timestamp for lot in lots)
    return OpenPositionState(
        net_qty=net_qty,
        avg_entry_price=avg_entry_price,
        opened_at=opened_at,
    )


def load_latest_bot_entry_plan(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    position_state: OpenPositionState,
) -> dict[str, Any] | None:
    if position_state.side == "flat":
        return None

    opening_side = "BUY" if position_state.side == "long" else "SELL"
    rows = (
        db.query(BotOrderAttempt)
        .filter(BotOrderAttempt.user_id == user_id)
        .filter(BotOrderAttempt.bot_config_id == bot_config_id)
        .filter(BotOrderAttempt.side == opening_side)
        .filter(BotOrderAttempt.status.in_(["dry_run", "submitted"]))
        .order_by(BotOrderAttempt.created_at.desc(), BotOrderAttempt.id.desc())
        .limit(25)
        .all()
    )
    for row in rows:
        if position_state.opened_at is not None and row.created_at is not None:
            if _as_utc(row.created_at) < position_state.opened_at - timedelta(minutes=15):
                continue
        if not isinstance(row.raw_request, dict):
            continue
        plan = row.raw_request.get("strategyOrderPlan")
        if isinstance(plan, dict):
            return plan
    return None


def _instrument_tick_size(db: Session, *, symbol: str | None, contract_id: str | None) -> float | None:
    specs = load_instrument_specs(db)
    candidate_keys = _unique_text_values(
        [
            normalize_symbol_key(symbol),
            normalize_symbol_key(contract_id),
            symbol,
            contract_id,
        ]
    )
    for candidate in candidate_keys:
        spec = specs.get(candidate)
        if spec is not None and float(spec.tick_size) > 0:
            return float(spec.tick_size)
    return None


def _stop_running_bot_runs(
    db: Session,
    *,
    user_id: str,
    bot_config_id: int,
    reason: str,
    now: datetime,
) -> None:
    rows = (
        db.query(BotRun)
        .filter(BotRun.user_id == user_id)
        .filter(BotRun.bot_config_id == bot_config_id)
        .filter(BotRun.status == "running")
        .order_by(BotRun.started_at.desc(), BotRun.id.desc())
        .all()
    )
    for row in rows:
        transition_bot_run(row, "stopped", reason=reason, now=now)


def _execution_contract_id(config: BotConfig, latest_candle: ProjectXMarketCandle | None) -> str:
    if latest_candle is not None:
        contract_id = _normalized_optional_text(latest_candle.contract_id)
        if contract_id is not None:
            return contract_id
    return str(config.contract_id).strip()


def _execution_symbol(config: BotConfig, latest_candle: ProjectXMarketCandle | None) -> str | None:
    if latest_candle is not None:
        symbol = _normalized_optional_text(latest_candle.symbol)
        if symbol is not None:
            return symbol
    return _normalized_optional_text(config.symbol)


def _is_contract_allowed(config: BotConfig, *, contract_id: str, symbol: str | None) -> bool:
    values = _normalize_allowed_contracts(config.allowed_contracts)
    if not values:
        return True

    allowed = set(values)
    # Compare the allowlist only with the instrument that would actually be
    # routed. Including the saved/configured delivery here could let an expired
    # M26 allowlist entry authorize a newly resolved U26 order.
    candidates = _unique_text_values([contract_id, symbol])
    return any(candidate in allowed for candidate in candidates)


def _todays_bot_trade_count(db: Session, *, user_id: str, config: BotConfig) -> int:
    """Legacy compatibility wrapper for the account-wide entry-fill count."""

    return _todays_account_entry_trade_count(
        db,
        user_id=user_id,
        account_id=int(config.account_id),
    )


def _todays_account_entry_trade_count(
    db: Session,
    *,
    user_id: str,
    account_id: int,
) -> int:
    start, end = trading_day_bounds_utc(trading_day_date(datetime.now(timezone.utc)))
    count = (
        db.query(func.count(ProjectXTradeEvent.id))
        .filter(ProjectXTradeEvent.user_id == user_id)
        .filter(ProjectXTradeEvent.account_id == int(account_id))
        .filter(ProjectXTradeEvent.trade_timestamp >= start)
        .filter(ProjectXTradeEvent.trade_timestamp <= end)
        # ProjectX closing executions carry realized P&L; an absent P&L marks
        # an exposure-increasing entry fill.  Order attempts are deliberately
        # not counted because rejected/dry-run/exiting orders are not entries.
        .filter(ProjectXTradeEvent.pnl.is_(None))
        .filter(_non_voided_trade_event_expr())
        .scalar()
    )
    return int(count or 0)


def _todays_account_net_pnl(db: Session, *, user_id: str, account_id: int) -> float:
    start, end = trading_day_bounds_utc(trading_day_date(datetime.now(timezone.utc)))
    rows = (
        db.query(ProjectXTradeEvent)
        .filter(ProjectXTradeEvent.user_id == user_id)
        .filter(ProjectXTradeEvent.account_id == account_id)
        .filter(ProjectXTradeEvent.trade_timestamp >= start)
        .filter(ProjectXTradeEvent.trade_timestamp <= end)
        .filter(ProjectXTradeEvent.pnl.isnot(None))
        .filter(_non_voided_trade_event_expr())
        .all()
    )
    totals: list[float] = []
    for row in rows:
        pnl = float(row.pnl)
        effective_fee = effective_topstep_trade_fee(
            trade_timestamp=_as_utc(row.trade_timestamp),
            pnl=pnl,
            fees=float(row.fees) if row.fees is not None else 0.0,
            symbol=row.symbol,
            contract_id=row.contract_id,
            size=float(row.size) if row.size is not None else None,
            raw_fee_is_per_side=str(row.fee_scope or "per_side") != "round_turn",
            commissions=float(row.commissions) if row.commissions is not None else None,
        )
        totals.append(pnl - effective_fee)
    return float(math.fsum(totals))


def _delayed_orb_session_loss_block(db: Session, *, user_id: str, config: BotConfig) -> RiskBlock | None:
    if str(config.strategy_type) != _STRATEGY_DELAYED_ORB_CONFIRMATION:
        return None

    params = _normalize_strategy_params(config.strategy_type, config.strategy_params)
    stop_after_losses = int(params.get("stop_after_losses_per_session") or 0)
    if stop_after_losses <= 0:
        return None

    session_start, session_end = _session_window_utc_for_reference(
        datetime.now(timezone.utc),
        start_text=str(config.trading_start_time),
        end_text=str(config.trading_end_time),
    )
    contract_candidates = _unique_text_values([config.contract_id])
    symbol_candidates = _unique_text_values([config.symbol, normalize_symbol_key(config.symbol), normalize_symbol_key(config.contract_id)])
    filters = []
    if contract_candidates:
        filters.append(PositionLifecycle.contract_id.in_(contract_candidates))
    if symbol_candidates:
        filters.append(PositionLifecycle.symbol.in_(symbol_candidates))
    if not filters:
        return None

    losses = (
        db.query(func.count(PositionLifecycle.id))
        .filter(PositionLifecycle.user_id == user_id)
        .filter(PositionLifecycle.account_id == int(config.account_id))
        .filter(PositionLifecycle.closed_at >= session_start)
        .filter(PositionLifecycle.closed_at <= session_end)
        .filter(PositionLifecycle.realized_pnl_usd < 0)
        .filter(or_(*filters))
        .scalar()
    )
    if int(losses or 0) < stop_after_losses:
        return None

    return RiskBlock(
        code="session_loss_limit_reached",
        message="This ORB session already has a losing trade, so the bot is done for the day.",
    )


def _cooldown_block(db: Session, *, user_id: str, config: BotConfig, now: datetime | None = None, ignore_order_attempt_id: int | None = None) -> RiskBlock | None:
    cooldown_seconds = int(config.cooldown_seconds)
    if cooldown_seconds <= 0:
        return None
    threshold = _as_utc(now or datetime.now(timezone.utc)) - timedelta(seconds=cooldown_seconds)
    from .topbot_mathematical import selected
    if selected(config.strategy_params) and db.query(BotOrderAttempt.id).filter(
        BotOrderAttempt.user_id == user_id, BotOrderAttempt.bot_config_id == config.id,
        BotOrderAttempt.created_at >= threshold,
        BotOrderAttempt.created_at <= _as_utc(now or datetime.now(timezone.utc)),
        BotOrderAttempt.id != ignore_order_attempt_id if ignore_order_attempt_id is not None else True,
        BotOrderAttempt.status.in_(["pending", "submitted", "submission_unknown"]),
    ).first():
        return RiskBlock(code="cooldown_after_entry", message="The registered cooldown applies after every entry.")
    recent_attempt = (
        db.query(BotOrderAttempt)
        .filter(BotOrderAttempt.user_id == user_id)
        .filter(BotOrderAttempt.bot_config_id == int(config.id))
        .filter(BotOrderAttempt.created_at >= threshold)
        .filter(BotOrderAttempt.status.in_(["blocked", "rejected", "error"]))
        .order_by(BotOrderAttempt.created_at.desc())
        .first()
    )
    if recent_attempt is not None:
        return RiskBlock(code="cooldown_after_rejection", message="Cooldown is active after a rejected or failed order.")

    recent_loss = (
        db.query(ProjectXTradeEvent)
        .filter(ProjectXTradeEvent.user_id == user_id)
        .filter(ProjectXTradeEvent.account_id == int(config.account_id))
        .filter(ProjectXTradeEvent.contract_id == str(config.contract_id))
        .filter(ProjectXTradeEvent.trade_timestamp >= threshold)
        .filter(ProjectXTradeEvent.pnl < 0)
        .filter(_non_voided_trade_event_expr())
        .order_by(ProjectXTradeEvent.trade_timestamp.desc())
        .first()
    )
    if recent_loss is not None:
        return RiskBlock(code="cooldown_after_loss", message="Cooldown is active after a losing trade.")
    return None


def _looks_like_live_funded_account(account: Account) -> bool:
    text = " ".join(
        value
        for value in [account.name, account.display_name, account.external_id]
        if isinstance(value, str)
    )
    return bool(_LIVE_ACCOUNT_PATTERN.search(text))


def _is_inside_trading_session(start_text: str, end_text: str, *, now: datetime | None = None) -> bool:
    start = _parse_session_time(start_text)
    end = _parse_session_time(end_text)
    current = _as_utc(now or datetime.now(timezone.utc)).astimezone(TRADING_TZ).time().replace(second=0, microsecond=0)
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end


def _parse_session_time(value: str) -> time:
    _validate_session_time(value)
    hour_text, minute_text = value.split(":", 1)
    return time(hour=int(hour_text), minute=int(minute_text))


def _validate_session_time(value: str) -> None:
    if not re.fullmatch(r"\d{2}:\d{2}", str(value)):
        raise ValueError("session times must use HH:MM format")
    hour_text, minute_text = str(value).split(":", 1)
    hour = int(hour_text)
    minute = int(minute_text)
    if hour > 23 or minute > 59:
        raise ValueError("session times must use HH:MM format")


def _normalize_time_window_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"\s*(\d{2}:\d{2})\s*-\s*(\d{2}:\d{2})\s*", value)
    if not match:
        return None
    start_text, end_text = match.groups()
    _validate_session_time(start_text)
    _validate_session_time(end_text)
    return f"{start_text}-{end_text}"


def _normalize_time_window_values(value: Any, *, default: list[str]) -> list[str]:
    if value is None:
        return list(default)
    candidates = value
    if isinstance(value, str):
        candidates = [item for item in value.split(",")]
    if not isinstance(candidates, list):
        return list(default)

    output: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        normalized = _normalize_time_window_text(item)
        if normalized is None or normalized in seen:
            continue
        seen.add(normalized)
        output.append(normalized)
    return output


def _timestamp_in_time_windows(timestamp: datetime, windows: list[str]) -> bool:
    if not windows:
        return False
    local_time = _as_utc(timestamp).astimezone(TRADING_TZ).time().replace(second=0, microsecond=0)
    for window in windows:
        start_text, end_text = window.split("-", 1)
        start = _parse_session_time(start_text)
        end = _parse_session_time(end_text)
        if start <= end:
            if start <= local_time <= end:
                return True
        elif local_time >= start or local_time <= end:
            return True
    return False


def _validate_strategy_periods(fast_period: int, slow_period: int) -> None:
    if int(fast_period) <= 0:
        raise ValueError("fast_period must be positive")
    if int(slow_period) <= int(fast_period):
        raise ValueError("slow_period must be greater than fast_period")


def _validate_strategy_configuration(
    *,
    strategy_type: str,
    timeframe_unit: str,
    timeframe_unit_number: int,
    fast_period: int,
    slow_period: int,
) -> None:
    _validate_strategy_periods(fast_period, slow_period)
    if strategy_type == _STRATEGY_TOPBOT_ADAPTIVE and (str(timeframe_unit) != "minute" or int(timeframe_unit_number) != 5):
        raise ValueError("TopBot Adaptive requires 5-minute candles.")
    if strategy_type != _STRATEGY_EMA_SCALPING:
        return
    if str(timeframe_unit) != "minute" or int(timeframe_unit_number) not in _EMA_SCALPING_ALLOWED_MINUTE_BUCKETS:
        raise ValueError("9/15 EMA scalping requires a 3-minute or 5-minute timeframe.")


def _validate_strategy_type(value: Any) -> str:
    return get_strategy_definition(value).identifier


def _normalize_strategy_params(strategy_type: Any, params: Any) -> dict[str, Any]:
    normalized_strategy_type = _validate_strategy_type(strategy_type)
    raw_params = params if isinstance(params, dict) else {}
    if normalized_strategy_type == _STRATEGY_SMA_CROSS:
        return {
            "protective_stop_ticks": _bounded_int_param(
                raw_params,
                "protective_stop_ticks",
                int(_SMA_CROSS_DEFAULTS["protective_stop_ticks"]),
                minimum=1,
                maximum=100_000,
            ),
            "take_profit_ticks": _bounded_int_param(
                raw_params,
                "take_profit_ticks",
                int(_SMA_CROSS_DEFAULTS["take_profit_ticks"]),
                minimum=1,
                maximum=100_000,
            ),
        }
    if normalized_strategy_type == _STRATEGY_EMA_SCALPING:
        return {}

    if normalized_strategy_type == _STRATEGY_TOPBOT_ADAPTIVE:
        from .topbot_strategy import normalize_params
        return normalize_params(raw_params)

    if normalized_strategy_type == _STRATEGY_EMA_TREND_PULLBACK:
        long_rsi_min = _bounded_float_param(
            raw_params,
            "long_rsi_min",
            float(_EMA_TREND_PULLBACK_DEFAULTS["long_rsi_min"]),
            minimum=0,
            maximum=100,
        )
        long_rsi_max = _bounded_float_param(
            raw_params,
            "long_rsi_max",
            float(_EMA_TREND_PULLBACK_DEFAULTS["long_rsi_max"]),
            minimum=0,
            maximum=100,
        )
        short_rsi_min = _bounded_float_param(
            raw_params,
            "short_rsi_min",
            float(_EMA_TREND_PULLBACK_DEFAULTS["short_rsi_min"]),
            minimum=0,
            maximum=100,
        )
        short_rsi_max = _bounded_float_param(
            raw_params,
            "short_rsi_max",
            float(_EMA_TREND_PULLBACK_DEFAULTS["short_rsi_max"]),
            minimum=0,
            maximum=100,
        )
        partial_take_profit_r_multiple = _bounded_float_param(
            raw_params,
            "partial_take_profit_r_multiple",
            float(_EMA_TREND_PULLBACK_DEFAULTS["partial_take_profit_r_multiple"]),
            minimum=0.1,
            maximum=20,
        )
        final_take_profit_r_multiple = _bounded_float_param(
            raw_params,
            "final_take_profit_r_multiple",
            float(_EMA_TREND_PULLBACK_DEFAULTS["final_take_profit_r_multiple"]),
            minimum=0.1,
            maximum=20,
        )
        if long_rsi_max <= long_rsi_min:
            long_rsi_min = float(_EMA_TREND_PULLBACK_DEFAULTS["long_rsi_min"])
            long_rsi_max = float(_EMA_TREND_PULLBACK_DEFAULTS["long_rsi_max"])
        if short_rsi_max <= short_rsi_min:
            short_rsi_min = float(_EMA_TREND_PULLBACK_DEFAULTS["short_rsi_min"])
            short_rsi_max = float(_EMA_TREND_PULLBACK_DEFAULTS["short_rsi_max"])
        if final_take_profit_r_multiple <= partial_take_profit_r_multiple:
            partial_take_profit_r_multiple = float(_EMA_TREND_PULLBACK_DEFAULTS["partial_take_profit_r_multiple"])
            final_take_profit_r_multiple = float(_EMA_TREND_PULLBACK_DEFAULTS["final_take_profit_r_multiple"])
        return {
            "rsi_period": _bounded_int_param(
                raw_params,
                "rsi_period",
                int(_EMA_TREND_PULLBACK_DEFAULTS["rsi_period"]),
                minimum=2,
                maximum=200,
            ),
            "volume_average_period": _bounded_int_param(
                raw_params,
                "volume_average_period",
                int(_EMA_TREND_PULLBACK_DEFAULTS["volume_average_period"]),
                minimum=2,
                maximum=200,
            ),
            "swing_lookback_bars": _bounded_int_param(
                raw_params,
                "swing_lookback_bars",
                int(_EMA_TREND_PULLBACK_DEFAULTS["swing_lookback_bars"]),
                minimum=2,
                maximum=100,
            ),
            "long_rsi_min": long_rsi_min,
            "long_rsi_max": long_rsi_max,
            "short_rsi_min": short_rsi_min,
            "short_rsi_max": short_rsi_max,
            "partial_take_profit_r_multiple": partial_take_profit_r_multiple,
            "final_take_profit_r_multiple": final_take_profit_r_multiple,
        }

    if normalized_strategy_type == _STRATEGY_DONCHIAN_BREAKOUT:
        entry_period = _bounded_int_param(
            raw_params,
            "entry_period",
            int(_DONCHIAN_BREAKOUT_DEFAULTS["entry_period"]),
            minimum=2,
            maximum=500,
        )
        exit_period_default = max(2, entry_period // 2)
        return {
            "entry_period": entry_period,
            "exit_period": _bounded_int_param(
                raw_params,
                "exit_period",
                int(raw_params.get("exit_period", exit_period_default) or exit_period_default),
                minimum=2,
                maximum=max(2, entry_period),
            ),
            "atr_period": _bounded_int_param(
                raw_params,
                "atr_period",
                int(_DONCHIAN_BREAKOUT_DEFAULTS["atr_period"]),
                minimum=2,
                maximum=200,
            ),
            "atr_stop_multiple": _bounded_float_param(
                raw_params,
                "atr_stop_multiple",
                float(_DONCHIAN_BREAKOUT_DEFAULTS["atr_stop_multiple"]),
                minimum=0.1,
                maximum=20,
            ),
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_DONCHIAN_BREAKOUT_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.1,
                maximum=20,
            ),
            "atr_trail_multiple": _bounded_float_param(
                raw_params,
                "atr_trail_multiple",
                float(_DONCHIAN_BREAKOUT_DEFAULTS["atr_trail_multiple"]),
                minimum=0.1,
                maximum=20,
            ),
            "atr_size_reference_percent": _bounded_float_param(
                raw_params,
                "atr_size_reference_percent",
                float(_DONCHIAN_BREAKOUT_DEFAULTS["atr_size_reference_percent"]),
                minimum=0.05,
                maximum=25,
            ),
            "min_size_scale": _bounded_float_param(
                raw_params,
                "min_size_scale",
                float(_DONCHIAN_BREAKOUT_DEFAULTS["min_size_scale"]),
                minimum=0.1,
                maximum=1.0,
            ),
        }

    if normalized_strategy_type == _STRATEGY_ATR_ADJUSTED_RELATIVE_STRENGTH:
        benchmark_symbol = _normalize_projectx_benchmark_symbol(
            raw_params.get("benchmark_symbol"),
            default=str(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["benchmark_symbol"]),
        )
        benchmark_contract_id = _normalized_optional_text(raw_params.get("benchmark_contract_id"))
        return {
            "benchmark_symbol": benchmark_symbol,
            "benchmark_contract_id": benchmark_contract_id,
            "move_lookback_bars": _bounded_int_param(
                raw_params,
                "move_lookback_bars",
                int(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["move_lookback_bars"]),
                minimum=1,
                maximum=100,
            ),
            "atr_period": _bounded_int_param(
                raw_params,
                "atr_period",
                int(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["atr_period"]),
                minimum=2,
                maximum=200,
            ),
            "relative_volume_period": _bounded_int_param(
                raw_params,
                "relative_volume_period",
                int(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["relative_volume_period"]),
                minimum=2,
                maximum=200,
            ),
            "relative_volume_cap": _bounded_float_param(
                raw_params,
                "relative_volume_cap",
                float(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["relative_volume_cap"]),
                minimum=0.25,
                maximum=20,
            ),
            "long_score_threshold": _bounded_float_param(
                raw_params,
                "long_score_threshold",
                float(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["long_score_threshold"]),
                minimum=0.1,
                maximum=100,
            ),
            "short_score_threshold": _bounded_float_param(
                raw_params,
                "short_score_threshold",
                float(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["short_score_threshold"]),
                minimum=-100,
                maximum=-0.1,
            ),
            "ema_period": _bounded_int_param(
                raw_params,
                "ema_period",
                int(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["ema_period"]),
                minimum=2,
                maximum=200,
            ),
            "stop_structure_window": _bounded_int_param(
                raw_params,
                "stop_structure_window",
                int(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["stop_structure_window"]),
                minimum=2,
                maximum=100,
            ),
            "stop_atr_multiple": _bounded_float_param(
                raw_params,
                "stop_atr_multiple",
                float(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["stop_atr_multiple"]),
                minimum=0,
                maximum=10,
            ),
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_ATR_ADJUSTED_RELATIVE_STRENGTH_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.1,
                maximum=20,
            ),
        }

    if normalized_strategy_type == _STRATEGY_RELATIVE_STRENGTH_SPY:
        benchmark_symbol = _normalize_projectx_benchmark_symbol(
            raw_params.get("benchmark_symbol"),
            default=str(_RELATIVE_STRENGTH_SPY_DEFAULTS["benchmark_symbol"]),
        )
        benchmark_contract_id = _normalized_optional_text(raw_params.get("benchmark_contract_id"))
        swing_window = _bounded_int_param(
            raw_params,
            "swing_window",
            int(_RELATIVE_STRENGTH_SPY_DEFAULTS["swing_window"]),
            minimum=3,
            maximum=21,
        )
        if swing_window % 2 == 0:
            swing_window += 1
        return {
            "benchmark_symbol": benchmark_symbol,
            "benchmark_contract_id": benchmark_contract_id,
            "comparison_bars": _bounded_int_param(
                raw_params,
                "comparison_bars",
                int(_RELATIVE_STRENGTH_SPY_DEFAULTS["comparison_bars"]),
                minimum=4,
                maximum=100,
            ),
            "pullback_lookback_bars": _bounded_int_param(
                raw_params,
                "pullback_lookback_bars",
                int(_RELATIVE_STRENGTH_SPY_DEFAULTS["pullback_lookback_bars"]),
                minimum=2,
                maximum=20,
            ),
            "relative_volume_period": _bounded_int_param(
                raw_params,
                "relative_volume_period",
                int(_RELATIVE_STRENGTH_SPY_DEFAULTS["relative_volume_period"]),
                minimum=2,
                maximum=200,
            ),
            "minimum_relative_volume": _bounded_float_param(
                raw_params,
                "minimum_relative_volume",
                float(_RELATIVE_STRENGTH_SPY_DEFAULTS["minimum_relative_volume"]),
                minimum=0.5,
                maximum=20,
            ),
            "minimum_relative_strength_percent": _bounded_float_param(
                raw_params,
                "minimum_relative_strength_percent",
                float(_RELATIVE_STRENGTH_SPY_DEFAULTS["minimum_relative_strength_percent"]),
                minimum=0.01,
                maximum=20,
            ),
            "minimum_benchmark_move_percent": _bounded_float_param(
                raw_params,
                "minimum_benchmark_move_percent",
                float(_RELATIVE_STRENGTH_SPY_DEFAULTS["minimum_benchmark_move_percent"]),
                minimum=0.01,
                maximum=10,
            ),
            "ema_period": _bounded_int_param(
                raw_params,
                "ema_period",
                int(_RELATIVE_STRENGTH_SPY_DEFAULTS["ema_period"]),
                minimum=2,
                maximum=100,
            ),
            "swing_window": swing_window,
            "major_level_lookback_bars": _bounded_int_param(
                raw_params,
                "major_level_lookback_bars",
                int(_RELATIVE_STRENGTH_SPY_DEFAULTS["major_level_lookback_bars"]),
                minimum=10,
                maximum=300,
            ),
            "entry_level_tolerance_percent": _bounded_float_param(
                raw_params,
                "entry_level_tolerance_percent",
                float(_RELATIVE_STRENGTH_SPY_DEFAULTS["entry_level_tolerance_percent"]),
                minimum=0.05,
                maximum=10,
            ),
            "stop_buffer_percent": _bounded_float_param(
                raw_params,
                "stop_buffer_percent",
                float(_RELATIVE_STRENGTH_SPY_DEFAULTS["stop_buffer_percent"]),
                minimum=0.01,
                maximum=10,
            ),
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_RELATIVE_STRENGTH_SPY_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.1,
                maximum=20,
            ),
        }

    if normalized_strategy_type == _STRATEGY_SUPPORT_RESISTANCE:
        bars_per_timeframe = _bounded_int_param(raw_params, "bars_per_timeframe", 100, minimum=25, maximum=500)
        swing_window = _bounded_int_param(raw_params, "swing_window", 5, minimum=3, maximum=51)
        if swing_window % 2 == 0:
            swing_window += 1
        return {
            "bars_per_timeframe": bars_per_timeframe,
            "swing_window": swing_window,
            "level_tolerance_percent": _bounded_float_param(
                raw_params,
                "level_tolerance_percent",
                float(_SUPPORT_RESISTANCE_DEFAULTS["level_tolerance_percent"]),
                minimum=0.01,
                maximum=10,
            ),
            "stop_beyond_level_percent": _bounded_float_param(
                raw_params,
                "stop_beyond_level_percent",
                float(_SUPPORT_RESISTANCE_DEFAULTS["stop_beyond_level_percent"]),
                minimum=0.01,
                maximum=20,
            ),
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_SUPPORT_RESISTANCE_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.1,
                maximum=20,
            ),
        }

    if normalized_strategy_type == _STRATEGY_FVG_SWEEP_MSS:
        swing_window = _bounded_int_param(
            raw_params,
            "swing_window",
            int(_FVG_SWEEP_MSS_DEFAULTS["swing_window"]),
            minimum=3,
            maximum=21,
        )
        if swing_window % 2 == 0:
            swing_window += 1
        target_mode = str(raw_params.get("target_mode", _FVG_SWEEP_MSS_DEFAULTS["target_mode"])).strip().lower()
        if target_mode not in _FVG_SWEEP_MSS_TARGET_MODES:
            target_mode = str(_FVG_SWEEP_MSS_DEFAULTS["target_mode"])
        return {
            "swing_window": swing_window,
            "volume_lookback_bars": _bounded_int_param(
                raw_params,
                "volume_lookback_bars",
                int(_FVG_SWEEP_MSS_DEFAULTS["volume_lookback_bars"]),
                minimum=5,
                maximum=200,
            ),
            "strong_volume_multiplier": _bounded_float_param(
                raw_params,
                "strong_volume_multiplier",
                float(_FVG_SWEEP_MSS_DEFAULTS["strong_volume_multiplier"]),
                minimum=1,
                maximum=10,
            ),
            "stop_buffer_percent": _bounded_float_param(
                raw_params,
                "stop_buffer_percent",
                float(_FVG_SWEEP_MSS_DEFAULTS["stop_buffer_percent"]),
                minimum=0,
                maximum=5,
            ),
            "target_mode": target_mode,
        }

    if normalized_strategy_type == _STRATEGY_LIQUIDITY_SWEEP_RETEST:
        bars_per_timeframe = _bounded_int_param(
            raw_params,
            "bars_per_timeframe",
            int(_LIQUIDITY_SWEEP_RETEST_DEFAULTS["bars_per_timeframe"]),
            minimum=25,
            maximum=500,
        )
        swing_window = _bounded_int_param(
            raw_params,
            "swing_window",
            int(_LIQUIDITY_SWEEP_RETEST_DEFAULTS["swing_window"]),
            minimum=3,
            maximum=51,
        )
        if swing_window % 2 == 0:
            swing_window += 1
        take_profit_mode = str(
            raw_params.get("take_profit_mode", _LIQUIDITY_SWEEP_RETEST_DEFAULTS["take_profit_mode"])
        ).strip()
        if take_profit_mode not in _LIQUIDITY_SWEEP_TARGET_MODES:
            take_profit_mode = str(_LIQUIDITY_SWEEP_RETEST_DEFAULTS["take_profit_mode"])
        return {
            "bars_per_timeframe": bars_per_timeframe,
            "swing_window": swing_window,
            "level_tolerance_percent": _bounded_float_param(
                raw_params,
                "level_tolerance_percent",
                float(_LIQUIDITY_SWEEP_RETEST_DEFAULTS["level_tolerance_percent"]),
                minimum=0.01,
                maximum=10,
            ),
            "reclaim_within_bars": _bounded_int_param(
                raw_params,
                "reclaim_within_bars",
                int(_LIQUIDITY_SWEEP_RETEST_DEFAULTS["reclaim_within_bars"]),
                minimum=1,
                maximum=10,
            ),
            "retest_within_bars": _bounded_int_param(
                raw_params,
                "retest_within_bars",
                int(_LIQUIDITY_SWEEP_RETEST_DEFAULTS["retest_within_bars"]),
                minimum=1,
                maximum=10,
            ),
            "stop_beyond_sweep_percent": _bounded_float_param(
                raw_params,
                "stop_beyond_sweep_percent",
                float(_LIQUIDITY_SWEEP_RETEST_DEFAULTS["stop_beyond_sweep_percent"]),
                minimum=0.001,
                maximum=5,
            ),
            "take_profit_mode": take_profit_mode,
        }

    if normalized_strategy_type == _STRATEGY_OPENING_RVOL_BREAKOUT:
        return {
            "relative_volume_lookback_days": _bounded_int_param(
                raw_params,
                "relative_volume_lookback_days",
                int(_OPENING_RVOL_BREAKOUT_DEFAULTS["relative_volume_lookback_days"]),
                minimum=3,
                maximum=60,
            ),
            "min_relative_volume": _bounded_float_param(
                raw_params,
                "min_relative_volume",
                float(_OPENING_RVOL_BREAKOUT_DEFAULTS["min_relative_volume"]),
                minimum=0.1,
                maximum=20,
            ),
            "min_opening_volume": _bounded_float_param(
                raw_params,
                "min_opening_volume",
                float(_OPENING_RVOL_BREAKOUT_DEFAULTS["min_opening_volume"]),
                minimum=0,
                maximum=10_000_000_000,
            ),
            "min_body_to_range_ratio": _bounded_float_param(
                raw_params,
                "min_body_to_range_ratio",
                float(_OPENING_RVOL_BREAKOUT_DEFAULTS["min_body_to_range_ratio"]),
                minimum=0.05,
                maximum=1,
            ),
            "atr_period": _bounded_int_param(
                raw_params,
                "atr_period",
                int(_OPENING_RVOL_BREAKOUT_DEFAULTS["atr_period"]),
                minimum=2,
                maximum=200,
            ),
            "atr_stop_multiple": _bounded_float_param(
                raw_params,
                "atr_stop_multiple",
                float(_OPENING_RVOL_BREAKOUT_DEFAULTS["atr_stop_multiple"]),
                minimum=0.1,
                maximum=10,
            ),
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_OPENING_RVOL_BREAKOUT_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.1,
                maximum=20,
            ),
        }

    if normalized_strategy_type == _STRATEGY_BOLLINGER_MEAN_REVERSION:
        take_profit_mode = str(
            raw_params.get("take_profit_mode", _BOLLINGER_MEAN_REVERSION_DEFAULTS["take_profit_mode"])
        ).strip()
        if take_profit_mode not in _BOLLINGER_MEAN_REVERSION_TAKE_PROFIT_MODES:
            take_profit_mode = str(_BOLLINGER_MEAN_REVERSION_DEFAULTS["take_profit_mode"])
        return {
            "bollinger_period": _bounded_int_param(
                raw_params,
                "bollinger_period",
                int(_BOLLINGER_MEAN_REVERSION_DEFAULTS["bollinger_period"]),
                minimum=60,
                maximum=180,
            ),
            "bollinger_stddev": _bounded_float_param(
                raw_params,
                "bollinger_stddev",
                float(_BOLLINGER_MEAN_REVERSION_DEFAULTS["bollinger_stddev"]),
                minimum=4.0,
                maximum=5.0,
            ),
            "atr_period": _bounded_int_param(
                raw_params,
                "atr_period",
                int(_BOLLINGER_MEAN_REVERSION_DEFAULTS["atr_period"]),
                minimum=2,
                maximum=200,
            ),
            "atr_stop_buffer": _bounded_float_param(
                raw_params,
                "atr_stop_buffer",
                float(_BOLLINGER_MEAN_REVERSION_DEFAULTS["atr_stop_buffer"]),
                minimum=0.05,
                maximum=10.0,
            ),
            "take_profit_mode": take_profit_mode,
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_BOLLINGER_MEAN_REVERSION_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.1,
                maximum=20.0,
            ),
            "news_blackout_windows": _normalize_time_window_values(
                raw_params.get("news_blackout_windows"),
                default=list(_BOLLINGER_MEAN_REVERSION_DEFAULTS["news_blackout_windows"]),
            ),
        }

    if normalized_strategy_type == _STRATEGY_MACD_SUPPORT_RESISTANCE:
        bars_per_timeframe = _bounded_int_param(
            raw_params,
            "bars_per_timeframe",
            int(_MACD_SUPPORT_RESISTANCE_DEFAULTS["bars_per_timeframe"]),
            minimum=25,
            maximum=500,
        )
        swing_window = _bounded_int_param(
            raw_params,
            "swing_window",
            int(_MACD_SUPPORT_RESISTANCE_DEFAULTS["swing_window"]),
            minimum=3,
            maximum=51,
        )
        if swing_window % 2 == 0:
            swing_window += 1
        trailing_stop_mode = str(
            raw_params.get("trailing_stop_mode", _MACD_SUPPORT_RESISTANCE_DEFAULTS["trailing_stop_mode"])
        ).strip()
        if trailing_stop_mode not in _MACD_SUPPORT_RESISTANCE_TRAILING_STOP_MODES:
            trailing_stop_mode = str(_MACD_SUPPORT_RESISTANCE_DEFAULTS["trailing_stop_mode"])
        return {
            "bars_per_timeframe": bars_per_timeframe,
            "swing_window": swing_window,
            "level_tolerance_percent": _bounded_float_param(
                raw_params,
                "level_tolerance_percent",
                float(_MACD_SUPPORT_RESISTANCE_DEFAULTS["level_tolerance_percent"]),
                minimum=0.01,
                maximum=10,
            ),
            "signal_period": _bounded_int_param(
                raw_params,
                "signal_period",
                int(_MACD_SUPPORT_RESISTANCE_DEFAULTS["signal_period"]),
                minimum=2,
                maximum=200,
            ),
            "atr_period": _bounded_int_param(
                raw_params,
                "atr_period",
                int(_MACD_SUPPORT_RESISTANCE_DEFAULTS["atr_period"]),
                minimum=2,
                maximum=200,
            ),
            "initial_stop_atr_multiplier": _bounded_float_param(
                raw_params,
                "initial_stop_atr_multiplier",
                float(_MACD_SUPPORT_RESISTANCE_DEFAULTS["initial_stop_atr_multiplier"]),
                minimum=0.1,
                maximum=20,
            ),
            "trailing_stop_mode": trailing_stop_mode,
            "trailing_atr_multiplier": _bounded_float_param(
                raw_params,
                "trailing_atr_multiplier",
                float(_MACD_SUPPORT_RESISTANCE_DEFAULTS["trailing_atr_multiplier"]),
                minimum=0.1,
                maximum=20,
            ),
            "trailing_ma_period": _bounded_int_param(
                raw_params,
                "trailing_ma_period",
                int(_MACD_SUPPORT_RESISTANCE_DEFAULTS["trailing_ma_period"]),
                minimum=2,
                maximum=500,
            ),
        }

    if normalized_strategy_type == _STRATEGY_BOLLINGER_RSI_REVERSAL:
        take_profit_mode = str(
            raw_params.get("take_profit_mode", _BOLLINGER_RSI_REVERSAL_DEFAULTS["take_profit_mode"])
        ).strip().lower()
        if take_profit_mode not in _BOLLINGER_RSI_REVERSAL_TAKE_PROFIT_MODES:
            take_profit_mode = str(_BOLLINGER_RSI_REVERSAL_DEFAULTS["take_profit_mode"])
        rsi_oversold = _bounded_float_param(
            raw_params,
            "rsi_oversold",
            float(_BOLLINGER_RSI_REVERSAL_DEFAULTS["rsi_oversold"]),
            minimum=1,
            maximum=49,
        )
        rsi_overbought = _bounded_float_param(
            raw_params,
            "rsi_overbought",
            float(_BOLLINGER_RSI_REVERSAL_DEFAULTS["rsi_overbought"]),
            minimum=51,
            maximum=99,
        )
        if rsi_overbought <= rsi_oversold:
            rsi_oversold = float(_BOLLINGER_RSI_REVERSAL_DEFAULTS["rsi_oversold"])
            rsi_overbought = float(_BOLLINGER_RSI_REVERSAL_DEFAULTS["rsi_overbought"])
        return {
            "rsi_period": _bounded_int_param(
                raw_params,
                "rsi_period",
                int(_BOLLINGER_RSI_REVERSAL_DEFAULTS["rsi_period"]),
                minimum=2,
                maximum=200,
            ),
            "rsi_oversold": rsi_oversold,
            "rsi_overbought": rsi_overbought,
            "bollinger_period": _bounded_int_param(
                raw_params,
                "bollinger_period",
                int(_BOLLINGER_RSI_REVERSAL_DEFAULTS["bollinger_period"]),
                minimum=5,
                maximum=200,
            ),
            "bollinger_stddev": _bounded_float_param(
                raw_params,
                "bollinger_stddev",
                float(_BOLLINGER_RSI_REVERSAL_DEFAULTS["bollinger_stddev"]),
                minimum=0.5,
                maximum=5,
            ),
            "adx_period": _bounded_int_param(
                raw_params,
                "adx_period",
                int(_BOLLINGER_RSI_REVERSAL_DEFAULTS["adx_period"]),
                minimum=2,
                maximum=200,
            ),
            "adx_max": _bounded_float_param(
                raw_params,
                "adx_max",
                float(_BOLLINGER_RSI_REVERSAL_DEFAULTS["adx_max"]),
                minimum=1,
                maximum=100,
            ),
            "swing_stop_lookback_bars": _bounded_int_param(
                raw_params,
                "swing_stop_lookback_bars",
                int(_BOLLINGER_RSI_REVERSAL_DEFAULTS["swing_stop_lookback_bars"]),
                minimum=2,
                maximum=100,
            ),
            "stop_buffer_percent": _bounded_float_param(
                raw_params,
                "stop_buffer_percent",
                float(_BOLLINGER_RSI_REVERSAL_DEFAULTS["stop_buffer_percent"]),
                minimum=0,
                maximum=5,
            ),
            "take_profit_mode": take_profit_mode,
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_BOLLINGER_RSI_REVERSAL_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.25,
                maximum=20,
            ),
        }

    if normalized_strategy_type == _STRATEGY_PULLBACK_TRAP_REVERSAL:
        pullback_lookback_bars = _bounded_int_param(
            raw_params,
            "pullback_lookback_bars",
            int(_PULLBACK_TRAP_REVERSAL_DEFAULTS["pullback_lookback_bars"]),
            minimum=2,
            maximum=20,
        )
        micro_level_window = _bounded_int_param(
            raw_params,
            "micro_level_window",
            int(_PULLBACK_TRAP_REVERSAL_DEFAULTS["micro_level_window"]),
            minimum=1,
            maximum=pullback_lookback_bars,
        )
        min_countertrend_bars = _bounded_int_param(
            raw_params,
            "min_countertrend_bars",
            int(_PULLBACK_TRAP_REVERSAL_DEFAULTS["min_countertrend_bars"]),
            minimum=1,
            maximum=pullback_lookback_bars,
        )
        return {
            "pullback_lookback_bars": pullback_lookback_bars,
            "micro_level_window": micro_level_window,
            "volume_baseline_bars": _bounded_int_param(
                raw_params,
                "volume_baseline_bars",
                int(_PULLBACK_TRAP_REVERSAL_DEFAULTS["volume_baseline_bars"]),
                minimum=1,
                maximum=100,
            ),
            "volume_spike_multiple": _bounded_float_param(
                raw_params,
                "volume_spike_multiple",
                float(_PULLBACK_TRAP_REVERSAL_DEFAULTS["volume_spike_multiple"]),
                minimum=1,
                maximum=10,
            ),
            "wick_to_body_ratio_min": _bounded_float_param(
                raw_params,
                "wick_to_body_ratio_min",
                float(_PULLBACK_TRAP_REVERSAL_DEFAULTS["wick_to_body_ratio_min"]),
                minimum=0.5,
                maximum=10,
            ),
            "stop_buffer_percent": _bounded_float_param(
                raw_params,
                "stop_buffer_percent",
                float(_PULLBACK_TRAP_REVERSAL_DEFAULTS["stop_buffer_percent"]),
                minimum=0,
                maximum=5,
            ),
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_PULLBACK_TRAP_REVERSAL_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.25,
                maximum=20,
            ),
            "trend_confirmation_bars": _bounded_int_param(
                raw_params,
                "trend_confirmation_bars",
                int(_PULLBACK_TRAP_REVERSAL_DEFAULTS["trend_confirmation_bars"]),
                minimum=2,
                maximum=10,
            ),
            "min_countertrend_bars": min_countertrend_bars,
            "pullback_range_multiplier": _bounded_float_param(
                raw_params,
                "pullback_range_multiplier",
                float(_PULLBACK_TRAP_REVERSAL_DEFAULTS["pullback_range_multiplier"]),
                minimum=0.5,
                maximum=5,
            ),
            "prior_swing_window": _bounded_int_param(
                raw_params,
                "prior_swing_window",
                int(_PULLBACK_TRAP_REVERSAL_DEFAULTS["prior_swing_window"]),
                minimum=3,
                maximum=50,
            ),
        }

    if normalized_strategy_type == _STRATEGY_SUPERTREND_PIVOT:
        return {
            "daily_bars": _bounded_int_param(
                raw_params,
                "daily_bars",
                int(_SUPERTREND_PIVOT_DEFAULTS["daily_bars"]),
                minimum=2,
                maximum=30,
            ),
            "supertrend_period": _bounded_int_param(
                raw_params,
                "supertrend_period",
                int(_SUPERTREND_PIVOT_DEFAULTS["supertrend_period"]),
                minimum=2,
                maximum=200,
            ),
            "supertrend_multiplier": _bounded_float_param(
                raw_params,
                "supertrend_multiplier",
                float(_SUPERTREND_PIVOT_DEFAULTS["supertrend_multiplier"]),
                minimum=0.1,
                maximum=20,
            ),
            "pivot_tolerance_percent": _bounded_float_param(
                raw_params,
                "pivot_tolerance_percent",
                float(_SUPERTREND_PIVOT_DEFAULTS["pivot_tolerance_percent"]),
                minimum=0.001,
                maximum=5,
            ),
            "stop_beyond_level_percent": _bounded_float_param(
                raw_params,
                "stop_beyond_level_percent",
                float(_SUPERTREND_PIVOT_DEFAULTS["stop_beyond_level_percent"]),
                minimum=0.001,
                maximum=5,
            ),
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_SUPERTREND_PIVOT_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.1,
                maximum=10,
            ),
            "chop_lookback_bars": _bounded_int_param(
                raw_params,
                "chop_lookback_bars",
                int(_SUPERTREND_PIVOT_DEFAULTS["chop_lookback_bars"]),
                minimum=2,
                maximum=100,
            ),
            "chop_max_flips": _bounded_int_param(
                raw_params,
                "chop_max_flips",
                int(_SUPERTREND_PIVOT_DEFAULTS["chop_max_flips"]),
                minimum=1,
                maximum=20,
            ),
            "chop_max_range_percent": _bounded_float_param(
                raw_params,
                "chop_max_range_percent",
                float(_SUPERTREND_PIVOT_DEFAULTS["chop_max_range_percent"]),
                minimum=0.01,
                maximum=20,
            ),
        }

    if normalized_strategy_type == _STRATEGY_DELAYED_ORB_CONFIRMATION:
        stop_mode = str(
            raw_params.get("stop_mode", _DELAYED_ORB_CONFIRMATION_DEFAULTS["stop_mode"])
        ).strip()
        if stop_mode not in {_ORB_STOP_MODE_INSIDE_RANGE, _ORB_STOP_MODE_OPPOSITE_SIDE}:
            stop_mode = str(_DELAYED_ORB_CONFIRMATION_DEFAULTS["stop_mode"])
        target_mode = str(
            raw_params.get("target_mode", _DELAYED_ORB_CONFIRMATION_DEFAULTS["target_mode"])
        ).strip().lower()
        if target_mode not in {_ORB_TARGET_MODE_2R, _ORB_TARGET_MODE_3R, _ORB_TARGET_MODE_MEASURED_MOVE}:
            target_mode = str(_DELAYED_ORB_CONFIRMATION_DEFAULTS["target_mode"])
        return {
            "opening_range_minutes": _bounded_int_param(
                raw_params,
                "opening_range_minutes",
                int(_DELAYED_ORB_CONFIRMATION_DEFAULTS["opening_range_minutes"]),
                minimum=5,
                maximum=60,
            ),
            "confirmation_minutes": _bounded_int_param(
                raw_params,
                "confirmation_minutes",
                int(_DELAYED_ORB_CONFIRMATION_DEFAULTS["confirmation_minutes"]),
                minimum=4,
                maximum=6,
            ),
            "stop_mode": stop_mode,
            "target_mode": target_mode,
            "stop_after_losses_per_session": _bounded_int_param(
                raw_params,
                "stop_after_losses_per_session",
                int(_DELAYED_ORB_CONFIRMATION_DEFAULTS["stop_after_losses_per_session"]),
                minimum=0,
                maximum=10,
            ),
        }

    if normalized_strategy_type == _STRATEGY_ORB_FIBONACCI_PULLBACK:
        take_profit_mode = str(
            raw_params.get("take_profit_mode", _ORB_FIBONACCI_PULLBACK_DEFAULTS["take_profit_mode"])
        ).strip().lower()
        if take_profit_mode not in _ORB_FIBONACCI_PULLBACK_TAKE_PROFIT_MODES:
            take_profit_mode = str(_ORB_FIBONACCI_PULLBACK_DEFAULTS["take_profit_mode"])
        return {
            "opening_range_minutes": _bounded_int_param(
                raw_params,
                "opening_range_minutes",
                int(_ORB_FIBONACCI_PULLBACK_DEFAULTS["opening_range_minutes"]),
                minimum=15,
                maximum=30,
            ),
            "swing_lookback_bars": _bounded_int_param(
                raw_params,
                "swing_lookback_bars",
                int(_ORB_FIBONACCI_PULLBACK_DEFAULTS["swing_lookback_bars"]),
                minimum=2,
                maximum=20,
            ),
            "take_profit_mode": take_profit_mode,
        }

    if normalized_strategy_type == _STRATEGY_FISHER_MEAN_REVERSION:
        return {
            "fisher_length": _bounded_int_param(
                raw_params,
                "fisher_length",
                int(_FISHER_MEAN_REVERSION_DEFAULTS["fisher_length"]),
                minimum=2,
                maximum=200,
            ),
            "fisher_extreme_threshold": _bounded_float_param(
                raw_params,
                "fisher_extreme_threshold",
                float(_FISHER_MEAN_REVERSION_DEFAULTS["fisher_extreme_threshold"]),
                minimum=0.1,
                maximum=10,
            ),
            "price_stretch_percent": _bounded_float_param(
                raw_params,
                "price_stretch_percent",
                float(_FISHER_MEAN_REVERSION_DEFAULTS["price_stretch_percent"]),
                minimum=0.01,
                maximum=20,
            ),
            "ema_slope_lookback_bars": _bounded_int_param(
                raw_params,
                "ema_slope_lookback_bars",
                int(_FISHER_MEAN_REVERSION_DEFAULTS["ema_slope_lookback_bars"]),
                minimum=1,
                maximum=100,
            ),
            "ema_slope_max_percent": _bounded_float_param(
                raw_params,
                "ema_slope_max_percent",
                float(_FISHER_MEAN_REVERSION_DEFAULTS["ema_slope_max_percent"]),
                minimum=0.01,
                maximum=20,
            ),
            "swing_stop_lookback_bars": _bounded_int_param(
                raw_params,
                "swing_stop_lookback_bars",
                int(_FISHER_MEAN_REVERSION_DEFAULTS["swing_stop_lookback_bars"]),
                minimum=2,
                maximum=100,
            ),
            "take_profit_r_multiple": _bounded_float_param(
                raw_params,
                "take_profit_r_multiple",
                float(_FISHER_MEAN_REVERSION_DEFAULTS["take_profit_r_multiple"]),
                minimum=0.1,
                maximum=20,
            ),
        }

    if normalized_strategy_type == _STRATEGY_VWAP_GAP_RETRACE:
        wait_start_minutes = _bounded_int_param(
            raw_params,
            "wait_start_minutes",
            int(_VWAP_GAP_RETRACE_DEFAULTS["wait_start_minutes"]),
            minimum=1,
            maximum=30,
        )
        wait_end_minutes = _bounded_int_param(
            raw_params,
            "wait_end_minutes",
            int(_VWAP_GAP_RETRACE_DEFAULTS["wait_end_minutes"]),
            minimum=wait_start_minutes,
            maximum=60,
        )
        return {
            "min_gap_percent": _bounded_float_param(
                raw_params,
                "min_gap_percent",
                float(_VWAP_GAP_RETRACE_DEFAULTS["min_gap_percent"]),
                minimum=0.1,
                maximum=20,
            ),
            "wait_start_minutes": wait_start_minutes,
            "wait_end_minutes": wait_end_minutes,
            "min_volume_ratio": _bounded_float_param(
                raw_params,
                "min_volume_ratio",
                float(_VWAP_GAP_RETRACE_DEFAULTS["min_volume_ratio"]),
                minimum=0,
                maximum=20,
            ),
            "stop_beyond_vwap_percent": _bounded_float_param(
                raw_params,
                "stop_beyond_vwap_percent",
                float(_VWAP_GAP_RETRACE_DEFAULTS["stop_beyond_vwap_percent"]),
                minimum=0.01,
                maximum=5,
            ),
            "touch_tolerance_percent": _bounded_float_param(
                raw_params,
                "touch_tolerance_percent",
                float(_VWAP_GAP_RETRACE_DEFAULTS["touch_tolerance_percent"]),
                minimum=0,
                maximum=2,
            ),
            "bars_to_fetch": _bounded_int_param(
                raw_params,
                "bars_to_fetch",
                int(_VWAP_GAP_RETRACE_DEFAULTS["bars_to_fetch"]),
                minimum=200,
                maximum=5000,
            ),
        }

    take_profit_mode = str(
        raw_params.get("take_profit_mode", _VWAP_ATR_MEAN_REVERSION_DEFAULTS["take_profit_mode"])
    ).strip()
    if take_profit_mode not in _VWAP_ATR_MEAN_REVERSION_TAKE_PROFIT_MODES:
        take_profit_mode = str(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["take_profit_mode"])
    rsi_oversold = _bounded_float_param(
        raw_params,
        "rsi_oversold",
        float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["rsi_oversold"]),
        minimum=1,
        maximum=49,
    )
    rsi_overbought = _bounded_float_param(
        raw_params,
        "rsi_overbought",
        float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["rsi_overbought"]),
        minimum=51,
        maximum=99,
    )
    if rsi_overbought <= rsi_oversold:
        rsi_oversold = float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["rsi_oversold"])
        rsi_overbought = float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["rsi_overbought"])

    return {
        "atr_period": _bounded_int_param(
            raw_params,
            "atr_period",
            int(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["atr_period"]),
            minimum=2,
            maximum=200,
        ),
        "rsi_period": _bounded_int_param(
            raw_params,
            "rsi_period",
            int(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["rsi_period"]),
            minimum=2,
            maximum=200,
        ),
        "adx_period": _bounded_int_param(
            raw_params,
            "adx_period",
            int(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["adx_period"]),
            minimum=2,
            maximum=200,
        ),
        "stretch_atr_multiple": _bounded_float_param(
            raw_params,
            "stretch_atr_multiple",
            float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["stretch_atr_multiple"]),
            minimum=0.1,
            maximum=10,
        ),
        "rsi_oversold": rsi_oversold,
        "rsi_overbought": rsi_overbought,
        "adx_max": _bounded_float_param(
            raw_params,
            "adx_max",
            float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["adx_max"]),
            minimum=1,
            maximum=100,
        ),
        "vwap_slope_bars": _bounded_int_param(
            raw_params,
            "vwap_slope_bars",
            int(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["vwap_slope_bars"]),
            minimum=1,
            maximum=100,
        ),
        "flat_vwap_threshold_bps": _bounded_float_param(
            raw_params,
            "flat_vwap_threshold_bps",
            float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["flat_vwap_threshold_bps"]),
            minimum=0.1,
            maximum=500,
        ),
        "local_extreme_lookback": _bounded_int_param(
            raw_params,
            "local_extreme_lookback",
            int(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["local_extreme_lookback"]),
            minimum=2,
            maximum=100,
        ),
        "stop_buffer_atr": _bounded_float_param(
            raw_params,
            "stop_buffer_atr",
            float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["stop_buffer_atr"]),
            minimum=0,
            maximum=5,
        ),
        "take_profit_mode": take_profit_mode,
        "take_profit_r_multiple": _bounded_float_param(
            raw_params,
            "take_profit_r_multiple",
            float(_VWAP_ATR_MEAN_REVERSION_DEFAULTS["take_profit_r_multiple"]),
            minimum=0.1,
            maximum=20,
        ),
    }


def _bounded_int_param(
    params: dict[str, Any],
    key: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    try:
        value = int(params.get(key, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _bounded_float_param(
    params: dict[str, Any],
    key: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
) -> float:
    try:
        value = float(params.get(key, default))
    except (TypeError, ValueError):
        value = default
    if not value == value:
        value = default
    return max(minimum, min(maximum, value))


def _boolean_param(params: dict[str, Any], key: str, default: bool) -> bool:
    value = params.get(key, default)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off", ""}:
            return False
        return default
    if value is None:
        return default
    return bool(value)


def _validate_unique_bot_name(
    db: Session,
    *,
    user_id: str,
    name: Any,
    exclude_bot_config_id: int | None = None,
) -> str:
    normalized_name = str(name).strip()
    if not normalized_name:
        raise ValueError("Bot name is required.")

    query = (
        db.query(BotConfig.id)
        .filter(BotConfig.user_id == user_id)
        .filter(func.lower(func.trim(BotConfig.name)) == normalized_name.lower())
    )
    if exclude_bot_config_id is not None:
        query = query.filter(BotConfig.id != int(exclude_bot_config_id))
    if query.first() is not None:
        raise ValueError("A bot with this name already exists.")
    return normalized_name


def _looks_like_projectx_contract_id(value: str) -> bool:
    return value.upper().startswith("CON.")


def _normalize_projectx_benchmark_symbol(value: Any, *, default: str) -> str:
    """Map the legacy SPY benchmark to the MES futures feed ProjectX supports."""

    normalized = _normalized_optional_text(value) or str(default)
    if normalized.strip().upper() in {"SPY", "F.US.SPY"}:
        return "MES"
    return normalized.strip().upper()


def _pick_market_contract(rows: Iterable[dict[str, Any]], *, root: str | None = None) -> dict[str, Any] | None:
    rows_list = [row for row in rows if isinstance(row, dict) and row.get("active_contract") is True
                 and (root is None or str(row.get("id", "")).startswith(f"CON.F.US.{root}."))]
    return rows_list[0] if len(rows_list) == 1 else None


def _require_strategy_available(strategy_type: str) -> None:
    import os
    if str(strategy_type) != "topbot_adaptive" and os.getenv("TOPSIGNAL_ENABLE_LEGACY_STRATEGIES", "").lower() not in {"1", "true"}:
        raise ValueError("Legacy strategies require TOPSIGNAL_ENABLE_LEGACY_STRATEGIES; new configurations default to TopBot Mathematical.")


def _unique_text_values(values: Iterable[Any]) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = _normalized_optional_text(value)
        if text is None:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        output.append(text)
    return output


def _normalize_allowed_contracts(values: Any) -> list[str]:
    if not values:
        return []
    output: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        output.append(text)
    return output


def _average(values: list[float]) -> float:
    return sum(values) / len(values)


def _scaled_donchian_entry_size(
    *,
    base_order_size: float,
    atr_percent: float,
    reference_percent: float,
    min_size_scale: float,
) -> tuple[int, float]:
    normalized_base = max(1, int(round(float(base_order_size))))
    if atr_percent <= 0 or atr_percent <= reference_percent:
        return normalized_base, 1.0

    scale = max(min_size_scale, min(1.0, reference_percent / atr_percent))
    return max(1, min(normalized_base, int(normalized_base * scale))), scale


def _candles_since_timestamp(
    candles: list[ProjectXMarketCandle],
    timestamp: datetime | None,
) -> list[ProjectXMarketCandle]:
    if timestamp is None:
        return candles
    threshold = _as_utc(timestamp)
    rows = [candle for candle in candles if _as_utc(candle.candle_timestamp) >= threshold]
    return rows or candles


def _optional_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _finite_optional_float(value: Any) -> float | None:
    # JSON booleans are integers in Python (`float(True) == 1.0`), but they are
    # not valid persisted price levels. Likewise, do not silently coerce
    # strings or other malformed payload values into authoritative API prices.
    if isinstance(value, bool) or not isinstance(value, Number):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _trade_side_sign(side: str | None) -> int:
    normalized = (side or "").strip().upper()
    if normalized == "BUY":
        return 1
    if normalized == "SELL":
        return -1
    return 0


def _sign(value: float) -> int:
    if value > 0:
        return 1
    if value < 0:
        return -1
    return 0


def _normalized_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _market_candle_interval(*, unit: str, unit_number: int) -> timedelta:
    normalized_unit = str(unit).strip().lower()
    if normalized_unit not in _UNIT_SECONDS_BY_NAME:
        raise ValueError("unsupported candle unit")
    return timedelta(seconds=_UNIT_SECONDS_BY_NAME[normalized_unit] * max(1, int(unit_number)))


def _market_candle_nominal_close(
    timestamp: datetime,
    *,
    unit: str,
    unit_number: int,
) -> datetime:
    normalized_unit = str(unit).strip().lower()
    normalized_number = int(unit_number)
    if normalized_number <= 0 or normalized_unit not in _PROJECTX_UNIT_BY_NAME:
        raise ValueError("unsupported candle unit")
    timestamp_utc = _as_utc(timestamp)
    if normalized_unit != "month":
        return timestamp_utc + timedelta(
            seconds=_UNIT_SECONDS_BY_NAME[normalized_unit] * normalized_number
        )
    month_index = timestamp_utc.year * 12 + timestamp_utc.month - 1 + normalized_number
    return timestamp_utc.replace(
        year=month_index // 12,
        month=month_index % 12 + 1,
        day=1,
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
