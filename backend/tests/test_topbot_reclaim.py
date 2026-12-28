import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import pytest

from test_topbot_dom import _arm_dom, CONTRACT_ID, USER_A, db_session, open_exchange_session
from app.services import bot_service, qqq_collector, topbot_reclaim as wall, topbot_strategy as strategy
from app.services.qqq_collector import collector
from app.services.topbot_depth import WorkerDepthState, feed
from app.services.topbot_time_exit import process_time_exit

NOW = datetime(2026, 12, 16, 16, tzinfo=timezone.utc)
PARAMS = strategy.normalize_params({"revision": wall.REVISION})


def publish(monkeypatch, now=NOW, strike=500, price=20000):
    at = now.timestamp()
    data = dict(contract=CONTRACT_ID, has_today=True, qqq_at=at-2, future_at=at-2, valued=at-1,
                available=at, scopes={"today": dict(oldest=at-5,
                    expirations=[now.astimezone(wall.TRADING_TZ).date().isoformat()],
                    walls=[dict(side="C", rank=1, strike=strike, price=price),
                           dict(side="P", rank=1, strike=490, price=19600)])})
    from app.services.probabilistic_shadow import scope_hash
    for key, value in dict(latest={"today": data}, committed=data, owner=scope_hash(str(USER_A)),
                           problem=None, fresh_scopes={"today"}).items():
        monkeypatch.setattr(collector, key, value)
    return data


def tick(detector, book, now, offset, weight=1, *, spread=.5, gap=False):
    mid = 20000 + offset
    book.bids = {mid-spread/2-i*.25: 10+weight for i in range(10)}
    book.asks = {mid+spread/2+i*.25: 10-weight for i in range(10)}
    book.asks[mid+10] = 50000  # far levels must not affect the measured imbalance
    book.last_at = book.oldest_bbo_at = now
    book.connected = True
    detector.observe(book, now, discontinuity=gap)


def test_premarket_observations_cannot_start_setups_or_cross_the_bell(monkeypatch):
    bell = NOW.replace(hour=14, minute=30)
    approval = bell+timedelta(hours=5)
    for before in (7200, 301, 1):
        when = bell-timedelta(seconds=before)
        publish(monkeypatch, when)
        assert not wall.entry_open(when, reviewed_until=approval)
        assert not wall.primary_walls(collector.owner, CONTRACT_ID, when)
    assert wall.entry_open(bell, reviewed_until=approval)
    when = bell+timedelta(seconds=5)
    data = publish(monkeypatch, when)
    assert wall.primary_walls(collector.owner, CONTRACT_ID, when)
    data["premarket"] = True
    assert not wall.primary_walls(collector.owner, CONTRACT_ID, when)
    del data["premarket"]
    for inputs, field in ((data, "qqq_at"), (data, "future_at"), (data["scopes"]["today"], "oldest")):
        original = inputs[field]
        inputs[field] = bell.timestamp()-.01
        assert not wall.primary_walls(collector.owner, CONTRACT_ID, when)
        inputs[field] = original


def test_pending_archive_preserves_touch_and_original_clock(monkeypatch):
    old = publish(monkeypatch)
    c = qqq_collector.Collector()
    c.owner = collector.owner
    monkeypatch.setattr(qqq_collector, "collector", c)
    book = WorkerDepthState(CONTRACT_ID)
    detector = wall.Detector(USER_A, CONTRACT_ID, 1, {}, lambda: None)
    detector.touched = NOW.timestamp()
    started, release = Event(), Event()

    def archive(path, data):
        if data is not old:
            started.set()
            assert release.wait(5)

    monkeypatch.setattr(qqq_collector, "archive", archive)

    async def refresh():
        await c.publish_and_archive(None, old, None)
        tick(detector, book, NOW, 7)
        tick(detector, book, NOW+timedelta(seconds=.3), 0)
        new = deepcopy(old)
        new["available"] += .4
        new["scopes"]["today"]["walls"][0]["price"] += 1
        task = asyncio.create_task(c.publish_and_archive(None, new, None))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            assert c.latest["today"] is new and c.committed is old
            now = NOW+timedelta(seconds=.6)
            assert wall.primary_walls(c.owner, CONTRACT_ID, now)[0] == old["available"]
            tick(detector, book, now, 1)
            assert detector.setup["touch"]
        finally:
            release.set()
            await task
        assert c.committed is new and c.archiving is None
        now = NOW+timedelta(seconds=.9)
        assert wall.primary_walls(c.owner, CONTRACT_ID, now)[0] == new["available"]
        tick(detector, book, now, 2, weight=0)
        assert detector.signal["imbalance"] == 0
        assert detector.signal["reclaim"]["publication"] == old["available"]
        assert detector.signal["reclaim"]["price"] == 20000

    asyncio.run(refresh())


