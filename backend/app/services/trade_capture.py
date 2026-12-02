"""Account-scoped decision plans and execution evidence for the passive recorder."""

from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import trade_progress_store as store


def recording_point_value(*, symbol, contract_id, point_value_by_symbol):
    from .instruments import resolve_point_value

    value = resolve_point_value(
        symbol=symbol, contract_id=contract_id, point_value_by_symbol=point_value_by_symbol
    )
    if value is None and str(contract_id).upper().startswith("CON.F.US.ENQ."):
        return point_value_by_symbol.get("NQ")
    return value


class EntryPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)
    decision_id: UUID
    role: Literal["manual", "copy_leader", "copy_follower"]
    contract: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    side: Literal["BUY", "SELL"]
    setup: str = Field(min_length=1, max_length=100)
    quantity: int = Field(gt=0, le=10000)
    entry: float = Field(gt=0)
    stop: float = Field(gt=0)
    target: float = Field(gt=0)
    daily_loss_room: float | None = Field(default=None, ge=0)
    drawdown_room: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_prices(self):
        ordered = (
            self.stop < self.entry < self.target
            if self.side == "BUY"
            else self.target < self.entry < self.stop
        )
        if not ordered:
            raise ValueError("Stop and target must bracket the intended entry for this side.")
        return self


def save_plan(owner, account, plan, point_value):
    store.verify_destination()
    at = store.now()
    fields = plan.model_dump(mode="json")
    risk = abs(plan.entry - plan.stop) * plan.quantity * point_value if point_value is not None else None
    fields.update(initial_risk_usd=risk, point_value=point_value)
    with store.connect(write=True) as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM trade_progress_scopes WHERE owner=? AND account=? AND enabled=1", (owner, account)
        ).fetchone():
            raise ValueError("Enable recording on this account first.")
        previous = db.execute(
            "SELECT payload FROM trade_progress_plans WHERE owner=? AND account=? AND decision=?",
            (owner, account, fields["decision_id"]),
        ).fetchone()
        if previous:
            prior = json.loads(previous[0])
            if any(prior[k] != v for k, v in plan.model_dump(mode="json").items()):
                raise ValueError("This account already has a different plan for this decision.")
            return prior
        if db.execute(
            "SELECT 1 FROM trade_progress_plans WHERE owner=? AND account=? AND contract=? "
            "AND side=? AND closed_at>? AND entry_trade IS NULL",
            (owner, account, plan.contract, plan.side, at),
        ).fetchone():
            raise ValueError("Cancel the pending plan for this contract and side first.")
        db.execute(
            "INSERT INTO trade_progress_plans VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                owner,
                account,
                fields["decision_id"],
                plan.contract,
                plan.side,
                at,
                at + 3600,
                None,
                None,
                store.encode(fields),
            ),
        )
    return fields


def pending_plans(owner, account):
    if not store.location().exists():
        return []
    with store.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='trade_progress_plans'").fetchone():
            return []
        return [
            dict(json.loads(r[0]), expires_at=r[1])
            for r in db.execute(
                "SELECT payload,closed_at FROM trade_progress_plans WHERE owner=? AND account=? "
                "AND closed_at>? AND entry_trade IS NULL ORDER BY created",
                (owner, account, store.now()),
            )
        ]


def cancel_plan(owner, account, decision):
    with store.connect(write=True) as db:
        db.execute(
            "UPDATE trade_progress_plans SET closed_at=min(closed_at,?) WHERE owner=? AND account=? "
            "AND decision=? AND entry_trade IS NULL",
            (store.now(), owner, account, str(decision)),
        )


