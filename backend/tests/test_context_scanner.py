"""No credentials or network. Exercise the secondary Webull worker with a fake clock."""
from collections import Counter
from concurrent.futures import Future
from datetime import date, timedelta
from threading import Event

import pytest

from app.services import context_feed as feed, context_scanner as scan, qqq_health
from app.services.qqq_levels import session

DAY = date(2026, 12, 22)
NEXT = DAY+timedelta(days=1)
AT = session(DAY)[0]+3600
OWNER = "1"*64


class Clock:
    now = AT

    def time(self):
        return self.now

    monotonic = perf_counter = time

    def wait(self, delay):
        self.now += delay
        return False

    sleep = wait


@pytest.fixture
def worker(monkeypatch, tmp_path):
    def denied(*args, **kwargs):
        pytest.fail("Unexpected HTTP call")
    monkeypatch.setattr(scan.requests.Session, "request", denied)
    monkeypatch.setattr(scan, "get", denied)
    monkeypatch.setattr(scan, "owner_hash", lambda root: OWNER)
    monkeypatch.setattr(feed, "connection", None)
    for key in ("SNAPSHOT", "TICK"):
        monkeypatch.delenv(f"TOPSIGNAL_WEBULL_CONFIRMED_OPTION_{key}_RPM", raising=False)
    for key, limit, target in (("snapshots", 300, 270), ("ticks", 300, 270), ("subscribe", 300, 48),
                               ("directory", 60, 48), ("stock_snapshots", 300, 120)):
        monkeypatch.setattr(qqq_health, key, qqq_health.Endpoint(limit, target))
    clock = Clock()
    monkeypatch.setattr(scan, "time", clock)
    monkeypatch.setattr(qqq_health, "time", clock)
    return scan.Scanner(Event(), tmp_path, tmp_path/"missing", feed.Inbox(OWNER))


def contract(root, side="C", day=DAY, strike=26500):
    return dict(symbol=f"{root}{day:%y%m%d}{side}{strike*1000:08d}", root_symbol=root,
                underlying_symbol=root[:3], expiration_date=str(day),
                option_type="CALL" if side == "C" else "PUT", multiplier="100", strike_price=strike)


def codes(root="NDXP", day=DAY):
    return {contract(root, s, day, 26500+i*5)["symbol"] for i in range(-9, 10) for s in "CP"}


def test_budgets_preserve_core_and_share_backoff_on_one_route_only(worker):
    primary = qqq_health.snapshots
    assert primary.target+worker.snapshots.target == 294
    assert qqq_health.ticks.target+worker.trades.target == 294
    assert qqq_health.directory.target+worker.directory.target == 56
    assert worker.snapshots.admit(scan.time)
    assert primary.admit(scan.time)
    assert len(primary.starts) == len(worker.snapshots.starts) == 1
    worker.snapshots.finish(scan.time.now, "http_429", 75)
    assert primary.paused_until == worker.snapshots.paused_until == AT+75
    assert worker.trades.admit(scan.time) and scan.time.now == AT
    assert primary.admit(scan.time) and scan.time.now == AT+75
    primary.finish(scan.time.now, "http_429", 65)
    assert worker.snapshots.admit(scan.time) and scan.time.now == AT+140
    worker.stop.set()
    assert not worker.snapshots.admit(worker.stop)