@pytest.mark.parametrize("failure", ["archive", "feed", "incomplete"])
def test_recovery_must_commit_before_walls_return(monkeypatch, failure):
    old = publish(monkeypatch)
    c = qqq_collector.Collector()
    c.owner = collector.owner
    monkeypatch.setattr(qqq_collector, "collector", c)
    now = NOW+timedelta(seconds=3)
    def read():
        return wall.primary_walls(c.owner, CONTRACT_ID, now)

    def write(path, data):
        if path == "failure" and failure == "archive":
            raise OSError("disk")
        assert read() is None

    monkeypatch.setattr(qqq_collector, "archive", write)
    asyncio.run(c.publish_and_archive("initial", old, None))
    assert read()
    if failure == "feed":
        c.problem = "failed refresh"
    else:
        bad = dict(old, available=old["available"]+1)
        if failure == "incomplete":
            bad["scopes"] = {"week": {}}
        asyncio.run(c.publish_and_archive("failure", bad, None))
        assert c.storage_warning == (failure == "archive")
    assert read() is None
    new = dict(old, available=old["available"]+2)
    asyncio.run(c.publish_and_archive("recovery", new, None))
    assert read()[0] == new["available"]


@pytest.mark.parametrize("fault", ["expired", "old_option", "changed", "partial", "wrong_day",
                                   "roll", "untracked", "failed_refresh", "future", "owner"])
def test_pending_write_cannot_override_invalid_inputs(monkeypatch, fault):
    old = publish(monkeypatch)
    new = deepcopy(old)
    new["available"] += .5
    scope = new["scopes"]["today"]
    owner = collector.owner
    monkeypatch.setattr(collector, "latest", {"today": new})
    monkeypatch.setattr(collector, "archiving", new)
    if fault == "expired": old["future_at"] = NOW.timestamp()-19
    if fault == "old_option": old["scopes"]["today"]["oldest"] = NOW.timestamp()-29
    if fault == "changed": scope["walls"][0]["strike"] += 1
    if fault == "partial": scope["walls"].pop()
    if fault == "wrong_day": scope["expirations"] = ["2026-12-17"]
    if fault == "roll": new["contract"] = "other"
    if fault == "untracked": collector.archiving = None
    if fault == "failed_refresh": collector.problem = "failed"
    if fault == "future": new["available"] += 2
    if fault == "owner": owner = "wrong"
    assert wall.primary_walls(owner, CONTRACT_ID, NOW+timedelta(seconds=1)) is None
    assert wall.primary_walls(owner, CONTRACT_ID, NOW+timedelta(seconds=1), dict(side="C", strike=500)) is None


