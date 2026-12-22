"""Loopback only. Measure a confirmed wall through the first worker recheck."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import statistics
from threading import Thread
from time import monotonic, perf_counter, sleep
from types import SimpleNamespace
from urllib import request

import pytest

from test_bot_worker import session_factory, _runtime, _seed_run
from test_projectx_deadline import tls_contexts, client_at, reply
import test_topbot_reclaim as fixture
import app.bot_worker as worker
from app.models import BotConfig, BotRun
from app.services import projectx_client, projectx_transport, topbot_reclaim as wall, topbot_time_exit
from app.services.topbot_depth import feed


@contextmanager
def broker(monkeypatch, tls_contexts, respond, *, setup_ms=0):
    server_context, trusted = tls_contexts
    monkeypatch.setattr(request, "getproxies", lambda: {})
    monkeypatch.setattr(projectx_client, "_TOKEN_CACHE_BY_KEY", {})
    # Trust only this test's loopback certificate on both transports.
    monkeypatch.setattr("ssl._create_default_https_context", lambda **kwargs: trusted)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.client_address[1], data.get("accountId")))
            try:
                if self.path == "/api/Auth/loginKey":
                    reply(self, {"token": "fixture", "expiresInSeconds": 3600})
                else:
                    respond(self)
            except OSError:
                pass

        def setup(self):
            super().setup()
            if setup_ms:
                sleep(setup_ms / 1000)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = server_context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, args=(.01,))
        thread.start()
        try:
            yield f"https://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join(2)


@pytest.mark.parametrize("reuse", [False, True], ids=["fresh", "reuse"])
def test_wall_worker_latency(session_factory, monkeypatch, tls_contexts, reuse):
    repeats = int(os.getenv("WALL_BENCH_SAMPLES", "0"))
    setup_ms, read_ms = (75, 40) if repeats else (0, 0)

    def respond(handler):
        if read_ms:
            sleep(read_ms / 1000)
        reply(handler, {"success": True, "positions": [], "trades": []})

    _seed_run(session_factory, account_id=9001, dry_run=False)
    with session_factory() as db:
        config = db.get(BotConfig, 1)
        config.strategy_type = "topbot_adaptive"
        config.contract_id = fixture.CONTRACT_ID
        config.strategy_params = dict(fixture.PARAMS, auto_roll_mnq=False)
        db.commit()
    monkeypatch.setattr(fixture, "USER_A", "user-a")
    monkeypatch.setattr(worker, "_background_live_execution_enabled", lambda: True)
    monkeypatch.setattr(feed, "ensure", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "evaluate_bot_config", lambda *a, **kw: pytest.fail("past recheck"))
    monkeypatch.setattr(wall.writer, "running", lambda: False)
    runtime = _runtime(session_factory)
    monkeypatch.setattr(runtime, "_sync_archive_collection", lambda: None)
    monkeypatch.setattr(runtime, "_sync_account_streams", lambda ids: None)
    monkeypatch.setattr(runtime, "_log_recording_health", lambda: None)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return confirmed + timedelta(seconds=perf_counter() - started)

    monkeypatch.setattr(worker, "datetime", Clock)
    if not reuse:
        # Identical worker and TLS fixture, using the original one-shot path.
        monkeypatch.setattr(projectx_client.ProjectXClient, "for_worker_reads",
                            lambda client, *args: client)
    measured = []
    snapshot = wall.snapshot

    # Stop the harness at the first book check, outside the worker's
    # recoverable Exception handling. Never enter the order path.
    class Rechecked(BaseException):
        pass

    async def cycle():
        assert await runtime._renew_lease_async()
        await runtime._run_cycle_async(False)

    def recheck(*args):
        elapsed = perf_counter() - started
        result = snapshot(*args, now=confirmed + timedelta(seconds=elapsed))
        measured.append(round((perf_counter() - started) * 1000, 2))
        assert result["ready"], result.get("reason")
        raise Rechecked

    monkeypatch.setattr(wall, "snapshot", recheck)
    with broker(monkeypatch, tls_contexts, respond, setup_ms=setup_ms) as (url, calls):
        monkeypatch.setattr(runtime, "_client_for_user", lambda owner: client_at(url, 3))
        client_at(url, 3).get_access_token()
        try:
            for i in range(1 + (repeats or 2)):
                with session_factory() as db:
                    run = db.get(BotRun, 1)
                    run.raw_state = {k: v for k, v in run.raw_state.items() if k != "wall_reclaim"}
                    db.commit()
                now = fixture.NOW + timedelta(seconds=i)
                confirmed = now + timedelta(seconds=.9)
                _, detector, wakes = fixture.approach(monkeypatch, fixture.fake_run(), now)
                assert wakes == [1] and detector.signal
                runtime._last_provider_probe = monotonic()
                started = perf_counter()
                with pytest.raises(Rechecked):
                    asyncio.run(cycle())
                assert [(p, a) for p, _, a in calls[-3:]] == [
                    ("/api/Position/searchOpen", 9001), ("/api/Trade/search", 9001),
                    ("/api/Position/searchOpen", 9001)]
        finally:
            runtime._wall_reads.close()
    assert len(calls) == 1 + 3 * len(measured)
    connections = len({port for _, port, _ in calls[1:]})
    assert connections == (1 if reuse else 3 * len(measured))
    if repeats:
        values = sorted(measured[1:])
        print(dict(reuse=reuse, samples=len(values), setup_ms=setup_ms, read_ms=read_ms, cold=measured[0],
                   median=statistics.median(values), p95=values[math.ceil(.95 * len(values))-1],
                   under_250=sum(x < 250 for x in values), connections=connections))


@pytest.mark.parametrize("change", [
    {"rows": ["updated"]}, {"rows": ["v1", "new"]}, {"rows": []},
    {"server": 2}, {"name": "other"}, {"role": "other"},
    {"oldest": "9"}, {"upper": str(2**32)}, {"rows": ["v1"] * 4097},
])
def test_worker_requires_same_visible_postgres_versions_for_empty_exits(monkeypatch, change):
    from sqlalchemy.dialects import postgresql
    scan = topbot_time_exit.WorkerExitScan()
    state = dict(server=1, name="local", role="app", oldest="10", upper="11", newest=9, rows=["v1"])
    pending = []
    checks = []
    clock = [1.]
    monkeypatch.setattr(topbot_time_exit, "perf_counter", lambda: clock[0])

    def execute(stmt):
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "xmin" in sql and "ctid" in sql and "tableoid" in sql
        full = "raw_request" in sql
        checks.append(full)
        versions = tuple(state.values())
        if full:
            assert "LEFT OUTER JOIN" in sql and "ORDER BY bot_order_attempts.id" in sql
            return SimpleNamespace(all=lambda: [(*versions, item) for item in pending or [None]])
        return SimpleNamespace(one=lambda: versions)

    db = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=postgresql.dialect()), execute=execute)
    assert scan.load(db) == []
    assert scan.load(db) == []
    clock[0] += 61
    assert scan.load(db) == []
    assert checks == [True, False, True]
    state.update(change)
    pending.extend([object(), object()])
    assert scan.load(db) == pending
    assert checks[-2:] == [False, True]
    assert scan.load(db) == pending
    assert checks[-1] is True


@pytest.fixture
def slot():
    connection = projectx_transport.WorkerReadConnection()
    try:
        yield connection
    finally:
        connection.close()


def test_scope_and_mutation_isolation(monkeypatch, tls_contexts, slot):
    def respond(h):
        reply(h, {"positions": [], "success": True})

    with broker(monkeypatch, tls_contexts, respond) as (url, calls):
        base = client_at(url, 2)
        client = base.for_worker_reads(slot, "owner", 1)

        def check(c, account=1):
            assert c.search_open_positions(account_id=account) == []
            return calls[-1][1]

        first = check(client)
        assert first != calls[0][1]  # Login is always separate.
        assert check(base) != first
        assert check(client, 2) != first
        for path in ("/api/Order/place", "/api/Order/cancel", "/api/Trade/searchOther"):
            client._request("POST", path, payload={"accountId": 1}, with_auth=True)
            assert calls[-1][1] != first
        assert check(client) == first
        other = base.for_worker_reads(slot, "other", 1)
        second = check(other)
        assert second != first
        rotated = client_at(url, 2)
        rotated.api_key = "other-test-key"
        third = check(rotated.for_worker_reads(slot, "other", 1))
        assert third != second
        assert check(rotated.for_worker_reads(slot, "other", 2), 2) != third


@pytest.mark.parametrize("failure", ["timeout", "truncated", "redirect", "close", "unauthorized"])
def test_read_failure_closes_connection(monkeypatch, tls_contexts, slot, failure):
    attempts = []

    def respond(h):
        attempts.append(h.client_address[1])
        if len(attempts) == 2:
            if failure == "timeout":
                sleep(.45)
                return
            if failure == "truncated":
                h.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 999\r\n\r\n{"positions":[]}')
                h.close_connection = True
                return
            if failure == "redirect":
                h.send_response(307)
                h.send_header("Location", "/must-not-follow")
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            if failure == "close":
                h.close_connection = True
                return
            reply(h, {}, status=401)
            return
        reply(h, {"positions": []})

    with broker(monkeypatch, tls_contexts, respond) as (url, calls):
        client = client_at(url, 2).for_worker_reads(slot, "owner", 1)
        assert client.search_open_positions(account_id=1) == []
        if failure != "unauthorized":
            if failure == "timeout":
                client.timeout_seconds = .2
            with pytest.raises(projectx_client.ProjectXClientError) as exc:
                client.search_open_positions(account_id=1)
            if failure == "timeout":
                assert exc.value.status_code == 504
            assert len(attempts) == 2
            client.timeout_seconds = 2
        assert client.search_open_positions(account_id=1) == []
        assert len(attempts) == 3 and attempts[0] == attempts[1] != attempts[2]
        assert sum(p == "/api/Auth/loginKey" for p, _, _ in calls) == (2 if failure == "unauthorized" else 1)


def test_proxy_uses_original_transport(monkeypatch, slot):
    client = client_at("https://example.invalid", 2).for_worker_reads(slot, "owner", 1)
    monkeypatch.setattr(client, "_get_access_token", lambda **kw: "test")
    monkeypatch.setattr(request, "getproxies", lambda: {"https": "https://proxy.invalid"})
    monkeypatch.setattr(slot, "open", lambda *a: pytest.fail("must keep proxy"))

    class UsedOpener(Exception):
        pass

    def stop(*a, **kw):
        raise UsedOpener

    monkeypatch.setattr(projectx_client, "_open_projectx_request", stop)
    with pytest.raises(UsedOpener):
        client.search_open_positions(account_id=1)


def test_server_can_decline_keepalive(monkeypatch, tls_contexts, slot):
    def respond(h):
        h.close_connection = True
        h.wfile.write(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 16\r\n\r\n{"positions":[]}')

    with broker(monkeypatch, tls_contexts, respond) as (url, calls):
        client = client_at(url, 2).for_worker_reads(slot, "owner", 1)
        assert client.search_open_positions(account_id=1) == []
        assert client.search_open_positions(account_id=1) == []
        assert len({port for _, port, _ in calls}) == 3
