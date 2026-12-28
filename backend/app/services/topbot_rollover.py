"""Follow the active MNQ delivery for an explicitly opted-in practice run.

Provider reads precede execution locks. The only persisted changes are the
delivery, contract-specific runtime state and an atomic lifecycle decision.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
from time import monotonic

from ..bot_diagnostics import event as diagnostic
from ..models import BotConfig, BotDecision, BotOrderAttempt, BotRun
from . import bot_service as service, practice_accounts
from .projectx_client import ProjectXClientError
from .topbot_strategy import selected
from .topbot_time_exit import pending_exits

logger = logging.getLogger(__name__)
_DELIVERY = re.compile(r"CON\.F\.US\.MNQ\.([HMUZ])([0-9]{2})")
_QUARTERS = "HMUZ"


def next_delivery(contract: str) -> str | None:
    match = _DELIVERY.fullmatch(contract)
    if not match:
        return None
    month, year = match.groups()
    index = (_QUARTERS.index(month) + 1) % 4
    return f"CON.F.US.MNQ.{_QUARTERS[index]}{(int(year) + (index == 0)) % 100:02d}"


def active_delivery(client) -> str | None:
    rows = client.search_contracts(search_text="MNQ", live=False)
    row = service._pick_market_contract(rows, root="MNQ")
    if (not row or row.get("symbol_id") != "F.US.MNQ"
            or row.get("tick_size") != .25 or row.get("tick_value") != .5
            or not _DELIVERY.fullmatch(str(row["id"]))):
        return None
    return row["id"]


def _flat_practice(client, owner, account_id, config_id):
    try:
        approval = practice_accounts.probe(client, owner, account_id, config_id=config_id)
    except ValueError:
        return None
    # Read working orders before positions so a fill between reads blocks the roll.
    if (client.search_open_orders(account_id=account_id) == []
            and client.search_open_positions(account_id=account_id) == []):
        return approval
    return None


@dataclass(frozen=True)
class RollTarget:
    run_id: int
    config_id: int
    owner: str
    account_id: int
    contract: str
    version: tuple


def _commit_roll(db, target, delivery, token, deadline, authorized, approval):
    config = db.query(BotConfig).filter_by(id=target.config_id).with_for_update().one_or_none()
    run = db.query(BotRun).filter_by(id=target.run_id).with_for_update().one_or_none()
    if (token is None or not config or not run or not authorized(run, config) or run.dry_run
            or run.bot_config_id != config.id or str(run.user_id) != target.owner
            or str(config.user_id) != target.owner or run.account_id != target.account_id
            or config.account_id != target.account_id or config.provider != "projectx"
            or config.strategy_type != "topbot_adaptive" or not selected(config.strategy_params)
            or (approval.config_id is not None and approval.config_id != practice_accounts.review_config(config))
            or config.strategy_params.get("auto_roll_mnq") is not True
            or config.contract_id != target.contract or config.symbol != "MNQ"
            or service._bot_config_evaluation_snapshot(config) != target.version
            or not service._is_contract_allowed(config, contract_id=delivery, symbol=config.symbol)):
        return "configuration_changed_or_restricted"
    state = dict(run.raw_state)
    if state.get("practice_auto_resume_pending"):
        return "resume_pending"
    # Reuse the worker's final account, emergency, classification and lease
    # checks. No provider requests are made in this transaction.
    fence = service._ProviderMutationFence(db=db, token=token, user_id=target.owner,
        account_id=target.account_id, preflight_deadline=deadline)
    fence.require(entry=approval)
    attempts = db.query(BotOrderAttempt.id).filter_by(account_id=target.account_id, execution_mode="live")
    if (attempts.filter(BotOrderAttempt.status.in_(("pending", "submission_unknown"))).first()
            or pending_exits(db).filter_by(account_id=target.account_id).first()
            or service._recent_live_submission_count(db, user_id=target.owner, account_id=target.account_id)):
        return "order_reconciliation_pending"

    at = datetime.now(timezone.utc)
    change = {"previous_contract": target.contract, "contract_id": delivery, "at": at.isoformat()}
    config.contract_id = delivery
    config.updated_at = at
    state.pop("dom_episode_evaluated", None)
    if (state.get("instrument_pause") or {}).get("contract_id") == target.contract:
        state.pop("instrument_pause")
        state["phase"] = "idle"
    run.raw_state = {**state, "mnq_rollover": change}
    db.add(BotDecision(user_id=target.owner, bot_config_id=config.id, bot_run_id=run.id,
        account_id=target.account_id, contract_id=delivery, symbol="MNQ", decision_type="lifecycle",
        action="HOLD", reason=f"Automatic MNQ rollover from {target.contract} to {delivery}",
        raw_payload=change, created_at=at))
    db.commit()
    return "rolled"


@dataclass
class DeliveryMonitor:
    """One short-lived result per running bot. Never reuse a check after edits."""
    target: RollTarget | None = None
    retry_at: float = 0
    status: str = ""

    def entry_ready(self, target, client, session_factory, token, authorized):
        now = monotonic()
        if self.target == target and now < self.retry_at:
            return self.status == "current"
        deadline = now + service._LIVE_PREFLIGHT_MAX_DURATION_SECONDS
        delivery = None
        try:
            delivery = active_delivery(client)
            if monotonic() > deadline or delivery is None:
                result = "delivery_unverified"
            elif delivery == target.contract:
                result = "current"
            elif delivery != next_delivery(target.contract):
                result = "unexpected_delivery"
            elif (approval := _flat_practice(client, target.owner, target.account_id, target.config_id)) is None:
                result = "awaiting_flat_practice_account"
            elif active_delivery(client) != delivery:
                result = "delivery_changed"
            else:
                with session_factory() as db:
                    result = _commit_roll(db, target, delivery, token, deadline, authorized, approval)
        except service._ProviderMutationBlocked as exc:
            result = exc.block.code
        except ProjectXClientError:
            result = "provider_unavailable"

        # Confirm the first successful check and recovery in Bot logs too.
        # Repeated polls with the same result should stay quiet.
        if self.target != target or self.status != result:
            diagnostic(logger, "topbot_contract_rollover",
                       level=logging.INFO if result in {"current", "rolled"} else logging.WARNING,
                       bot_run_id=target.run_id, bot_config_id=target.config_id,
                       account_id=target.account_id, user_id=target.owner,
                       contract_id=target.contract, reason_code=result,
                       reason=f"ProjectX active MNQ delivery: {delivery or 'unverified'}")
        self.target, self.retry_at, self.status = target, now + 60, result
        # After a switch, drop the old cycle. The next one loads the new config,
        # subscription and profit guard before it can evaluate any entry.
        return result == "current"