@pytest.mark.parametrize("side", ["C", "P"])
@pytest.mark.parametrize("phase", ["touch", "confirmed"])
def test_only_active_unchanged_wall_survives_opposite_refresh(monkeypatch, side, phase):
    # December 23: the 670 call held through a 665 -> 667 put refresh.
    # Mirror it for a put setup, including the recheck before the write finishes.
    run = fake_run()
    config = SimpleNamespace(contract_id=CONTRACT_ID)
    book = WorkerDepthState(CONTRACT_ID)
    stream = {"state": book}
    monkeypatch.setitem(feed.streams, (str(USER_A), CONTRACT_ID), stream)
    wall.checkpoint(run, config, lambda: None, NOW, {})
    detector = stream["reclaims"][9001]
    old = publish(monkeypatch, strike=670)
    active, other = old["scopes"]["today"]["walls"]
    active["side"] = side
    other.update(side="P" if side == "C" else "C", strike=665)
    tick(detector, book, NOW, 7)
    tick(detector, book, NOW+timedelta(seconds=.3), 0)
    new = deepcopy(old)
    new["scopes"]["today"]["walls"][1]["strike"] = 667
    new["available"] += .4 if phase == "touch" else .8
    def begin_write():
        monkeypatch.setattr(collector, "latest", {"today": new})
        monkeypatch.setattr(collector, "archiving", new)
    if phase == "touch":
        begin_write()
    tick(detector, book, NOW+timedelta(seconds=.6), 2.75)
    if phase == "confirmed":
        begin_write()
    at = NOW+timedelta(seconds=1.445)
    tick(detector, book, at, 3)
    assert wall.primary_walls(collector.owner, CONTRACT_ID, at) is None
    assert wall.primary_walls(collector.owner, CONTRACT_ID, at, other) is None
    ticket = wall.checkpoint(run, config, lambda: None, at, {})
    wall.release(ticket)
    recheck = NOW+timedelta(seconds=1.461)
    depth = wall.snapshot(USER_A, 9001, CONTRACT_ID, now=recheck)
    assert depth["ready"] and depth["reclaim"]["publication"] == old["available"]
    assert depth["reclaim"]["price"] == 20000
    assert not strategy.entry_recheck_failures(depth, depth["episode_at"], "BUY", PARAMS)
    # A changed strike on the setup's own side still vetoes dispatch.
    new["scopes"]["today"]["walls"][0]["strike"] += 1
    assert not wall.snapshot(USER_A, 9001, CONTRACT_ID, now=recheck)["ready"]
    tick(detector, book, NOW+timedelta(seconds=1.8), 3)
    assert detector.signal is None


def approach(monkeypatch, run, now=NOW, direction=1, weight=1, *, filled=(), reviewed_until=None):
    publish(monkeypatch, now)
    book = WorkerDepthState(CONTRACT_ID)
    stream = {"state": book}
    monkeypatch.setitem(feed.streams, (str(USER_A), CONTRACT_ID), stream)
    config = SimpleNamespace(contract_id=CONTRACT_ID)
    wakes = []
    wall.release(wall.checkpoint(run, config, lambda: wakes.append(1), now, dict(filled),
                                 reviewed_until=reviewed_until))
    detector = stream["reclaims"][9001]
    for i, offset in enumerate([6, 4, 0, 2]):
        at = now + timedelta(seconds=i*.3)
        if i == 1:
            publish(monkeypatch, at, price=20003)
        tick(detector, book, at, offset*direction, weight*direction)
    return book, detector, wakes


def fake_run(**kwargs):
    return SimpleNamespace(user_id=USER_A, account_id=9001, bot_config_id=40, id=1, raw_state=kwargs)


def test_late_review_cannot_extend_detection_evaluation_or_recheck(monkeypatch):
    close = NOW.replace(hour=21)
    last = close.replace(hour=19, minute=30) - timedelta(seconds=126)
    now = last - timedelta(seconds=1)
    run = fake_run()
    config = SimpleNamespace(contract_id=CONTRACT_ID)
    assert not approach(monkeypatch, run, NOW.replace(hour=20), reviewed_until=close)[2]
    _, detector, wakes = approach(monkeypatch, run, now, reviewed_until=close)
    assert wakes == [1]
    wall.release(wall.checkpoint(run, config, lambda: None, last, {}, reviewed_until=close))
    quote = wall.snapshot(USER_A, 9001, CONTRACT_ID, now=last)
    assert quote["ready"]
    assert strategy.evaluate([], strategy_params=PARAMS, observation=quote,
                             now=last + timedelta(milliseconds=1), reviewed_until=close).action == "HOLD"
    assert strategy.evaluate([], strategy_params=PARAMS, observation=quote, now=last, reviewed_until=close).action == "BUY"
    assert not wall.snapshot(USER_A, 9001, CONTRACT_ID, now=last + timedelta(milliseconds=1))["ready"]
    wall.checkpoint(run, config, lambda: None, last, {})
    assert detector.reviewed_until is None and not wall.snapshot(USER_A, 9001, CONTRACT_ID, now=last)["ready"]


