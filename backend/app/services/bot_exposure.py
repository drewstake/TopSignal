"""Bind an ordinary reduction to one observed ProjectX position."""
from dataclasses import dataclass
import math


def identifier(value):
    return str(value).strip() if value is not None else ""


def identity(positions, account_id, contract_id):
    rows = [r for r in positions if r.get("account_id") == account_id
            and r.get("contract_id") == contract_id]
    if not rows:
        return None
    if len(rows) != 1 or not identifier(rows[0].get("id")):
        raise ValueError("A single identifiable provider position is required for reduction.")
    row = rows[0]
    return {"id": identifier(row["id"]), "created": identifier(row.get("creation_timestamp"))}


@dataclass(frozen=True)
class CloseAuthority:
    account_id: int
    contract_id: str
    quantity: float
    position: dict | None
    exit_side: int
    entry_order_id: str | None = None

    def matches(self, positions, quantity):
        if not quantity:
            return not identity(positions, self.account_id, self.contract_id)
        return (quantity * self.quantity > 0 and abs(quantity) <= abs(self.quantity)
                and self.position is not None
                and identity(positions, self.account_id, self.contract_id) == self.position)

    def owns_child(self, row):
        if (row.get("account_id") != self.account_id or row.get("contract_id") != self.contract_id
                or not identifier(row.get("order_id")) or row.get("order_type") not in (1, 4)
                or row.get("side") != self.exit_side):
            return False
        position_id = identifier((row.get("raw_payload") or {}).get("positionId"))
        if position_id and self.position and self.position["id"] != position_id:
            return False
        if self.entry_order_id:
            return identifier(row.get("parent_order_id")) == self.entry_order_id
        return bool(self.position and position_id == self.position["id"])


def verify_entry_balance(client, entry, plan, authority, quantity, now, orders):
    """Require the tagged parent's executions less only its proven exits."""
    from .topbot_runner import _trades
    rows = _trades(client, entry, now)
    fills = [r for r in rows if identifier(r.get("order_id")) == authority.entry_order_id]
    if not fills:
        raise ValueError("Missing executions for the original entry. Reconcile before closing.")
    first = min(r["timestamp"] for r in fills)
    executions = [r for r in rows if r["timestamp"] >= first]
    # Trade/search also supplies a synthetic deduplication key when orderId
    # is absent. Such a key cannot establish ownership of a broker order.
    for row in executions:
        raw = row.get("raw_payload")
        if raw is not None and identifier(raw.get("orderId", raw.get("order_id"))) != identifier(row["order_id"]):
            raise ValueError("Execution has no authoritative broker order identity.")
    ids = [identifier(r.get("source_trade_id")) for r in executions]
    if len(executions) > 1 and (not all(ids) or len(ids) != len(set(ids))):
        raise ValueError("Missing or conflicting execution identities.")
    if any(not math.isfinite(r["size"]) or r["size"] <= 0 or not float(r["size"]).is_integer() for r in executions):
        raise ValueError("Invalid execution quantity.")
    filled = sum(r["size"] for r in fills)
    if any(r["side"] != entry.side for r in fills) or filled > entry.size:
        raise ValueError("Entry executions disagree with the authorized side or size.")
    if filled != entry.size:
        from .topbot_time_exit import _read_entry_order
        from . import bot_service
        terminal = _read_entry_order(bot_service, client, entry, now)
        if (not terminal or terminal.get("status") not in (2, 3, 4)
                or identifier(terminal.get("order_id")) != authority.entry_order_id
                or (terminal.get("raw_payload") or {}).get("fillVolume") != filled):
            raise ValueError("Partial entry has no matching terminal parent.")
    children = set(plan.get("child_order_ids", ()))
    children.update(identifier(r["order_id"]) for r in orders if authority.owns_child(r))
    exits = [r for r in executions if identifier(r.get("order_id")) != authority.entry_order_id]
    if exits and not all(identifier(r.get("order_id")) in children for r in exits):
        history = client.search_orders(account_id=entry.account_id, start=first, end=now)
        children.update(identifier(r["order_id"]) for r in history if authority.owns_child(r))
    opposite = "SELL" if entry.side == "BUY" else "BUY"
    if (any(r["side"] != opposite or identifier(r.get("order_id")) not in children for r in exits)
            or filled - sum(r["size"] for r in exits) != abs(quantity)):
        raise ValueError("Exposure cannot be reconciled to the original entry and its exits.")
    plan["child_order_ids"] = sorted(children)
    plan["remaining"] = abs(quantity)