def test_spy_target_requires_listing_and_current_request_and_only_uses_auxiliary_gate(worker, monkeypatch):
    code = "SPY261222C00740000"
    put = code.replace("C", "P")
    pending = worker.inbox.spy_requests
    def enqueue(deadline=AT+3):
        result = Future()
        pending.put_nowait((DAY, (code, "SPY261222C00742000"), deadline, result))
        return result
    unlisted = enqueue()
    assert not worker.spy_refresh(None, {}) and unlisted.result() is None
    worker.rotation.inventory["SPY", DAY, DAY] = [(740, code, put)]
    cancelled = enqueue()
    cancelled.cancel()
    assert not worker.spy_refresh(None, {})
    expired = enqueue(AT)
    assert not worker.spy_refresh(None, {}) and expired.result() is None
    row = dict(symbol=code, delay_minutes=0, strike_price="740", quote_time=int(AT*1000),
               bid="1", ask="1.1", open_interest="300", gamma=".1")
    def fetch(http, stop, gate, cfg, path, query):
        assert gate is worker.snapshots and gate.admit(scan.time)
        assert path == scan.PATH and query == dict(category="US_OPTION", symbols=code)
        return [row], int(AT*1e9), AT
    monkeypatch.setattr(scan, "get", fetch)
    result = enqueue()
    assert worker.spy_refresh(None, {})
    assert result.result()[1][code].source == "webull"
    assert qqq_health.snapshots.total == 0 and worker.snapshots.total == 1
    for field, bad in [("delay_minutes", 15), ("bid", 2), ("multiplier", 10),
                       ("symbol", put), ("quote_time", int((AT+100)*1000))]:
        with monkeypatch.context() as change:
            change.setitem(row, field, bad)
            attempt = enqueue(scan.time.now+3)
            assert worker.spy_refresh(None, {}) and attempt.result() is None


def test_spy_memory_only_retains_current_verified_listings(worker):
    code = "SPY261222C00740000"
    row = dict(symbol=code, delay_minutes=0, strike_price="740", quote_time=int(AT*1000),
               bid="1", ask="1.1", open_interest="300", gamma=".1")
    ns = int(AT*1e9)
    worker.remember_spy(DAY, [row], ns)
    assert not worker.inbox.spy_snapshots
    worker.rotation.inventory["SPY", DAY, DAY] = [(740, code, code.replace("C", "P"))]
    for bad in (dict(delay_minutes=15), dict(multiplier=10), dict(gamma=None),
                dict(bid=2), dict(quote_time=(AT+1)*1000), dict(strike_price=741)):
        worker.remember_spy(DAY, [dict(row, **bad)], ns)
        assert not worker.inbox.spy_snapshots
    worker.remember_spy(DAY, [row], ns)
    seen, saved = worker.inbox.spy_snapshots[code]
    assert seen == ns and saved.quoted == AT and saved.source == "webull"
    worker.remember_spy(DAY, [], ns+16*10**9)
    assert not worker.inbox.spy_snapshots


def test_primary_stall_defers_auxiliary_routes_without_consuming_turns(worker, monkeypatch):
    monkeypatch.setattr(scan.diagnostics, "recovering", lambda: True)
    assert next(worker.options(None, {})) == .5
    assert next(worker.listings(None, {})) == .5
    assert not worker.cursors and not worker.due
    assert not any(g.total for g in (worker.snapshots, worker.directory, worker.trades))


@pytest.mark.parametrize("value, expected", [("true", 24), ("299", 24), ("1501", 24),
                                            ("300", 24), ("400", 74), ("1500", 120)])
def test_extra_capacity_requires_explicit_per_route_enrollment(worker, monkeypatch, value, expected):
    monkeypatch.setenv("TOPSIGNAL_WEBULL_PREMIUM", "true")
    monkeypatch.setenv("TOPSIGNAL_WEBULL_CONFIRMED_OPTION_SNAPSHOT_RPM", value)
    other = scan.Scanner(worker.stop, worker.root, worker.path, worker.inbox)
    assert other.snapshots.target == expected
    assert other.trades.target == 24 and other.directory.target == 8
    assert qqq_health.snapshots.target == 270


@pytest.mark.parametrize("higher, total", [(False, 1202), (True, 1394)])
def test_partitions_fit_premium_with_concurrent_basket_polling(worker, monkeypatch, higher, total):
    if higher:
        for key in ("SNAPSHOT", "TICK"):
            monkeypatch.setenv(f"TOPSIGNAL_WEBULL_CONFIRMED_OPTION_{key}_RPM", "1500")
    scanner = scan.Scanner(worker.stop, worker.root, worker.path, worker.inbox)
    endpoints = scanner.endpoints()
    assert sum(e["target"] for e in endpoints.values()) == total < 1500
    assert all(e["target"] < e["limit"] for e in endpoints.values())
    assert Counter(scan.ORDER) == dict(NDX=5, SPX=3, SPY=2, VIX=2)
    assert Counter(scan.TRADE_ORDER) == dict(NDX=3, SPX=4, SPY=3, VIX=2)