@pytest.mark.parametrize("direction,side", [(1, "BUY"), (-1, "SELL")])
def test_checkpoint_once_and_retry_fresh_reclaim_without_fill(monkeypatch, direction, side):
    run = fake_run()
    book, detector, wakes = approach(monkeypatch, run, direction=direction)
    assert wakes == [1]
    assert detector.signal["reclaim"]["price"] == 20000
    at = NOW + timedelta(seconds=1)
    def snapshot():
        return wall.snapshot(USER_A, 9001, CONTRACT_ID, now=at)
    config = SimpleNamespace(contract_id=CONTRACT_ID)
    ticket = wall.checkpoint(run, config, lambda: None, at, {})
    assert not snapshot()["ready"]
    wall.release(ticket)
    assert strategy.qualifying_action(snapshot(), PARAMS) == side
    assert not wall.snapshot(USER_A, 9002, CONTRACT_ID, now=at)["ready"]
    assert not wall.snapshot(USER_A, 9001, CONTRACT_ID, now=at+timedelta(seconds=2))["ready"]
    assert run.raw_state["wall_reclaim"]["used"] == []
    assert run.raw_state["wall_reclaim"]["until"] == 0
    assert wall.checkpoint(run, config, lambda: None, at, {}) is None
    assert not snapshot()["ready"]
    _, retry, wakes = approach(monkeypatch, run, NOW+timedelta(seconds=10), direction)
    assert wakes == [1] and strategy.qualifying_action(retry.signal, PARAMS) == side
    assert retry.signal["episode_at"] != detector.signal["episode_at"]


def test_fill_clock_across_runs_and_days_ignores_legacy_confirmation_wait(monkeypatch):
    run = fake_run(wall_reclaim=dict(day="2026-12-16", used=["C:500", "C:501"], until=NOW.timestamp()+10))
    _, retry, wakes = approach(monkeypatch, run)
    assert wakes and retry.signal
    assert run.raw_state["wall_reclaim"]["until"] == 0 and not retry.used
    # An entry on another wall came back during the checkpoint. Its actual
    # execution, not confirmation or discovery, anchors the cross-wall wait.
    config = SimpleNamespace(contract_id=CONTRACT_ID)
    at = NOW+timedelta(seconds=1)
    fills = {"C:501": NOW.timestamp()-.5, "P:490": NOW.timestamp()-50}
    wall.release(wall.checkpoint(run, config, lambda: None, at, fills))
    assert not wall.snapshot(USER_A, 9001, CONTRACT_ID, now=at)["ready"]
    assert run.raw_state["wall_reclaim"]["used"] == ["C:501", "P:490"]
    assert run.raw_state["wall_reclaim"]["until"] == NOW.timestamp()+125.5
    run.id += 1
    _, waiting, wakes = approach(monkeypatch, run, NOW+timedelta(seconds=124), -1, filled=fills)
    assert not wakes and not waiting.signal
    _, fresh, wakes = approach(monkeypatch, run, NOW+timedelta(seconds=125.5), -1, filled=fills)
    assert wakes == [1] and fresh.signal
    fills["C:500"] = NOW.timestamp()+127
    _, restarted, wakes = approach(monkeypatch, run, NOW+timedelta(seconds=254), -1, filled=fills)
    assert not wakes and restarted.signal is None and restarted.reason == "Level already used today"
    assert restarted.until == NOW.timestamp()+253
    _, tomorrow, _ = approach(monkeypatch, run, NOW+timedelta(days=1), -1)
    assert tomorrow.signal