def reconcile_plans(owner, account, events):
    if not events or not store.location().exists():
        return
    # Only authenticated history binds an intention to a non-void opening leg.
    # A late correction or an earlier fill must be able to replace the initial match.
    start = min(e["timestamp"].timestamp() for e in events)
    end = max(e["timestamp"].timestamp() for e in events)
    with store.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='trade_progress_plans'").fetchone():
            return
        plans = list(
            db.execute(
                "SELECT * FROM trade_progress_plans WHERE owner=? AND account=? "
                "AND created<=? AND closed_at>=?",
                (owner, account, end, start),
            )
        )
    for plan in plans:
        eligible = [
            e
            for e in events
            if not e.get("voided")
            and e["pnl"] is None
            and e["contract_id"] == plan["contract"]
            and e["side"] == plan["side"]
            and plan["created"] <= e["timestamp"].timestamp() < plan["closed_at"]
        ]
        candidate = min(eligible, key=lambda e: (e["timestamp"], str(e["source_trade_id"])), default=None)
        previous_seen = any(str(e["source_trade_id"]) == plan["entry_trade"] for e in events)
        if candidate is None and not previous_seen:
            continue
        when = candidate["timestamp"].timestamp() if candidate else None
        if (
            plan["entry_ts"] is not None
            and not previous_seen
            and when is not None
            and plan["entry_ts"] <= when
        ):
            continue
        key = str(candidate["source_trade_id"]) if candidate else None
        if key != plan["entry_trade"] or when != plan["entry_ts"]:
            with store.connect(write=True) as db:
                db.execute(
                    "UPDATE trade_progress_plans SET entry_trade=?,entry_ts=? WHERE owner=? AND account=? "
                    "AND decision=? AND closed_at=? AND entry_trade IS ?",
                    (key, when, owner, account, plan["decision"], plan["closed_at"], plan["entry_trade"]),
                )


def compare_recorded_fills(owner, account, start, end, events):
    if not store.location().exists():
        return None
    with store.connect() as db:
        changes = [
            (r[0], bool(r[1]))
            for r in db.execute(
                "SELECT changed_at,enabled FROM trade_progress_enrollment_changes WHERE owner=? AND account=? "
                "AND changed_at<=? ORDER BY changed_at,id",
                (owner, account, end),
            )
        ]
        if not changes:
            return None
        live = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT payload FROM trade_progress_fills WHERE owner=? AND account=? AND ts BETWEEN ? AND ?",
                (owner, account, start, end),
            )
        ]

    def enrolled(ts):
        return next((enabled for at, enabled in reversed(changes) if at <= ts), False)

    actual = {str(e["source_trade_id"]): e for e in events if enrolled(e["timestamp"].timestamp())}
    observed = {r["trade_id"]: r for r in live if enrolled(r["ts"])}
    differing = [
        k
        for k in actual.keys() & observed.keys()
        if actual[k]["contract_id"] != observed[k]["contract"]
        or actual[k].get("price") != observed[k].get("price")
        or actual[k].get("size") != observed[k].get("quantity")
        or str(actual[k].get("order_id")) != str(observed[k].get("order_id"))
        or abs(actual[k]["timestamp"].timestamp() - observed[k]["ts"]) > 0.000001
        or actual[k].get("fees") != observed[k].get("fees")
        or actual[k].get("commissions") != observed[k].get("commissions")
        or actual[k].get("pnl") != observed[k].get("realized_dollars")
        or bool(actual[k].get("voided")) != bool(observed[k].get("voided"))
        or observed[k].get("revision_conflict")
    ]
    missing = sorted(actual.keys() - observed.keys())
    extra = sorted(observed.keys() - actual.keys())
    return dict(
        broker=len(actual),
        live=len(observed),
        missing_live=len(missing),
        live_only=len(extra),
        differing=len(differing),
        missing_ids=missing[:25],
        live_only_ids=extra[:25],
        differing_ids=sorted(differing)[:25],
        through=end,
    )


def fill_status(owner, account):
    from . import trade_history_sync as history

    if history.path().exists():
        with history.state() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='fill_checks'").fetchone():
                row = db.execute(
                    "SELECT report,day FROM fill_checks WHERE owner=? AND account=? AND "
                    "(json_extract(report,'$.broker')>0 OR json_extract(report,'$.live')>0) "
                    "ORDER BY day DESC LIMIT 1",
                    (owner, account),
                ).fetchone()
                if row:
                    return dict(json.loads(row[0]), utc_day=row[1])
    return None


def user_event(payload, account, kind):
    """Read the entity from a flat or wrapped account event. Reject conflicting scopes."""
    item = payload
    scopes = []
    for _ in range(5):
        scope = item.get("accountId", item.get("account_id"))
        if scope is not None:
            scopes.append(str(scope))
        child = next(
            (item[k] for k in ("data", "payload", kind, "result") if isinstance(item.get(k), dict)), None
        )
        if child is None:
            break
        item = child
    if not scopes or any(s != str(account) for s in scopes):
        return None
    return dict(item, accountId=account)


ORDER_FIELDS = (
    "id",
    "contractId",
    "creationTimestamp",
    "updateTimestamp",
    "status",
    "type",
    "side",
    "size",
    "limitPrice",
    "stopPrice",
    "trailPrice",
    "fillVolume",
    "filledPrice",
    "customTag",
    "parentOrderId",
    "linkedOrderId",
    "trailDistance",
)


