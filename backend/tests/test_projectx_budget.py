from io import BytesIO
from urllib.error import HTTPError

import pytest

from app.services import projectx_client as client, projectx_budget as limits


@pytest.fixture
def fake(monkeypatch):
    now = [10.0]
    budget = limits.RequestBudget(lambda: now[0])
    budget.limits["general"] = (60, 6, 2, 3)
    monkeypatch.setattr(limits, "budget", budget)
    calls = []

    def transport(req, **kwargs):
        calls.append(req.selector)
        return BytesIO(b'{"success":true,"orders":[],"accounts":[],"positions":[],"contracts":[],"errorCode":0}')

    monkeypatch.setattr(client, "_open_projectx_request", transport)
    def make(user):
        api = client.ProjectXClient(base_url="https://example.test", username=user, api_key="fixture")
        api._get_access_token = lambda **kw: "fixture"
        return api
    return make, calls, now, budget


def test_optional_work_yields_before_active_charts_and_protection(fake):
    make, calls, now, budget = fake
    a, b = make("same"), make("SAME")
    with limits.consumer("sync"):
        a.list_accounts()
        b.list_accounts()
        with pytest.raises(client.ProjectXClientError) as deferred:
            b.list_accounts()
        assert deferred.value.status_code == 429 and deferred.value.retry_after_seconds == 60
        make("another").list_accounts()
    with limits.consumer("chart"):
        b.search_contracts(search_text="MNQ")
        with pytest.raises(client.ProjectXClientError):
            a.search_contracts(search_text="MNQ")
    with limits.consumer("repair"):
        a.search_open_orders(account_id=1)
        b.search_open_positions(account_id=1)
        a.close_position(account_id=1, contract_id="CON.F.US.MNQ.H27")
    b.search_open_positions(account_id=1)
    assert len(calls) == 8
    now[0] += 60
    with limits.consumer("sync"):
        b.list_accounts()
    assert sum(row["count"] for row in budget.snapshot() if row["event"] == "started") == len(calls)
    assert not any("same" in str(row) for row in budget.snapshot())


def test_explicit_retry_counted_and_cooldown_cannot_block_reconciliation(fake, monkeypatch):
    make, calls, now, budget = fake
    normal = client._open_projectx_request
    def reject(req, **kw):
        if len(calls) < 2:
            calls.append(req.selector)
            raise HTTPError(req.full_url, 401 if len(calls)==1 else 429, "fixture",
                            {"Retry-After":"5"}, BytesIO())
        return normal(req, **kw)
    monkeypatch.setattr(client, "_open_projectx_request", reject)
    a = make("test")
    with limits.consumer("chart"):
        for _ in range(2):
            with pytest.raises(client.ProjectXClientError) as exc:
                a.list_accounts()
            assert exc.value.retry_after_seconds == 5
    assert len(calls) == 2
    assert budget.totals["chart","/api/Account/search","retried"] == 1
    a.search_open_positions(account_id=1)
    assert calls[-1] == "/api/Position/searchOpen"


def test_history_limit_independent_from_general_and_protected_reads(fake):
    _, _, now, budget = fake
    path = "/api/History/retrieveBars"
    with limits.consumer("repair"):
        for _ in range(30):
            assert not budget.start("owner",path)
        assert budget.start("owner",path) == 30
        assert not budget.start("owner","/api/Contract/search")
    assert not budget.start("owner",path)
    now[0] += 30
    with limits.consumer("repair"):
        assert not budget.start("owner",path)


def test_chart_discovery_is_bounded_and_invalidated_on_ambiguous_or_changed_roll():
    from app.services.contract_discovery import Discovery
    from datetime import datetime
    time = [0]
    rows = [dict(id="CON.F.US.MNQ.H27", active_contract=True)]
    calls = []
    def fetch():
        calls.append(1)
        return rows.copy()
    cache = Discovery(capacity=2, ttl=5, clock=lambda: time[0])
    def read(owner="a", live=False, hour=17, chart=True):
        return cache.search(owner,"MNQ",live,fetch, chart=chart,
                            now=datetime.fromisoformat(f"2026-12-16T{hour}:59:59-05:00"))
    read()
    read()[0]["id"] = "corrupt"
    assert read()[0]["id"].endswith(".H27") and len(calls) == 1
    read(live=True)
    read(owner="b")
    assert len(cache.cache) == 2
    read()
    read(hour=18)
    time[0] += 6
    read(hour=18)
    assert len(calls) == 6
    rows[0] = dict(id="CON.F.US.MNQ.M27", active_contract=True)
    read(hour=18, chart=False)
    assert read(hour=18)[0]["id"].endswith(".M27") and len(calls)==7
    rows.append(dict(id="CON.F.US.MNQ.H27", active_contract=True))
    read(hour=18, chart=False)
    assert len(read(hour=18)) == 2 and len(calls)==9
    rows.clear()
    assert read() == read() == [] and len(calls)==11


def test_newer_roll_wins_even_if_old_lookup_returns_last():
    from app.services.contract_discovery import Discovery
    cache = Discovery()
    def quote(month):
        return [dict(id="CON.F.US.MNQ."+month, active_contract=True)]
    def slow():
        cache.search("a","MNQ",False,lambda:quote("M27"),chart=False)
        return quote("H27")
    cache.search("a","MNQ",False,slow,chart=True)
    assert cache.search("a","MNQ",False,slow,chart=True) == quote("M27")


def test_retry_login_is_counted_as_its_own_start(fake):
    _, _, _, budget = fake
    with limits.retry("/api/Account/search"):
        budget.start("owner","/api/Auth/loginKey")
        budget.start("owner","/api/Account/search")
    assert budget.totals["required","/api/Auth/loginKey","started"] == 1
    assert budget.totals["required","/api/Auth/loginKey","retried"] == 0
    assert budget.totals["required","/api/Account/search","retried"] == 1