@pytest.mark.parametrize("direction,side", [(1, "BUY"), (-1, "SELL")])
@pytest.mark.parametrize("weight", [0, .3, -3])
def test_price_reclaim_expires_then_requires_fresh_approach(monkeypatch, direction, side, weight):
    book, detector, wakes = approach(monkeypatch, fake_run(), direction=direction, weight=weight)
    assert wakes == [1] and not detector.used
    assert detector.signal["imbalance"] == pytest.approx(direction*weight/10)
    assert detector.signal["reclaim"]["imbalance_required"] is False
    assert strategy.qualifying_action(detector.signal, PARAMS) == side
    assert detector.until == 0
    for i, offset in enumerate([2, 1, 0, 2]):
        tick(detector, book, NOW+timedelta(seconds=1.3+i*.3), offset*direction)
    assert wakes == [1] and not detector.signal
    for i, offset in enumerate([7, 0, 2]):
        tick(detector, book, NOW+timedelta(seconds=2.5+i*.3), 3+offset*direction)
    assert wakes == [1, 1] and detector.signal and detector.until == 0


@pytest.mark.parametrize("fault", ["stale", "owner", "delivery", "storage", "expired", "strike", "gap",
                                   "band", "wide", "late", "partial", "stale_book", "old_quote", "shallow"])
def test_cannot_enter_invalid_or_discontinuous_setup(monkeypatch, fault):
    data = publish(monkeypatch)
    detector = wall.Detector(USER_A, CONTRACT_ID, 1, {}, lambda: None)
    detector.touched = NOW.timestamp()
    book = WorkerDepthState(CONTRACT_ID)
    tick(detector, book, NOW, 7)
    tick(detector, book, NOW+timedelta(seconds=.5), 0)
    assert detector.setup["touch"]
    if fault == "stale": data["future_at"] -= 20
    if fault == "owner": monkeypatch.setattr(collector, "owner", "other")
    if fault == "delivery": data["contract"] = "other"
    if fault == "storage": monkeypatch.setattr(collector, "committed", None)
    if fault == "expired": data["scopes"]["today"]["expirations"] = ["2026-12-17"]
    if fault == "strike": publish(monkeypatch, strike=501)
    if fault == "band": tick(detector, book, NOW+timedelta(seconds=.75), -6)
    if fault == "late": detector.setup["approach"] -= 30
    if fault in ("partial", "stale_book", "old_quote"):
        if fault == "partial": book.bids.clear()
        elif fault == "old_quote": book.oldest_bbo_at -= timedelta(seconds=3)
        else: book.last_at -= timedelta(seconds=3)
        detector.observe(book, NOW+timedelta(seconds=.75))
    tick(detector, book, NOW+timedelta(seconds=1), 1.875 if fault == "shallow" else 2,
         gap=fault == "gap", spread=1.5 if fault == "wide" else .5)
    assert not detector.signal


def test_reserved_close_and_locked_parameters():
    assert wall.entry_open(NOW.replace(hour=14, minute=30))
    assert not wall.entry_open(NOW.replace(hour=14, minute=29))
    assert wall.entry_open(NOW.replace(hour=19, minute=27, second=54))
    assert not wall.entry_open(NOW.replace(hour=19, minute=27, second=55))
    assert strategy.normalize_params(PARAMS) == PARAMS
    assert "hold_seconds" not in PARAMS
    assert strategy.normalize_params({**PARAMS, "hold_seconds": 120}) == PARAMS
    for edit in (dict(entry_contracts=2), dict(exit_mode="trailing"), dict(entry_imbalance_threshold=.2),
                 dict(hold_seconds=300)):
        with pytest.raises(ValueError):
            strategy.normalize_params({**PARAMS, **edit})