def test_owner_mismatch_and_unenrolled_or_full_inbox_fail_closed(worker, monkeypatch):
    worker.guard()
    monkeypatch.setattr(scan, "owner_hash", lambda root: "2"*64)
    with pytest.raises(scan.FeedFailure):
        worker.guard()
    monkeypatch.setattr(feed, "active", None)
    feed.offer(OWNER, "prints", "SPY", AT, [])
    monkeypatch.setattr(feed, "active", worker.inbox)
    feed.offer("wrong", "prints", "SPY", AT, [])
    assert not list(worker.inbox.drain())
    for i in range(worker.inbox.queue.maxsize+1):
        feed.offer(OWNER, "tick", "QQQ", AT+i, ())
    assert worker.inbox.dropped == 1
    assert len(list(worker.inbox.drain())) == worker.inbox.queue.maxsize


def test_directory_requires_exact_standard_pair_and_settlement_day():
    value = contract("NDXP")
    assert scan.listed(value, "NDX", DAY, DAY) == value["symbol"]
    for changed in (dict(multiplier="10"), dict(root_symbol="NDX"), dict(underlying_symbol="QQQ"),
                    dict(option_type="PUT"), dict(expiration_date=str(NEXT)), dict(strike_price=26000)):
        assert scan.listed(dict(value, **changed), "NDX", DAY, DAY) is None
    assert scan.pairs({value["symbol"]}, DAY) == {}
    assert scan.pairs(codes("NDX"), DAY) == {}
    assert scan.pairs(codes("SPX"), DAY) == {}
    assert scan.pairs(codes("VIXW"), DAY) == {}
    assert len(scan.pairs(codes("NDXP"), DAY)[DAY]) == 19
    assert len(scan.pairs(codes("VIX", NEXT), DAY)[NEXT]) == 19
    assert list(scan.dates("NDX", DAY))[:2] == [(DAY, DAY), (NEXT, NEXT)]
    assert next(scan.dates("VIX", DAY))[0] == NEXT


def test_directory_waits_for_completion_then_progresses_after_role_restart(worker, monkeypatch):
    calls = []
    def get(http, stop, gate, cfg, endpoint, query):
        assert gate is worker.directory and endpoint == scan.LIST
        calls.append(query.copy())
        if len(calls) == 1:
            return dict(data=[contract("NDXP"), {}, dict(contract("NDXP"), multiplier="10")],
                        pagination_key="next"), 0, 0
        if len(calls) == 2:
            assert query["pagination_key"] == "next" and not worker.rotation.inventory
            return dict(data=[contract("NDXP", "P")]), 0, 0
        return dict(data=[]), 0, 0
    monkeypatch.setattr(scan, "get", get)
    next(worker.listings(None, {}))
    assert ("NDX", DAY, DAY) in worker.rotation.inventory
    next(worker.listings(None, {}))
    assert [q["underlying_symbols"] for q in calls] == ["NDX", "NDX", "SPX"]


def test_broken_directory_page_keeps_last_successful_inventory(worker, monkeypatch):
    existing = scan.pairs(codes(), DAY)[DAY]
    worker.rotation.inventory["NDX", DAY, DAY] = existing
    monkeypatch.setattr(scan, "get", lambda *args: (
        dict(data=[contract("NDXP"), contract("NDXP", "P")], pagination_key="repeat"), 0, 0))
    with pytest.raises(scan.FeedFailure, match="pagination"):
        next(worker.listings(None, {}))
    assert worker.rotation.inventory["NDX", DAY, DAY] == existing


def test_batch_rotation_covers_all_wings_and_interleaves_earliest_dates(worker):
    rotation = worker.rotation
    for expiry in DAY, NEXT:
        rotation.inventory["NDX", DAY, expiry] = scan.pairs(codes("NDXP", expiry), DAY)[expiry]
    rotation.anchors["NDX", DAY] = 26500
    dates = Counter()
    seen = set()
    for _ in range(16):
        batch = rotation.batch("NDX", DAY, AT)
        assert len(set(batch)) == len(batch) == 20
        expiry = scan.parse_code(batch[0])[1]
        dates[expiry] += 1
        assert all(code[:-9]+"P"+code[-8:] in batch for code in batch)
        assert all(contract("NDXP", side, expiry)["symbol"] in batch for side in "CP")
        seen.update(batch)
    assert dates == {DAY: 12, NEXT: 4}
    assert seen == codes() | codes("NDXP", NEXT)
    after = rotation.batch("NDX", DAY, session(DAY)[1]-900)
    assert all(scan.parse_code(c)[1] == NEXT for c in after)