def execution_event(kind, payload, ts, received, quote, source="live_broker_event", submission_quote=None):
    fields = (
        {k: payload[k] for k in ORDER_FIELDS if k in payload}
        if kind == "order"
        else {
            k: payload[k]
            for k in ("id", "orderId", "contractId", "creationTimestamp", "price", "size", "side", "voided")
            if k in payload
        }
    )
    digest = hashlib.sha256(
        json.dumps([source, fields], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return (
        payload["contractId"],
        kind,
        str(payload["id"]),
        digest,
        ts,
        received,
        store.encode(dict(fields=fields, bbo=quote, submission_bbo=submission_quote, source=source)),
    )


def write_execution_events(db, records):
    db.executemany("INSERT OR IGNORE INTO trade_progress_execution_events VALUES(?,?,?,?,?,?,?,?,?)", records)
    for owner, account, contract, kind, order_id, _, _, _, encoded in records:
        if kind != "order":
            continue
        fields = json.loads(encoded)["fields"]
        match = re.fullmatch(r"COPYORDER-(\d{1,18})-(\d{1,18})-(\d{1,18})", str(fields.get("customTag", "")))
        if match and int(match[3]) == account and int(match[2]) != account and fields.get("side") in (0, 1):
            db.execute(
                "INSERT OR IGNORE INTO trade_progress_copy_links VALUES(?,?,?,?,?,?,?)",
                (owner, account, contract, order_id, int(match[2]), match[1], fields["side"]),
            )


def recover_order_snapshot(client, owner, account, start, end, events, comparison):
    """Recover reported order states for recent traded contracts. A REST snapshot has no historical BBO."""
    from . import trade_history_sync as history

    if not comparison or not comparison["broker"] or (datetime.now(timezone.utc) - end).days > 2:
        return
    day = start.date().isoformat()
    signature = hashlib.sha256(
        store.encode(sorted(str(e["source_trade_id"]) for e in events)).encode()
    ).hexdigest()
    at = store.now()
    with history.state() as db:
        last = db.execute(
            "SELECT * FROM order_history_checks WHERE owner=? AND account=? AND day=?", (owner, account, day)
        ).fetchone()
    if last and last["signature"] == signature and (last["state"] == "observed" or last["retry"] > at):
        return
    state = "observed"
    try:
        orders = client.search_orders(account_id=account, start=start, end=end)
        contracts = {e["contract_id"] for e in events}
        records = []
        for order in orders[:2000]:
            ts = order["update_timestamp"] or order["creation_timestamp"]
            payload = user_event(order["raw_payload"], account, "order")
            if ts and payload and payload.get("contractId") in contracts and payload.get("id") is not None:
                records.append(
                    (
                        owner,
                        account,
                        *execution_event(
                            "order", payload, ts.timestamp(), at, None, source="broker_order_history"
                        ),
                    )
                )
        if records:
            with store.connect(write=True) as db:
                write_execution_events(db, records)
        if len(orders) >= 2000:
            state = "partial"
    except Exception as exc:
        state = type(exc).__name__
    with history.state(write=True) as db:
        db.execute(
            "INSERT OR REPLACE INTO order_history_checks VALUES(?,?,?,?,?,?)",
            (owner, account, day, signature, state, at + 1800),
        )


def linked_timeline(owner, account, records, start, end, after, limit=5000):
    """Present broker-bounded fragments together. Keep every gap and original sample ID."""
    from trade_path_evidence import historical_dollars

    ids = [r["id"] for r in records]
    where = "position IN (" + ",".join("?" for _ in ids) + ") AND ts BETWEEN ? AND ?"
    params = (*ids, start, end)
    with store.connect() as db:
        page = db.execute(
            f"SELECT id,payload FROM trade_progress_samples WHERE {where} AND id>? ORDER BY id LIMIT ?",
            (*params, after, limit + 1),
        ).fetchall()
        samples = [dict(historical_dollars(json.loads(r[1])), id=r[0]) for r in page[:limit]]
        extremes = {}
        for key, order in (("best", "DESC"), ("worst", "ASC")):
            row = db.execute(
                f"SELECT payload FROM trade_progress_samples WHERE {where} "
                "AND json_extract(payload,'$.points') IS NOT NULL AND json_extract(payload,'$.mark_timestamp') BETWEEN ? AND ? "
                f"ORDER BY json_extract(payload,'$.points') {order} LIMIT 1",
                (*params, start, end),
            ).fetchone()
            candidates = [historical_dollars(json.loads(row[0]))] if row else []
            candidates.extend(
                historical_dollars(r[key]) for r in records if r.get(key) and start <= r[key]["ts"] <= end
            )
            extremes[key] = (max if key == "best" else min)(
                candidates, key=lambda s: s["points"], default=None
            )
    for sample in samples:
        if sample.get("points") is not None and not start <= sample["mark_timestamp"] <= end:
            sample.update(points=None, unrealized_dollars=None, issue="mark_outside_broker_interval")
    position = dict(
        records[0],
        id=ids[0],
        opened=start,
        ended=end,
        first_observed=min(r["first_observed"] for r in records),
        reasons=sorted({v for r in records for v in r["reasons"]}),
        **extremes,
    )
    return dict(
        position=position,
        samples=samples,
        coverage="partial",
        source="live_observation",
        fragment_ids=ids,
        next_cursor=page[limit - 1][0] if len(page) > limit else None,
        fills=[],
        fills_truncated=False,
    )


def execution_review(owner, account, contract, legs, start, end):
    fills = [
        {
            "trade_id": str(r.source_trade_id),
            "order_id": str(r.order_id),
            "ts": r.trade_timestamp.replace(tzinfo=timezone.utc).timestamp()
            if r.trade_timestamp.tzinfo is None
            else r.trade_timestamp.timestamp(),
            "side": r.side,
            "quantity": float(r.size),
            "price": float(r.price),
            "realized_dollars": float(r.pnl) if r.pnl is not None else None,
            "source": "broker_history",
        }
        for r in legs
    ]
    result = dict(
        fills=fills,
        orders=[],
        plans=[],
        broker_decisions=[],
        missing_live_fill_ids=[],
        live_checked=False,
        truncated=False,
    )
    if not fills or not store.location().exists():
        return result
    with store.connect() as db:
        keys = [f["trade_id"] for f in fills]
        ids = ",".join("?" for _ in keys)
        found = {
            r[0]
            for r in db.execute(
                f"SELECT trade FROM trade_progress_fills WHERE owner=? AND account=? AND trade IN ({ids})",
                (owner, account, *keys),
            )
        }
        result.update(live_checked=True, missing_live_fill_ids=[k for k in keys if k not in found])
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='trade_progress_execution_events'"
        ).fetchone():
            return result
        from trade_path_evidence import copy_decisions

        result["broker_decisions"] = copy_decisions(
            db, owner, account, contract, [f["order_id"] for f in fills if f["realized_dollars"] is None]
        )
        order_ids = {f["order_id"] for f in fills}
        events = db.execute(
            "SELECT kind,broker_id,ts,received,payload FROM trade_progress_execution_events "
            "WHERE owner=? AND account=? AND contract=? AND ts BETWEEN ? AND ? ORDER BY ts,received LIMIT 1001",
            (owner, account, contract, start, end),
        ).fetchall()
        # Include submission/amendments to the exact filled orders made before entry.
        prior = db.execute(
            "SELECT kind,broker_id,ts,received,payload FROM trade_progress_execution_events "
            "WHERE owner=? AND account=? AND contract=? AND kind='order' AND broker_id IN ("
            + ",".join("?" for _ in order_ids)
            + ") AND (ts<? OR ts>?) ORDER BY ts DESC LIMIT 1001",
            (owner, account, contract, *order_ids, start, end),
        ).fetchall()
        result["truncated"] = len(events) > 1000 or len(prior) > 1000
        for r in sorted([*prior[:1000], *events[:1000]], key=lambda event: (event["ts"], event["received"])):
            evidence = json.loads(r["payload"])
            if r["kind"] == "order":
                result["orders"].append(dict(ts=r["ts"], received=r["received"], **evidence))
            elif r["broker_id"] in keys:
                for f in fills:
                    if f["trade_id"] == r["broker_id"] and evidence.get("bbo"):
                        f["bbo"] = evidence["bbo"]
        result["plans"] = [
            dict(json.loads(r[0]), recorded_at=r[1], entry_trade=r[2])
            for r in db.execute(
                f"SELECT payload,created,entry_trade FROM trade_progress_plans WHERE owner=? AND account=? AND entry_trade IN ({ids})",
                (owner, account, *keys),
            )
        ]
    return result