def test_saved_wall_settings_cannot_reinstate_timer_on_new_orders(monkeypatch):
    from app.services.topbot_runner import runner_plan
    legacy = {**PARAMS, "hold_seconds": 120}
    def deadline():
        plan = runner_plan(NOW, exit_mode="fixed", params=legacy)
        assert "hold_seconds" not in plan
        return datetime.fromisoformat(plan["deadline"])
    assert deadline() == NOW.replace(hour=19, minute=30)
    early = NOW + timedelta(minutes=45)
    monkeypatch.setattr(wall, "equity_window", lambda dt: (dt.timestamp()-600, early.timestamp()))
    assert deadline() == early
    monkeypatch.setattr(wall, "equity_window", lambda dt: None)
    assert deadline() == NOW


def test_worker_receives_best_quote_age_independently_of_latest_delta():
    import asyncio
    from app.services.projectx_order_book import MarketByPriceBook, ProjectXMarketDepthSession, TimedDepthQueue
    from app.services.topbot_evidence import normalized
    source = MarketByPriceBook(CONTRACT_ID)
    for i in range(10):
        for kind, sign in ((1, 1), (2, -1)):
            source.apply(dict(type=kind, timestamp=NOW.isoformat(), price=20000+sign*(i+1)*.25, volume=10))
    state = WorkerDepthState(CONTRACT_ID)
    queue, ordinary = TimedDepthQueue(), asyncio.Queue()
    channel = SimpleNamespace(book=source, subscribers=[queue, ordinary])
    def send(event, at):
        ProjectXMarketDepthSession._broadcast_to_channel_locked(None, channel, event)
        assert "oldest_bbo_at" not in ordinary.get_nowait()["data"]
        state.apply(normalized(queue.get_nowait()), at)
    send({"event": "snapshot", "data": source.snapshot()}, NOW)
    assert wall.top_ten(state, NOW)["imbalance"] == 0
    for seconds in (1, 2, 3):
        at = NOW + timedelta(seconds=seconds)
        update = source.apply(dict(type=1, timestamp=at.isoformat(), price=20002, volume=seconds))
        send({"event": "update", "data": update}, at)
    assert state.last_at == at and state.oldest_bbo_at == NOW
    assert wall.top_ten(state, at) is None


def test_wall_settings_survive_start_on_another_delivery(db_session, monkeypatch):
    from app.services.topbot import prepare_topbot
    from test_bot_execution_safety import _add_account_and_config
    for key in ("TOPSIGNAL_LIVE_EXECUTION_ENABLED", "TOPSIGNAL_BOT_WORKER_ENABLED", "TOPSIGNAL_BOT_WORKER_ALLOW_LIVE_EXECUTION"):
        monkeypatch.setenv(key, "true")
    _, config = _add_account_and_config(db_session, enabled=False, execution_mode="live")
    config.strategy_type = "topbot_adaptive"
    config.strategy_params = {**PARAMS, "hold_seconds": 120, "daily_loss_limit": 500, "daily_pnl_limit": 800,
                              "auto_roll_mnq": True, "practice_auto_resume": True}
    db_session.commit()
    params = config.strategy_params.copy()
    params.pop("hold_seconds")
    restarted = prepare_topbot(db_session, user_id=USER_A, account_id=9001, dry_run=False,
                               contract_id="CON.F.US.MNQ.H27")
    assert restarted.strategy_params == params and restarted.trading_start_time == "09:30"
    assert restarted.max_daily_loss == 500 and restarted.order_size == restarted.max_contracts == 1


@pytest.mark.parametrize("scenario", ["weaken", "incomplete", "expired", "session", "legacy", "take_profit", "initial_stop",
                                      "reviewed_take_profit", "reviewed_initial_stop", "reviewed_late_expiry"])