def test_sample_validation_priority_and_expired_print_exclusion(worker):
    rotation = worker.rotation
    call, put = [contract("NDXP", s)["symbol"] for s in "CP"]
    rows = [dict(symbol=c, delay_minutes=0, bid=3, ask=4, volume=10, last_trade_time=int((AT-1)*1000))
            for c in (call, put)]
    for invalid in (rows*2, [rows[0]]*2, {}):
        with pytest.raises(ValueError):
            rotation.observe("NDX", DAY, [call, put], invalid, AT)
    assert rotation.observe("NDX", DAY, [call, put],
                            [dict(rows[0], delay_minutes=15), dict(rows[1], symbol="other")], AT) == []
    assert rotation.missing == 2 and not rotation.activity
    assert rotation.observe("NDX", DAY, [call, put], rows, AT) == rows
    assert rotation.anchors["NDX", DAY] == 26500
    rows[1]["volume"] = 300
    rotation.observe("NDX", DAY, [call, put], rows, AT+1)
    assert rotation.trade("NDX", DAY, AT+1) == put
    rotation.last[put] = AT+1
    assert rotation.trade("NDX", DAY, AT+1) == call
    assert rotation.trade("NDX", DAY, AT+100) is None
    close = session(DAY)[1]-900
    rotation.observe("NDX", DAY, [call, put], rows, close-1)
    assert rotation.trade("NDX", DAY, close) is None


def test_sparse_initial_quotes_move_search_toward_near_money_deltas(worker):
    rows = [dict(symbol=contract("NDXP", "P", strike=k)["symbol"], delta=delta)
            for k, delta in ((26000, "-0.1"), (26500, "-0.49"), (27000, "-0.8"))]
    assert scan.center(rows) == 26500
    worker.rotation.inventory["NDX", DAY, DAY] = scan.pairs(codes(), DAY)[DAY]
    first = worker.rotation.batch("NDX", DAY, AT)
    assert first != worker.rotation.batch("NDX", DAY, AT+10)


@pytest.mark.parametrize("invalid", [dict(delay_minutes=15), dict(symbol="other"),
                                     dict(result=[{}]*201), dict(result="bad")])
def test_unverified_tick_results_never_enter_observer(worker, monkeypatch, invalid):
    code = contract("NDXP")["symbol"]
    worker.rotation.activity[code] = (AT, 120, AT, 120)
    def get(http, stop, gate, cfg, endpoint, query):
        assert gate is worker.trades and endpoint == scan.TICKS
        assert query == dict(symbol=code, category="US_OPTION", count="200")
        return {**dict(symbol=code, delay_minutes=0, result=[]), **invalid}, int(AT*1e9), 0
    monkeypatch.setattr(scan, "get", get)
    with pytest.raises(scan.FeedFailure, match="unverified_ticks"):
        next(worker.options(None, {}))
    assert not list(worker.inbox.drain()) and code not in worker.rotation.last


def test_market_poll_cooldown_allows_other_route_and_records_possible_cut(worker, monkeypatch):
    code = contract("NDXP")["symbol"]
    worker.rotation.inventory["NDX", DAY, DAY] = scan.pairs(codes(), DAY)[DAY]
    worker.rotation.activity[code] = (AT, 120, AT, 120)
    worker.snapshots.finish(AT, "http_429", 75)
    rows = [dict(time=int(AT*1000)-i, price=4, volume=1) for i in range(200)]
    def get(http, stop, gate, cfg, endpoint, query):
        assert gate is worker.trades and endpoint == scan.TICKS
        return dict(symbol=code, result=rows, delay_minutes="0"), int(AT*1e9), 0
    monkeypatch.setattr(scan, "get", get)
    next(worker.options(None, {}))
    assert list(worker.inbox.drain()) == [("prints", code, AT, rows)]
    assert worker.rotation.last[code] == AT and worker.rotation.cuts == 1


