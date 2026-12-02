"""Read-time interpretation of original recorder evidence. Standard-library only."""


def verified_split(records, start, end, quantity, entry):
    """A receipt-only prefix and its identified continuation in a broker-confirmed round trip."""
    if len(records) != 2 or not quantity or entry is None:
        return False
    early, tracked = sorted(records, key=lambda r: r.get("first_observed", 0))
    return (
        not early.get("identity")
        and bool(tracked.get("identity"))
        and "lifecycle_identity_uncertain" in early.get("reasons", [])
        and not {"backend_restart", "user_disconnected", "storage_failure", "queue_overflow"}.intersection(
            early["reasons"]
        )
        and early.get("ended") == tracked.get("first_observed")
        and early.get("ended") is not None
        and abs(early["first_observed"] - start) <= 1
        and abs(tracked["opened"] - start) <= 1
        and tracked["first_observed"] < end
        and tracked.get("ended") is not None
        and end - 1 <= tracked["ended"] <= end + 16
        and all(r["quantity"] == quantity and r["average_entry"] == entry for r in records)
    )


def copy_decisions(db, owner, account, contract, orders):
    """Require the follower's exact COPYORDER tag and the actual leader order in the same owner's archive."""
    import uuid

    result = []
    for order in dict.fromkeys(str(order) for order in orders):
        refs = db.execute(
            "SELECT DISTINCT leader,parent,side FROM trade_progress_copy_links WHERE owner=? AND contract=? "
            "AND ((account=? AND child=?) OR (leader=? AND parent=?))",
            (owner, contract, account, order, account, order),
        ).fetchall()
        if len(refs) != 1:
            continue
        leader, parent, side = refs[0]
        if not db.execute(
            "SELECT 1 FROM trade_progress_execution_events WHERE owner=? AND account=? AND contract=? "
            "AND kind='order' AND broker_id=? AND json_extract(payload,'$.fields.side')=? LIMIT 1",
            (owner, leader, contract, parent, side),
        ).fetchone():
            continue
        identity = str(uuid.uuid5(uuid.NAMESPACE_URL, f"topsignal/{owner}/{leader}/{contract}/{parent}"))
        result.append(
            dict(
                order_id=order,
                decision_id=identity,
                role="copy_leader" if account == leader else "copy_follower",
                leader_account=leader,
                leader_order=parent,
                source="broker_copy_order_tag",
            )
        )
    return result


def historical_dollars(sample):
    # Preserve the source observation; only the documented ENQ contract multiplier was missing.
    if sample and sample.get("dollar_issue") == "unknown_point_value" and sample.get("points") is not None:
        contract = sample.get("contract", "").split(".")
        if (
            contract[:4] == ["CON", "F", "US", "ENQ"]
            and len(contract) == 5
            and sample.get("quantity") is not None
        ):
            return dict(
                sample,
                point_value=20,
                unrealized_dollars=sample["points"] * sample["quantity"] * 20,
                dollar_issue=None,
                dollar_basis="derived_from_observed_points_and_NQ_multiplier",
            )
    return sample