def test_broker_dispatch_brackets_and_session_close(db_session, monkeypatch, open_exchange_session, scenario):
    armed, client, token, _ = _arm_dom(db_session, monkeypatch)
    config = armed.config
    config.strategy_params = PARAMS.copy()
    config.order_size = config.max_contracts = config.max_open_position = 1
    db_session.commit()
    now = datetime.now(timezone.utc)
    # The synthetic book stops ticking during database and audit work. Give
    # its observations a market clock independent of the test host's speed.
    class BookClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.at.astimezone(tz) if tz else cls.at.replace(tzinfo=None)

    BookClock.at = now
    monkeypatch.setattr(wall, "datetime", BookClock)
    monkeypatch.setattr(wall, "equity_window", lambda dt: (now.timestamp()-3600, now.timestamp()+3600))
    reviewed = scenario.startswith("reviewed_")
    expiry = None
    if reviewed:
        from app.services import practice_session
        expiry = now + timedelta(hours=1)
        if scenario == "reviewed_late_expiry":
            # A stale later approval cannot make the provider retry deadline later.
            monkeypatch.setattr("app.services.topbot_session.runner_window",
                                lambda *a, **kw: (now - timedelta(hours=4), now + timedelta(hours=1)))
            expiry = now + timedelta(minutes=90)
            monkeypatch.setattr(wall, "equity_window", lambda dt: (now.timestamp()-3600, expiry.timestamp()))
        monkeypatch.setattr(practice_session, "reviewed_until", lambda config: expiry)
        monkeypatch.setattr(wall, "position_cutoff", lambda dt, **kw: now + timedelta(minutes=90))
    book, detector, _ = approach(monkeypatch, armed.run, now-timedelta(seconds=1),
                                 weight=0 if scenario == "weaken" else 1, reviewed_until=expiry)
    ticket = wall.checkpoint(armed.run, config, lambda: None, now, wall.filled_levels(db_session, armed.run, now),
                             reviewed_until=expiry)
    db_session.commit()
    wall.release(ticket)
    assert detector.released
    if scenario in ("weaken", "incomplete", "expired"):
        from app.services import topbot_audit
        original = topbot_audit.client_for
        def weaken_before_dispatch(*args, **kwargs):
            if kwargs.get("entry_check"):
                if scenario == "incomplete":
                    book.bids.pop(min(book.bids))
                elif scenario == "expired":
                    # Fresh quotes cannot revive a signal more than two seconds old.
                    BookClock.at = datetime.fromtimestamp(detector.confirmed_at, timezone.utc) + timedelta(seconds=2.001)
                    book.last_at = book.oldest_bbo_at = BookClock.at
                else:
                    book.bids = {price: 1 for price in book.bids}
            return original(*args, **kwargs)
        monkeypatch.setattr(topbot_audit, "client_for", weaken_before_dispatch)
    result = bot_service.evaluate_bot_config(db_session, user_id=USER_A, config=config, account=None,
        client=client, run=armed.run, dry_run=False, confirm_live_order_routing=True, worker_lease_token=token)
    entry = result.order_attempt
    assert entry, [(e.code, e.message) for e in result.risk_events]
    assert not wall.filled_levels(db_session, armed.run, now)
    if scenario in ("incomplete", "expired"):
        assert entry.status == "blocked" and not client.place_order_calls
        assert "depth_unavailable" in entry.raw_request["entryEvidence"]["dispatch"]["failed_checks"]
        return
    assert entry.status == "submitted", [(e.code, e.message) for e in result.risk_events]
    assert entry.side == "BUY" and entry.size == 1
    if scenario == "weaken":
        evidence = entry.raw_request["entryEvidence"]
        assert evidence["recheck"]["required_imbalance"] is None
        for stage in ("signal", "recheck", "pre_submit"):
            assert evidence[stage]["imbalance"] == 0
        assert evidence["dispatch"]["imbalance"] == pytest.approx(-9/11)
        assert evidence["dispatch"]["failed_checks"] == []
    call, = client.place_order_calls
    assert call["stop_loss_bracket"] == {"ticks": 96, "type": 4}
    assert call["take_profit_bracket"] == {"ticks": 144, "type": 1}
    assert entry.raw_request["strategySnapshot"]["initial_risk_usd"] == 48
    plan = entry.raw_request["timeExit"]
    assert "hold_seconds" not in plan
    assert "hold_seconds" not in entry.raw_request["strategySnapshot"]["rules"]["entry"]
    cutoff = datetime.fromisoformat(plan["deadline"])
    assert cutoff > now+timedelta(minutes=50)
    if scenario == "legacy":
        # An older trade has its own immutable exit terms, even on restart.
        plan = dict(plan, hold_seconds=120, session_cutoff=plan["deadline"],
                    deadline=(now+timedelta(seconds=120)).isoformat())
        entry.raw_request = {**entry.raw_request, "timeExit": plan}
        db_session.commit()
    fill = datetime.fromisoformat(plan["prepared_at"]) + timedelta(seconds=1)
    client.trades = [dict(account_id=9001, contract_id=CONTRACT_ID, order_id=entry.provider_order_id,
                     side="BUY", size=1, price=20002.25, timestamp=fill, fees=.61, voided=False)]
    client.positions = [dict(account_id=9001, contract_id=CONTRACT_ID, signed_size=1)]
    client.open_orders = [dict(order_id=str(kind), account_id=9001, contract_id=CONTRACT_ID, order_type=kind,
        side=1, status=1, parent_order_id=entry.provider_order_id, size=1, raw_payload=price)
        for kind, price in [(4, {"stopPrice":19978.25}), (1, {"limitPrice":20038.25})]]
    def check(seconds):
        process_time_exit(db_session, entry_id=entry.id, client=client, worker_lease_token=token,
                          now=fill+timedelta(seconds=seconds))
        db_session.commit()
        return entry.raw_request["timeExit"]
    plan = check(3)
    assert wall.filled_levels(db_session, armed.run, now) == {"C:500": fill.timestamp()}
    assert plan["runner"]["confirmed_target"] == 20038.25
    if reviewed:
        assert call["submit_before"] == cutoff - timedelta(seconds=126) + timedelta(microseconds=1)
        assert entry.raw_request["strategySnapshot"]["rules"]["exit"]["cutoff_policy"] == "protected_1607_et"
        assert datetime.fromisoformat(plan["deadline"]) == now + timedelta(minutes=90)
        monkeypatch.setattr(practice_session, "reviewed_until", lambda config: None)
        assert cutoff <= now + timedelta(hours=1)
        assert check((cutoff-fill).total_seconds())["status"] == "pending"
        assert not client.close_position_calls
        assert len(client.open_orders) == 2
        scenario = scenario.removeprefix("reviewed_")
    if scenario == "legacy":
        assert datetime.fromisoformat(plan["deadline"]) == fill+timedelta(seconds=120)
        check(119)
        assert not client.close_position_calls
        assert check(120)["runner_exit_reason"] == "time_limit"
    else:
        if not reviewed:
            for elapsed in (119, 120, 126, 600):
                assert datetime.fromisoformat(check(elapsed)["deadline"]) == cutoff
                assert not client.close_position_calls
        if scenario in {"take_profit", "initial_stop"}:
            held = 4200 if reviewed else 900
            order_id, price = ("1", 20038.25) if scenario == "take_profit" else ("4", 19978.25)
            client.positions, client.open_orders = [], []
            client.trades.append(dict(account_id=9001, contract_id=CONTRACT_ID, order_id=order_id,
                side="SELL", size=1, price=price, timestamp=fill+timedelta(seconds=held), fees=.61, voided=False))
            closed = check(held+1)["runner"]
            assert wall.filled_levels(db_session, armed.run, now) == {"C:500": fill.timestamp()}
            assert closed["stats_status"] == "complete" and closed["exit_reason"] == scenario
            assert closed["hold_seconds"] == held and closed["exit_price"] == price
            assert not client.close_position_calls
            return
        safety_close = now + timedelta(minutes=90) if reviewed else cutoff
        assert check((safety_close-fill).total_seconds())["runner_exit_reason"] == "session_cutoff"
    assert client.close_position_calls == [dict(account_id=9001, contract_id=CONTRACT_ID)]