def test_equities_use_bounded_extended_hours_polling(worker, monkeypatch):
    scan.time.now = AT+8.5*3600
    def get(http, stop, gate, cfg, endpoint, query):
        assert endpoint == scan.STOCKS_PATH and gate is qqq_health.stock_snapshots
        assert query["extend_hour_required"] == "true" and query["overnight_required"] == "false"
        assert set(query["symbols"].split(",")) == set(feed.BASKET)
        return [dict(symbol="SPY")], int(scan.time.now*1e9), 0
    monkeypatch.setattr(scan, "get", get)
    next(worker.equities(None, {}))
    assert list(worker.inbox.drain()) == [("stocks", None, scan.time.now, [dict(symbol="SPY")])]


def test_price_polling_and_queue_are_independent_of_qqq(worker, monkeypatch):
    monkeypatch.setattr(feed, "connection", (OWNER, "primary"))
    def get(http, stop, gate, cfg, endpoint, query):
        assert "QQQ" not in query["symbols"] and gate.admit(scan.time)
        scan.time.now += .15
        return [], int(scan.time.now*1e9), 0
    monkeypatch.setattr(scan, "get", get)
    assert next(worker.equities(None, {})) == pytest.approx(.35)
    assert worker.inbox.queue.empty() and worker.inbox.basket.qsize() == 1
    for _ in range(worker.inbox.basket.maxsize):
        worker.inbox.push(("stocks", None, AT, []), auxiliary=True)
    worker.inbox.push(("tick", "QQQ", AT, ()))
    assert worker.inbox.dropped == 1
    assert next(worker.inbox.drain())[:2] == ("tick", "QQQ")
    assert not hasattr(scan, "request") and not hasattr(scan, "SUBSCRIBE")
    assert worker.stock_ticks is not qqq_health.ticks
    assert worker.stock_ticks.target < worker.stock_ticks.limit


@pytest.mark.parametrize("root", ["SPY", "SPXW"])
def test_busy_options_take_deeper_window_with_no_extra_request(worker, monkeypatch, root):
    code = contract(root)["symbol"]
    worker.rotation.activity[code] = (AT, 900, AT, 400)
    rows = [dict(time=int(AT*1000)-i*100, price=4, volume=1) for i in range(1200)]
    calls = []

    def get(http, stop, gate, cfg, endpoint, query):
        calls.append(query)
        return dict(symbol=code, result=rows, delay_minutes=0), int(AT*1e9), 0
    monkeypatch.setattr(scan, "get", get)
    next(worker.options(None, {}))
    assert calls == [dict(symbol=code, category="US_OPTION", count="1200")]
    assert list(worker.inbox.drain()) == [("prints", code, AT, rows[:601])]
    assert worker.rotation.cuts == 0 and worker.rotation.expanded == 1
    assert worker.rotation.beyond_200 == 400
    # Receiving a full burst newer than the last execution still flags a possible cut.
    later = [dict(time=int(AT*1000)+2000-i) for i in range(1200)]
    worker.rotation.prints(code, dict(result=later, symbol=code, delay_minutes=0), 1200, AT+5)
    assert worker.rotation.cuts == 1


def test_invalid_time_order_never_moves_option_watermark(worker):
    code = contract("SPY")["symbol"]
    rows = [dict(time=int(AT*1000)+i) for i in (0, 1)]
    with pytest.raises(scan.FeedFailure, match="unordered_ticks"):
        worker.rotation.prints(code, dict(result=rows, symbol=code, delay_minutes=0), 1200, AT+1)
    assert not worker.rotation.last and not worker.rotation.newest


def test_quiet_hours_no_polling_or_external_requests(worker):
    # 7 PM on an ordinary Saturday.
    scan.time.now = AT+4*86400+8.5*3600
    assert next(worker.listings(None, {})) > 0
    assert next(worker.options(None, {})) > 0
    assert next(worker.equities(None, {})) > 0
    assert not list(worker.inbox.drain())
