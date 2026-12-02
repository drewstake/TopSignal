from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from app.services import trade_capture as capture, trade_progress_store as store
from app.services.trade_progress import ProgressEngine
from app.services.trade_capture import recording_point_value
from trade_path_evidence import historical_dollars, verified_split


def test_wrapped_fill_order_and_position_keep_identity_and_pre_event_book(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    contract = "CON.F.US.ENQ.Z26"
    start = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
    e = ProgressEngine("a", 1, {"NQ": 20}, clock=lambda: start)
    e.connection("user", True, start)
    e.connection("market", True, start)
    e.snapshot([], start, start)
    payload = dict(
        accountId=1, id=9, contractId=contract, creationTimestamp=start, size=2, type=2, averagePrice=100
    )
    e.position({"data": payload}, start)
    e.snapshot([payload], start + 1, start + 2)
    assert e.active[contract]["provider_id"] == "9"
    assert e.active[contract]["point_value"] == 20

    def iso(ts):
        return datetime.fromtimestamp(ts, timezone.utc).isoformat()

    for offset, bid in ((0.1, 100), (0.4, 110)):
        e.quote(
            dict(contractId=contract, bestBid=bid, bestAsk=bid + 0.25, timestamp=iso(start + offset)),
            start + offset,
        )
    order = dict(
        id=5, accountId=1, contractId=contract, status=1, stopPrice=104, creationTimestamp=iso(start + 0.2)
    )
    e.order({"data": order}, start + 0.5)
    e.order({"accountId": 2, "data": order}, start + 0.6)
    e.order({"data": dict(order, updateTimestamp=iso(start + 0.6), status=3)}, start + 0.6)
    fill = dict(order, id=7, orderId=5, size=2, price=100, creationTimestamp=iso(start + 0.2))
    e.fill({"data": fill}, start + 0.5)
    e.flush()
    leg = SimpleNamespace(
        source_trade_id="7",
        order_id="5",
        trade_timestamp=datetime.fromtimestamp(start + 0.2, timezone.utc),
        side="SELL",
        size=2,
        price=100,
        pnl=None,
    )
    review = capture.execution_review("a", 1, contract, [leg], start, start + 1)
    assert [o["fields"]["status"] for o in review["orders"]] == [1, 3]
    assert review["fills"][0]["bbo"]["bid"] == 100
    assert review["missing_live_fill_ids"] == []
    assert not capture.execution_review("b", 1, contract, [leg], start, start + 1)["orders"]


def test_plan_is_predeclared_scoped_idempotent_and_binds_earliest_eligible_fill(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(store, "verify_destination", lambda: None)
    store.enroll("owner", 1, True)
    store.enroll("owner", 2, True)
    now = store.now()
    plan = capture.EntryPlan(
        decision_id=uuid4(),
        role="copy_leader",
        contract="NQ",
        side="BUY",
        setup="pullback",
        quantity=2,
        entry=100,
        stop=98,
        target=105,
        daily_loss_room=500,
    )
    one = capture.save_plan("owner", 1, plan, 20)
    assert one["initial_risk_usd"] == 80 and capture.save_plan("owner", 1, plan, 20) == one
    capture.save_plan("owner", 2, plan.model_copy(update={"role": "copy_follower"}), 20)

    def leg(key, offset):
        return dict(
            source_trade_id=key,
            contract_id="NQ",
            side="BUY",
            pnl=None,
            timestamp=datetime.fromtimestamp(now + offset, timezone.utc),
        )

    capture.reconcile_plans("owner", 1, [leg("too_early", -10), leg("later", 2), leg("first", 1)])
    capture.reconcile_plans("owner", 1, [dict(leg("first", 1), voided=True), leg("later", 2)])
    assert not capture.pending_plans("owner", 1)
    assert len(capture.pending_plans("owner", 2)) == 1
    with store.connect() as db:
        assert (
            db.execute("SELECT entry_trade FROM trade_progress_plans WHERE account=1").fetchone()[0]
            == "later"
        )
    capture.cancel_plan("owner", 2, plan.decision_id)
    assert not capture.pending_plans("owner", 2)


def test_historical_split_requires_exact_continuity_and_preserves_nulls():
    early = dict(
        identity=None,
        reasons=["lifecycle_identity_uncertain"],
        first_observed=100.1,
        ended=110,
        quantity=-2,
        average_entry=100,
    )
    tracked = dict(identity="p", first_observed=110, opened=100.1, ended=130, quantity=-2, average_entry=100)
    assert verified_split([early, tracked], 100, 129, -2, 100)
    assert not verified_split([early, dict(tracked, first_observed=112)], 100, 129, -2, 100)
    assert not verified_split([early, tracked, tracked], 100, 129, -2, 100)
    sample = dict(points=-1.5, quantity=2, contract="CON.F.US.ENQ.Z26", dollar_issue="unknown_point_value")
    assert historical_dollars(sample)["unrealized_dollars"] == -60
    assert historical_dollars(dict(sample, points=None))["dollar_issue"] == "unknown_point_value"
    assert (
        recording_point_value(symbol=None, contract_id=sample["contract"], point_value_by_symbol={"NQ": 20})
        == 20
    )


def test_provider_copy_links_require_the_matching_owned_leader_order(tmp_path, monkeypatch):
    from trade_path_evidence import copy_decisions

    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))

    def order(a, i, tag):
        return (
            "a",
            a,
            *capture.execution_event("order", dict(id=i, contractId="NQ", side=1, customTag=tag), 1, 1, None),
        )

    with store.connect(write=True) as db:
        capture.write_execution_events(
            db, [order(2, 44, "COPYORDER-33-1-2"), order(3, 55, "COPYORDER-33-1-2")]
        )
        assert not copy_decisions(db, "a", 2, "NQ", ["44"])
        capture.write_execution_events(db, [order(1, 33, None)])
        follower = copy_decisions(db, "a", 2, "NQ", ["44"])[0]
        leader = copy_decisions(db, "a", 1, "NQ", ["33"])[0]
        assert follower["role"] == "copy_follower" and leader["role"] == "copy_leader"
        assert follower["decision_id"] == leader["decision_id"]
        assert not copy_decisions(db, "a", 3, "NQ", ["55"])
        assert not copy_decisions(db, "b", 2, "NQ", ["44"])


def test_fill_comparison_counts_only_time_enrolled(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(store, "verify_destination", lambda: None)
    store.enroll("a", 1, True)
    now = store.now()

    def event(key, at):
        return dict(source_trade_id=key, timestamp=datetime.fromtimestamp(at, timezone.utc))

    result = capture.compare_recorded_fills(
        "a", 1, now - 2, now + 2, [event("before", now - 1), event("after", now + 1)]
    )
    assert result["missing_ids"] == ["after"] and result["broker"] == 1


def test_separate_account_argument_only_reaches_its_recorder(tmp_path, monkeypatch):
    from app.services.trade_progress_recorder import AccountRecorder

    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    worker = AccountRecorder("owner", 1, {}, lambda: None)
    runner = worker.runtime.runner
    for args in [[2, {"data": {"id": 7}}], [1, {"accountId": 2, "id": 7}], [1, {"data": {"id": 7}}]]:
        runner._dispatch_signalr_invocation("user", dict(target="gatewayusertrade", arguments=args))
    assert worker.queue.qsize() == 1
    kind, payload, _ = worker.queue.get_nowait()
    assert kind == "fill" and capture.user_event(payload, 1, "trade") == {"id": 7, "accountId": 1}
