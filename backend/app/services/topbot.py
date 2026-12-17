"""TopBot's MNQ practice preset and account-scoped preparation.

Tune TOPBOT_SETTINGS here; each new run applies these values. Stored configs
remain the execution/audit snapshots, rather than an operator-facing editor.
"""

from copy import deepcopy
import re

from sqlalchemy.orm import Session

from ..bot_schemas import BotConfigCreateIn, BotConfigUpdateIn
from ..models import BotConfig, BotRun
from .bot_service import (
    _require_owned_account,
    _require_projectx_trade_data_source,
    create_bot_config,
    update_bot_config,
)
from .projectx_client import ProjectXClient
from .topbot_session import RUNNER_CLOSE, RUNNER_OPEN, runner_open_time
from .topbot_strategy import normalize_params, require_configured


TOPBOT_SETTINGS = {
    "symbol": "MNQ",
    "strategy_type": "topbot_adaptive",
    "strategy_params": normalize_params(),
    "timeframe_unit": "minute",
    "timeframe_unit_number": 5,
    "lookback_bars": 300,
    "fast_period": 9,
    "slow_period": 21,
    "order_size": 1,
    "max_contracts": 1,
    "max_daily_loss": 500,
    "max_open_position": 1,
    "max_trades_per_day": 4,
    "allowed_contracts": ["MNQ", "F.US.MNQ"],
    "trading_start_time": RUNNER_OPEN.isoformat(timespec="minutes"),
    "trading_end_time": RUNNER_CLOSE.isoformat(timespec="minutes"),
    "cooldown_seconds": 60,
    "max_data_staleness_seconds": 2,
    "allow_market_depth": True,
}


def resolve_topbot_contract(client: ProjectXClient) -> str:
    """Select only the provider's active MNQ delivery, never a search near-match."""
    # Contract search matches display symbols (e.g. MNQU6), not symbol IDs.
    rows = client.search_contracts(search_text="MNQ", live=False)
    from .bot_service import _pick_market_contract
    row = _pick_market_contract(rows, root="MNQ")
    if row and re.fullmatch(r"CON\.F\.US\.MNQ\.[A-Z]\d{2}", str(row.get("id", ""))):
        return str(row["id"])
    raise ValueError("No active MNQ contract could be selected unambiguously from ProjectX. Try again when market data is available.")


def monitored_topbot(db: Session, *, user_id: str, account_id: int) -> BotConfig | None:
    """Show the active configuration or the one prepare_topbot will reuse on Start."""
    return (db.query(BotConfig)
            .filter_by(user_id=user_id, account_id=account_id, strategy_type="topbot_adaptive")
            .order_by(BotConfig.enabled.desc(), BotConfig.id)
            .first())


def prepare_topbot(
    db: Session, *, user_id: str, account_id: int, dry_run: bool, contract_id: str
) -> BotConfig:
    """Apply the preset only to a stopped bot belonging to this account.

    Lock existing configs before the account, matching start_bot_run's lock
    order. The account lock also serializes first-run creation requests.
    The caller starts the run in this same transaction.
    """
    if not re.fullmatch(r"CON\.F\.US\.MNQ\.[A-Z]\d{2}", contract_id):
        raise ValueError("TopBot requires an MNQ contract.")
    if not dry_run:
        require_configured()
        from .topbot_mathematical import require_live_worker
        require_live_worker()
    configs = (
        db.query(BotConfig)
        .filter(BotConfig.user_id == user_id, BotConfig.account_id == account_id)
        .order_by(BotConfig.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    account = _require_owned_account(db, user_id=user_id, account_id=account_id, lock_for_update=True)
    _require_projectx_trade_data_source(account)
    # Re-read after the account lock: a concurrent first-run request may have
    # inserted a config while this request waited for that lock.
    configs = (
        db.query(BotConfig)
        .filter(BotConfig.user_id == user_id, BotConfig.account_id == account_id)
        .order_by(BotConfig.id)
        .populate_existing()
        .all()
    )
    running = (
        db.query(BotRun.id)
        .filter(BotRun.user_id == user_id, BotRun.account_id == account_id, BotRun.status == "running")
        .first()
    )
    if running is not None or any(config.enabled for config in configs):
        raise ValueError("Stop automation on this account before starting a new TopBot run.")

    existing = next((config for config in configs if config.strategy_type == "topbot_adaptive"), None)
    values = deepcopy(TOPBOT_SETTINGS)
    # This account's explicit preferences survive Stop / Start and rolls.
    from .topbot_strategy import selected
    if existing is not None and selected(existing.strategy_params):
        opens = runner_open_time((existing.trading_start_time, existing.trading_end_time))
        values["trading_start_time"] = opens.isoformat(timespec="minutes")
        values["strategy_params"]["practice_auto_resume"] = existing.strategy_params.get("practice_auto_resume") is True
        values["strategy_params"]["daily_entry_limit_enabled"] = existing.strategy_params.get("daily_entry_limit_enabled") is not False
        saved = normalize_params(existing.strategy_params)
        from . import topbot_reclaim
        if topbot_reclaim.selected(saved):
            values["strategy_params"] = saved.copy()
            values["trading_start_time"] = "09:30"
        if saved.get("auto_roll_mnq"):
            values["strategy_params"]["auto_roll_mnq"] = True
        values["strategy_params"]["exit_mode"] = saved["exit_mode"]
        if "entry_contracts" in saved:
            contracts = saved["entry_contracts"]
            values["strategy_params"]["entry_contracts"] = contracts
            values.update(order_size=contracts, max_contracts=contracts, max_open_position=contracts)
        if "daily_pnl_limit" in saved:
            values["max_daily_loss"] = values["strategy_params"]["daily_pnl_limit"] = saved["daily_pnl_limit"]
        if "daily_loss_limit" in saved:
            values["max_daily_loss"] = values["strategy_params"]["daily_loss_limit"] = saved["daily_loss_limit"]
        for key in ("initial_stop_points", "take_profit_points", "imbalance_threshold",
                    "entry_imbalance_threshold", "persistence_seconds"):
            if key in saved:
                values["strategy_params"][key] = saved[key]
        if existing.strategy_params.get("imbalance_direction") == "following":
            values["strategy_params"]["imbalance_direction"] = "following"
    values.update(
        account_id=account_id, execution_mode="dry_run" if dry_run else "live",
        enabled=False, contract_id=contract_id,
    )
    if existing is not None:
        return update_bot_config(
            db, user_id=user_id, bot_config_id=existing.id, payload=BotConfigUpdateIn(**values)
        )
    # Names are unique per user, so include the account for automatic creation.
    return create_bot_config(
        db, user_id=user_id, payload=BotConfigCreateIn(name=f"TopBot {account_id}", **values)
    )
