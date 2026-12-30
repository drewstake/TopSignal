"""Cold startup and reconnects with synthetic clients and no provider access."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier, Event
from urllib.error import HTTPError

import pytest

from app.services import projectx_budget, projectx_client as px
from app.services import trade_progress_recorder as progress


def client(key="fixture", timeout=3):
    return px.ProjectXClient(base_url="https://example.invalid", username="user",
                             api_key=key, timeout_seconds=timeout)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(px, "_TOKEN_CACHE_BY_KEY", {})
    monkeypatch.setattr(projectx_budget, "budget", projectx_budget.RequestBudget())
    monkeypatch.setenv("TOPSIGNAL_DATABENTO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(px, "_open_projectx_request", lambda *_a, **_kw: pytest.fail("unexpected request"))


def test_concurrent_recorders_share_one_cold_login(monkeypatch):
    start = Barrier(8)
    duplicate = Event()
    logins = []

    def login(self, method, path, **options):
        assert path == "/api/Auth/loginKey" and not options["with_auth"]
        logins.append(path)
        if len(logins) > 1:
            duplicate.set()
        duplicate.wait(.15)
        return {"token": "fixture-token"}

    def connect(_):
        start.wait(timeout=3)
        return client().get_access_token()

    monkeypatch.setattr(px.ProjectXClient, "_request_once", login)
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(connect, range(8))) == ["fixture-token"] * 8
    assert len(logins) == 1


def test_failed_login_releases_waiters_and_never_caches_the_failure(monkeypatch):
    entered, release = Event(), Event()
    logins = []

    def login(self, method, path, **options):
        assert path == "/api/Auth/loginKey"
        logins.append(path)
        if len(logins) == 1:
            entered.set()
            assert release.wait(3)
            raise px.ProjectXClientError("fixture", status_code=502)
        return {"token": "refreshed"}

    monkeypatch.setattr(px.ProjectXClient, "_request_once", login)
    with ThreadPoolExecutor(3) as executor:
        first = executor.submit(client().get_access_token)
        assert entered.wait(2)
        others = [executor.submit(client().get_access_token) for _ in range(2)]
        release.set()
        with pytest.raises(px.ProjectXClientError):
            first.result(timeout=2)
        assert [task.result(timeout=2) for task in others] == ["refreshed", "refreshed"]
    assert len(logins) == 2


def test_other_credentials_proceed_and_waiter_times_out_before_dispatch(monkeypatch):
    entered, release = Event(), Event()
    calls = []

    def request(self, method, path, **options):
        if options["with_auth"]:
            return original(self, method, path, **options)
        calls.append(self.api_key)
        if self.api_key == "fixture":
            entered.set()
            assert release.wait(3)
        return {"token": "token-" + self.api_key}

    original = px.ProjectXClient._request_once
    monkeypatch.setattr(px.ProjectXClient, "_request_once", request)
    with ThreadPoolExecutor(1) as executor:
        first = executor.submit(client().get_access_token)
        try:
            assert entered.wait(2)
            assert client("other", timeout=.5).get_access_token() == "token-other"
            with pytest.raises(px.ProjectXClientError) as caught:
                client(timeout=.08)._request("POST", "/api/Order/place", with_auth=True)
            assert caught.value.status_code == 504
            assert not caught.value.submission_outcome_unknown
        finally:
            release.set()
        assert first.result(timeout=2) == "token-fixture"
    assert calls == ["fixture", "other"]


def test_late_unauthorized_does_not_discard_already_refreshed_login(monkeypatch):
    api = client()
    logins, reads = [], []

    def send(req, **kwargs):
        if req.selector == "/api/Auth/loginKey":
            logins.append(req.selector)
            return BytesIO(b'{"token":"old"}' if len(logins) == 1 else b'{"token":"new"}')
        reads.append(req.get_header("Authorization"))
        if len(reads) == 1:
            api.invalidate_access_token("old")
            assert api.get_access_token() == "new"
            raise HTTPError(req.full_url, 401, "stale", {}, BytesIO())
        return BytesIO(b'{"accounts":[]}')

    monkeypatch.setattr(px, "_open_projectx_request", send)
    assert api.list_accounts() == []
    assert reads == ["Bearer old", "Bearer new"]
    assert len(logins) == 2


def test_progress_user_starts_and_retries_are_spaced_per_owner(monkeypatch):
    now = [0.]
    monkeypatch.setattr(progress, "monotonic", lambda: now[0])
    monkeypatch.setattr(px.ProjectXClient, "get_access_token", lambda self: "fixture")

    def recorder(owner, account, market):
        worker = progress.AccountRecorder(owner, account, {}, client, market=market)
        monkeypatch.setattr(worker.quiescing, "wait", lambda delay: now.__setitem__(0, now[0] + delay))
        return worker.runtime.runner

    market = progress.SharedRecorderMarket("owner", client)
    first = recorder("owner", 1, market)
    second = recorder("owner", 2, market)
    separate = recorder("other", 3, progress.SharedRecorderMarket("other", client))
    starts = []
    for runner in (first, second, separate, first):
        assert runner._user_session()[0] == "fixture"
        starts.append(now[0])
    assert starts == [0., 1., 1., 2.]
    now[0] = 30.
    first._user_session()
    second._user_session()
    assert now[0] == 31.  # No catch-up burst after a long pause.


def test_stopping_progress_cancels_a_pending_handshake(monkeypatch):
    market = progress.SharedRecorderMarket("owner", client)
    worker = progress.AccountRecorder("owner", 1, {}, client, market=market)
    monkeypatch.setattr(px.ProjectXClient, "get_access_token", lambda self: "fixture")
    monkeypatch.setattr(worker.quiescing, "wait", lambda delay: worker.request_stop())
    runner = worker.runtime.runner
    runner._user_session()
    with pytest.raises(asyncio.CancelledError):
        runner._user_session()


def test_passive_snapshots_are_spaced_independently_and_cancel_cleanly(monkeypatch):
    now, starts = [0.], []
    market = progress.SharedRecorderMarket("owner", client)
    monkeypatch.setattr(progress, "monotonic", lambda: now[0])

    def send(req, **kwargs):
        if req.selector == "/api/Auth/loginKey":
            now[0] += .85  # A slow login must not use up the snapshot spacing.
            return BytesIO(b'{"token":"fixture"}')
        assert req.selector == "/api/Position/searchOpen"
        starts.append((json.loads(req.data)["accountId"], now[0]))
        return BytesIO(b'{"positions":[]}')

    monkeypatch.setattr(px, "_open_projectx_request", send)
    for number in range(1, 9):
        worker = progress.AccountRecorder("owner", number, {}, client, market=market)
        monkeypatch.setattr(worker.refresh, "wait", lambda _: worker.request_stop())
        if number == 8:
            monkeypatch.setattr(worker.quiescing, "wait", lambda _: worker.request_stop())
        else:
            monkeypatch.setattr(worker.quiescing, "wait", lambda delay: now.__setitem__(0, now[0] + delay))
        if number == 2:
            progress.AccountRecorder("owner", 9, {}, client, market=market).runtime.runner._user_session()
        worker.reconcile()
    assert [account for account, _ in starts] == list(range(1, 8))
    assert [stamp for _, stamp in starts] == pytest.approx([.85 + i * .15 for i in range(7)])
    assert client().search_open_positions(account_id=20) == []
    assert starts[-1][1] == starts[-2][1]  # Unscoped broker read is never delayed.


def test_snapshot_wait_spends_original_deadline_without_dispatch(monkeypatch):
    market = progress.SharedRecorderMarket("owner", client)
    worker = progress.AccountRecorder("owner", 1, {}, client, market=market)
    monkeypatch.setattr(px.ProjectXClient, "_get_access_token", lambda self, **kwargs: "fixture")
    market.snapshot_starts.next_start = progress.monotonic() + 3
    with projectx_budget.progress_snapshot(worker._wait_for_snapshot):
        with pytest.raises(px.ProjectXClientError) as caught:
            client(timeout=.06).search_open_positions(account_id=1)
    assert caught.value.status_code == 504
    assert not caught.value.submission_outcome_unknown


def test_disconnect_paces_only_this_owners_passive_requests_then_expires(monkeypatch):
    now = [100.]
    monkeypatch.setattr(progress, "monotonic", lambda: now[0])
    market = progress.SharedRecorderMarket("owner", client)
    other = progress.SharedRecorderMarket("second", client)
    market.connection("market", "disconnected_ConnectionClosedError")
    assert market.runtime.runner._reconnect_base_seconds == 4.
    assert market.snapshot_starts.wait(Event()) and other.snapshot_starts.wait(Event())
    assert market.snapshot_starts.next_start == 100.75
    assert other.snapshot_starts.next_start == 100.15
    now[0] += 16
    assert market.snapshot_starts.wait(Event())
    assert market.snapshot_starts.next_start == 116.15


def test_passive_reconnect_and_provider_delay_do_not_block_other_reads(monkeypatch):
    now = [10.]
    monkeypatch.setattr(progress, "monotonic", lambda: now[0])
    class Limited:
        def search_open_positions(self, *, account_id):
            raise px.ProjectXClientError("limited", status_code=503, retry_after_seconds=25.)
    market = progress.SharedRecorderMarket("owner", client)
    worker = progress.AccountRecorder("owner", 1, {}, Limited, market=market)
    assert worker.runtime.runner._reconnect_base_seconds == 2.
    worker.connection("user", "disconnected_ConnectionClosedError")
    assert market.snapshot_starts.wait(Event())
    assert market.snapshot_starts.next_start == 10.75
    monkeypatch.setattr(worker.refresh, "wait", lambda _: worker.request_stop())
    worker.reconcile()
    now[0] += 1
    market.snapshot_starts.slow_snapshots(2.)
    assert market.snapshot_starts.next_start == 35.
    assert market.user_starts.wait(Event()) and market.user_starts.next_start == 12.
    now[0] = 35.
    assert market.snapshot_starts.wait(Event())
    assert market.snapshot_starts.next_start == 35.75


def test_only_broker_reads_reserve_connect_time_and_never_retry_http(monkeypatch):
    calls = []
    def send(req, *, deadline, **kwargs):
        calls.append((req.selector, deadline.read_connect_fallback))
        raise TimeoutError()
    monkeypatch.setattr(px.ProjectXClient, "_get_access_token", lambda self, **kwargs: "fixture")
    monkeypatch.setattr(px, "_open_projectx_request", send)
    for route, allowed in (("Position/searchOpen", True), ("Order/searchOpen", True),
                           ("Order/place", False), ("Order/modify", False), ("Order/cancel", False),
                           ("Position/closeContract", False), ("Auth/loginKey", False)):
        path = "/api/"+route
        with pytest.raises(px.ProjectXClientError) as exc:
            client()._request("POST", path, payload={}, with_auth=route != "Auth/loginKey")
        assert calls == [(path, allowed)] and exc.value.status_code == 504
        calls.clear()


def test_failed_snapshot_logs_only_safe_diagnostics(monkeypatch, caplog):
    from urllib.error import URLError

    class Failure:
        def search_open_positions(self, *, account_id):
            cause = URLError(ConnectionResetError("private-transport"))
            raise px.ProjectXClientError("private-response", status_code=502,
                                         reason_code=px.PROJECTX_ERROR_NETWORK) from cause

    worker = progress.AccountRecorder("private-owner", 1, {}, Failure)
    monkeypatch.setattr(worker.refresh, "wait", lambda _: worker.request_stop())
    worker.reconcile()
    assert worker.queue.get_nowait()[:2] == ("gap", "position_snapshot_failed")
    assert "status_code=502" in caplog.text and "reason=projectx_network_error" in caplog.text
    assert "reset=True" in caplog.text and "elapsed_ms=" in caplog.text
    assert "private-" not in caplog.text
