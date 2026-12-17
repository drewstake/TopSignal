"""Session loss attribution for the flat-to-flat, single-MNQ wall strategy."""

from dataclasses import dataclass
from datetime import datetime
import math

from ..models import BotOrderAttempt
from .trading_day import as_utc, trading_day_bounds_utc, trading_day_date


@dataclass(frozen=True)
class Entry:
    contract: str
    side: str
    required: bool
    exit_order: str | None
    fill_id: str | None
    exit_fill_id: str | None


@dataclass(frozen=True)
class WallLoss:
    account_id: int
    config_id: int
    start: datetime
    entries: dict[str, Entry]

    @classmethod
    def load(cls, db, owner, account_id, config_id, now, *, exclude=None):
        """Read the bot's actual broker submissions across runs and deliveries."""
        start, end = trading_day_bounds_utc(trading_day_date(now))
        attempts = db.query(BotOrderAttempt).filter(
            BotOrderAttempt.user_id == owner, BotOrderAttempt.account_id == account_id,
            BotOrderAttempt.bot_config_id == config_id, BotOrderAttempt.execution_mode == "live",
            BotOrderAttempt.created_at >= start, BotOrderAttempt.created_at <= end,
            BotOrderAttempt.status.in_(("submitted", "cancelled", "pending", "submission_unknown")),
        )
        if exclude is not None:
            # The final preflight already has a pending row for the unsent order.
            attempts = attempts.filter(BotOrderAttempt.id != exclude)
        entries = {}
        for attempt in attempts:
            plan = (attempt.raw_request or {}).get("timeExit") or {}
            runner = plan.get("runner")
            if attempt.status == "cancelled" and runner and runner.get("stats_status") == "not_filled":
                continue
            order = str(attempt.provider_order_id or "").strip()
            if (not order or order in entries or attempt.status in ("pending", "submission_unknown")
                    or not isinstance(runner, dict) or attempt.side not in ("BUY", "SELL") or attempt.size != 1
                    or str(runner.get("entry_order_id", order)) != order):
                raise ValueError("Cannot verify the wall bot's entry order")
            entries[order] = Entry(
                attempt.contract_id, attempt.side, attempt.status == "submitted" or bool(runner.get("entry_at")),
                runner.get("exit_order_id"), runner.get("entry_fill_id"), runner.get("exit_fill_id"),
            )
        return cls(account_id, config_id, start, entries)

    def pnl(self, fills, positions, now):
        """Use the same validated, fee-adjusted broker rows as account P&L.

        A bracket or manual flatten has its own order ID. Attribute that close
        to the verified opening order only while it owns the entire contract.
        Missing fills and mixed inventory must block new entries.
        """
        if trading_day_bounds_utc(trading_day_date(now))[0] != self.start:
            raise ValueError("Wall loss observation crossed sessions")
        if not self.entries:
            return 0.0
        contracts = {entry.contract for entry in self.entries.values()}
        seen, active, manual = set(), {}, {}
        amounts = []
        for row, net in sorted(fills, key=lambda pair: as_utc(pair[0]["timestamp"])):
            order = str(row.get("order_id") or "").strip()
            contract = row.get("contract_id")
            entry = self.entries.get(order)
            if entry is None and contract not in contracts:
                continue
            if row["account_id"] != self.account_id or not order or row.get("side") not in ("BUY", "SELL"):
                raise ValueError("Unidentified execution in wall loss history")
            size = row.get("size")
            if type(size) not in (int, float) or not math.isfinite(size) or size <= 0:
                raise ValueError("Invalid execution quantity")
            signed = size if row["side"] == "BUY" else -size
            fill_id = str(row.get("source_trade_id") or "")
            if entry is not None:
                # The client synthesizes a deduplication key when a broker
                # order ID is absent. That key cannot prove bot ownership.
                raw = row.get("raw_payload")
                if raw is not None and str(raw.get("orderId") or raw.get("order_id") or "").strip() != order:
                    raise ValueError("Missing broker order identity")
                if (entry.contract != contract or entry.side != row["side"] or size != 1 or net is not None
                        or order in seen or active or manual.get(contract)
                        or (entry.fill_id and str(entry.fill_id) != fill_id)):
                    raise ValueError("Ambiguous wall entry fill")
                seen.add(order)
                active[contract] = (entry, signed, as_utc(row["timestamp"]), row.get("price"))
            elif contract in active:
                entry, quantity, opened, _ = active.pop(contract)
                if (net is None or signed != -quantity or as_utc(row["timestamp"]) <= opened
                        or (entry.exit_order and str(entry.exit_order) != order)
                        or (entry.exit_fill_id and str(entry.exit_fill_id) != fill_id)):
                    raise ValueError("Ambiguous wall exit or mixed position")
                amounts.append(net)
            else:
                manual[contract] = manual.get(contract, 0) + signed
        if any(entry.required and order not in seen for order, entry in self.entries.items()):
            raise ValueError("Submitted wall entry missing from broker history")
        for contract, (entry, quantity, _, price) in active.items():
            matches = [(p, mark) for p, mark in positions if p["contract_id"] == contract]
            if entry.exit_order or len(matches) != 1:
                raise ValueError("Open wall fill does not match broker position")
            position, unrealized = matches[0]
            average = position.get("average_price")
            if (position["account_id"] != self.account_id or float(position["signed_size"]) != quantity
                    or (average is not None and float(average) != price)):
                raise ValueError("Open wall position changed")
            amounts.append(unrealized)
        return math.fsum(amounts)
