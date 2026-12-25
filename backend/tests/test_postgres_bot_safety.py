"""Real-PostgreSQL acceptance checks; use a migrated disposable audit database."""
import json
import os
from time import monotonic
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from app import bot_worker
from app.bot_worker import BotWorkerRuntime, BotWorkerSettings
from app.db import SessionLocal, _build_engine_options


TEST_URL = os.getenv("TOPSIGNAL_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not TEST_URL, reason="Disposable PostgreSQL required for worker fencing and timeout acceptance")


@pytest.fixture
def postgres_sessions():
    url = make_url(TEST_URL)
    if not (url.database or "").startswith("topsignal_audit_"):
        pytest.fail("Use a disposable migrated database named topsignal_audit_*; never a trading database")
    engine = create_engine(TEST_URL, **_build_engine_options(TEST_URL))
    try:
        yield lambda: SessionLocal(bind=engine)
    finally:
        engine.dispose()


def test_postgres_application_transactions_bound_waits_and_recover(postgres_sessions):
    with postgres_sessions() as db:
        for setting, expected in [("statement_timeout", "30s"), ("lock_timeout", "5s"), ("idle_in_transaction_session_timeout", "1min")]:
            assert db.execute(text("select current_setting(:setting)"), {"setting": setting}).scalar_one() == expected
        db.execute(text("SET LOCAL statement_timeout = '50ms'"))
        with pytest.raises(DBAPIError):
            db.execute(text("select pg_sleep(0.2)"))
        db.rollback()
        assert db.execute(text("select 1")).scalar_one() == 1


def test_independent_watch_keeps_failed_exit_open_until_flat(postgres_sessions, tmp_path):
    from tools import recovery_watch as watch

    env = tmp_path / "audit.env"
    env.write_text(f"DATABASE_URL='{TEST_URL}'\n", encoding="utf-8")
    state = tmp_path / "receiver.json"
    delivered = []
    with postgres_sessions() as db:
        attempt = db.execute(text("""
            INSERT INTO bot_order_attempts(account_id,contract_id,execution_mode,side,size,status)
            VALUES (9001,'CON.F.US.MNQ.H27','live','BUY',1,'submitted') RETURNING id
        """)).scalar_one()

        def check(expected, status, *, order="submitted", mode="live", **details):
            request = json.dumps(dict(timeExit=dict(status=status, **details)))
            db.execute(text("""UPDATE bot_order_attempts SET raw_request=CAST(:request AS jsonb),
                status=:order,execution_mode=:mode WHERE id=:attempt"""),
                dict(request=request, order=order, mode=mode, attempt=attempt))
            db.commit()
            resolved = watch.execution(env)[1]
            assert resolved is expected
            checks = dict.fromkeys(watch.CHECKS, True)
            checks["exposure_resolved"] = resolved
            # Each observation reloads the durable receiver state as after a restart.
            watch.observe(state, dict(at=100, checks=checks), 100, delivered.append)

        try:
            check(True, "pending", remaining=1)
            check(True, "review", mode="dry_run")
            check(False, "pending", remaining=1, last_error="broker_flatten_unconfirmed")
            check(False, "pending", order="cancelled", reconciliation_error="read timed out")
            check(False, "review")
            check(False, "complete", order="submission_unknown")
            assert [event["state"] for event in delivered] == ["alert"]
            check(True, "accounting", outcome="verified_flat", last_error="Awaiting unambiguous broker exit fills")
            check(True, "complete", outcome="verified_flat")
            assert [(e["incident"], e["state"]) for e in delivered] == [
                ("exposure_resolved", "alert"), ("exposure_resolved", "recovered")]
        finally:
            db.rollback()
            db.execute(text("DELETE FROM bot_order_attempts WHERE id=:attempt"), dict(attempt=attempt))
            db.commit()


def test_postgres_two_workers_exclude_each_other_and_fence_expired_owner(postgres_sessions, monkeypatch):
    lease_name = "offline-audit-" + uuid4().hex
    monkeypatch.setattr(bot_worker, "_LEASE_NAME", lease_name)
    settings = BotWorkerSettings(enabled=True)
    workers = [BotWorkerRuntime(session_factory=postgres_sessions, client_factory=lambda **_: pytest.fail("No provider calls"), settings=settings) for _ in range(2)]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            won = list(pool.map(lambda worker: worker._acquire_or_renew_lease(), workers))
        assert sum(won) == 1
        owner = workers[won.index(True)]
        standby = workers[won.index(False)]
        with postgres_sessions() as db:
            # Model a valid historical lease, including its earlier heartbeat.
            # Expiring only expires_at violates the database safety constraint.
            db.execute(text("""
                update bot_runtime_leases
                set acquired_at = current_timestamp - interval '3 seconds',
                    heartbeat_at = current_timestamp - interval '2 seconds',
                    expires_at = current_timestamp - interval '1 second'
                where lease_name = :name
            """), {"name": lease_name})
            db.commit()
        assert standby._acquire_or_renew_lease() is True
        assert owner._acquire_or_renew_lease() is False
    finally:
        with postgres_sessions() as db:
            db.execute(text("delete from bot_runtime_leases where lease_name = :name"), {"name": lease_name})
            db.commit()


@pytest.mark.parametrize("table", ["accounts", "bot_configs"])
def test_emergency_lock_timeout_before_and_after_durable_intent(postgres_sessions, table):
    from app.models import AccountEmergencyAction
    from app.services import bot_service
    from test_bot_execution_safety import RecordingClient

    owner = str(uuid4())
    client = RecordingClient(positions=[dict(account_id=9001, contract_id="MNQ", signed_size=1)])
    with postgres_sessions() as db, postgres_sessions() as blocker:
        db.execute(text("INSERT INTO accounts(user_id,provider,external_id) VALUES (:u,'projectx','9001')"),
                   {"u": owner})
        db.execute(text("INSERT INTO bot_configs(user_id,account_id,name,contract_id,enabled) "
                        "VALUES (:u,9001,'emergency','MNQ',true)"), {"u": owner})
        db.commit()
        blocker.execute(text(f"SELECT id FROM {table} WHERE user_id=:u FOR UPDATE"), {"u": owner}).one()
        def invoke():
            return bot_service.emergency_flatten_account(db, user_id=owner, account_id=9001,
                client=client, confirm_broker_flatten=True)
        started = monotonic()
        if table == "accounts":
            with pytest.raises(bot_service.EmergencyIntentUnavailable):
                invoke()
            assert db.query(AccountEmergencyAction).filter_by(user_id=owner).count() == 0
        else:
            failed = invoke()
            assert not failed.confirmed_flat and failed.risk_block.code == "emergency_local_stop_blocked"
            action = db.query(AccountEmergencyAction).filter_by(user_id=owner).one()
            assert action.status == "pending" and action.result_payload["phase"] == "local_stop_blocked"
        assert monotonic() - started >= 4.9
        assert not client.close_position_calls and not client.cancel_order_calls
        blocker.rollback()
        recovered = invoke()
        assert recovered.confirmed_flat and len(client.close_position_calls) == 1
        if table == "bot_configs":
            assert recovered.audit_id == failed.audit_id and recovered.audit["attempt_count"] == 2
