"""Positive, expiring operator review plus a fresh ProjectX observation for entries."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import re
import socket
from time import monotonic

SETTING = "TOPSIGNAL_PRACTICE_APPROVALS"
DENIED = "Practice entry blocked. Verify the owner, account, personal device and copy settings."
_RESTRICTED = re.compile(r"XFA|LFA|EXPRESS|FUNDED|COMBINE|BROKERAGE|LIVE", re.I)


def review_config(config):
    """Only the MNQ wall runner can consume an interactive review."""
    if (config.strategy_type == "topbot_adaptive" and config.provider == "projectx"
            and config.execution_mode == "live" and config.symbol == "MNQ"
            and (config.strategy_params or {}).get("revision") == "qqq_wall_reclaim_v2"):
        return config.id
    return None


def reviewed_name(owner, account_id, *, config_id=None):
    """There is no default enrollment, including on a simulated account."""
    try:
        rows = json.loads(os.environ.get(SETTING, "[]"))
        if rows == [] and config_id is not None:
            from .practice_session import active_name
            return active_name(str(owner), account_id, config_id)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return None
        matches = [r for r in rows if r.get("account_id") == account_id]
        if len(matches) != 1:
            return None
        row = matches[0]
        name = row["provider_name"]
        now = datetime.now(timezone.utc)
        if (not owner or row["owner"] != str(owner) or type(row["account_id"]) is not int
                or not isinstance(name, str) or not name.strip() or _RESTRICTED.search(name)
                or row["host"].casefold() != socket.gethostname().casefold()
                or row["personal_device"] is not True or row["account_type"] != "practice"
                or row["copy_role"] != "none"
                or not datetime.fromisoformat(row["reviewed_at"]) <= now < datetime.fromisoformat(row["expires_at"])):
            return None
        return name
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return None


def contradicts_review(row):
    """Veto explicit contrary evidence. Account/search may omit copier metadata."""
    for key in ("accountType", "account_type", "accountClass", "account_class"):
        if key in row and str(row[key]).strip().lower() != "practice":
            return True
    for key in ("copyRole", "copy_role", "tradeCopierRole"):
        if key in row and row[key] not in ("none", "NONE"):
            return True
    return any(row.get(key) for key in (
        "isCopyLeader", "isCopyFollower", "copyLeaderId", "leaderAccountId", "followerAccountIds",
        "copyLinked", "copy_linked", "copyTradingEnabled", "copy_leader_id", "copy_follower_ids",
        "isFunded", "isLive", "automation_restricted",
    )) or any(row.get(key) is False for key in ("isPractice", "is_practice"))


@dataclass(frozen=True)
class PracticeApproval:
    owner: str
    account_id: int
    provider_name: str
    observed_at: float
    config_id: int | None = None

    def current(self, owner, account_id):
        return (self.owner == str(owner) and self.account_id == account_id
                and 0 <= monotonic() - self.observed_at <= 10
                and reviewed_name(owner, account_id, config_id=self.config_id) == self.provider_name)


def check_observation(account_id, name, accounts, observed_at):
    matches = [r for r in accounts if r.get("id") == account_id]
    if not name or len(matches) != 1:
        raise ValueError(DENIED)
    row = matches[0]
    if (row.get("name") != name or row.get("simulated") is not True
            or row.get("can_trade") is not True or row.get("status") != "ACTIVE"
            or row.get("is_visible") is False or contradicts_review(row)
            or not 0 <= monotonic() - observed_at <= 10):
        raise ValueError(DENIED)
    return row


def verify(owner, account_id, accounts, observed_at, *, config_id=None):
    name = reviewed_name(owner, account_id, config_id=config_id)
    row = check_observation(account_id, name, accounts, observed_at)
    # Existing environment reviews remain account scoped. Only interactive
    # reviews bind the fresh observation to one runner through final dispatch.
    if reviewed_name(owner, account_id) == name:
        config_id = None
    elif row.get("is_visible") is not True:
        raise ValueError(DENIED)
    approval = PracticeApproval(str(owner), account_id, name, observed_at, config_id)
    if not approval.current(owner, account_id):
        raise ValueError(DENIED)
    return approval


def probe(client, owner, account_id, *, config_id=None):
    if not reviewed_name(owner, account_id, config_id=config_id):
        raise ValueError(DENIED)
    started = monotonic()
    accounts = client.list_accounts(only_active_accounts=False)
    return verify(owner, account_id, accounts, started, config_id=config_id)
