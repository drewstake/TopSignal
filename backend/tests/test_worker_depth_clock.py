"""Depth scheduling uses observation time after slow database/provider work."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import app.bot_worker as worker
from app.models import BotConfig, BotRun
from app.services import forward_results, market_archive, topbot_audit, topbot_depth, topbot_strategy
from test_bot_worker import session_factory, _runtime, _seed_run


@pytest.mark.parametrize('side,age,persistence,expected', [
    ('BUY', .1, 35.5, True),
    ('SELL', .1, 35.5, True),
    ('BUY', .1, 30, True),
    ('BUY', .1, 29.9, False),
    ('BUY', 3, 35.5, False),
    ('BUY', -.1, 35.5, False),
])
def test_worker_checks_depth_after_io_and_preserves_entry_gates(
    session_factory, monkeypatch, side, age, persistence, expected,
):
    poll_started = datetime(2026, 11, 2, 18, 2, tzinfo=timezone.utc)
    # A new tick arrives while the cycle is loading its run and credentials.
    checked_at = poll_started + timedelta(seconds=10)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return checked_at.astimezone(tz) if tz else checked_at.replace(tzinfo=None)

    monkeypatch.setattr(topbot_depth, 'datetime', Clock)
    _seed_run(session_factory, started_at=poll_started - timedelta(hours=1))
    contract = 'CON.F.US.MNQ.H26'
    with session_factory() as db:
        config = db.get(BotConfig, 1)
        config.strategy_type = 'topbot_adaptive'
        config.strategy_params = dict(topbot_strategy.DEFAULTS)
        db.commit()

    feed = topbot_depth.DepthFeed()
    book = topbot_depth.DepthState(contract, .1)
    book.connected = True
    book.bids = {20000: 800 if side == 'BUY' else 1200}
    book.asks = {20000.25: 1200 if side == 'BUY' else 800}
    book.last_at = checked_at - timedelta(seconds=age)
    book.episode_at = book.last_at - timedelta(seconds=persistence)
    feed.streams[('user-a', contract)] = {'state': book, 'touched': 0}
    monkeypatch.setattr(topbot_depth, 'feed', feed)
    monkeypatch.setattr(feed, 'ensure', lambda *a, **kw: None)
    # This is between candle boundaries: only the qualifying DOM can trigger it.
    monkeypatch.setattr(worker, '_evaluation_is_due', lambda *a, **kw: False)
    monkeypatch.setattr(market_archive, 'prepare_decision', lambda result: None)
    monkeypatch.setattr(forward_results, 'prepare_committed_record', lambda result: None)
    monkeypatch.setattr(topbot_audit, 'record', lambda *a, **kw: None)
    runtime = _runtime(session_factory)
    monkeypatch.setattr(runtime, '_client_for_user', lambda owner: object())
    evaluations = []

    def evaluate(db, **kwargs):
        observation = feed.snapshot('user-a', contract)
        signal = topbot_strategy.evaluate([], strategy_params=kwargs['config'].strategy_params,
                                         observation=observation, now=checked_at)
        evaluations.append(signal.action)
        assert kwargs['worker_lease_token'] is not None
        assert kwargs['preserve_run_on_transient_pre_routing_error'] is True
        return SimpleNamespace(run=kwargs['run'], risk_events=[], status='dry_run_attempt')

    monkeypatch.setattr(worker, 'evaluate_bot_config', evaluate)
    arguments = dict(run_id=1, now=poll_started, startup_recovery=False,
                     blocked_accounts=set(), probe_provider=False, probed_users=set())
    result = runtime._process_run(**arguments)
    assert result['evaluated'] is expected
    assert evaluations == ([side] if expected else [])
    if expected:
        with session_factory() as db:
            assert db.get(BotRun, 1).raw_state['dom_episode_evaluated'] == book.episode_at.isoformat()
        # The same qualifying episode must not produce another evaluation.
        assert runtime._process_run(**arguments)['evaluated'] is False
        assert evaluations == [side]


@pytest.mark.parametrize("afternoon,reviewed", [(False, False), (False, True), (True, False), (True, True)])
def test_neutral_wall_reclaim_wakes_worker_once_between_candles(session_factory, monkeypatch, afternoon, reviewed):
    from app.services import practice_session, topbot_profit_guard, topbot_reclaim as reclaim

    now = datetime(2026, 12, 17, 20 if afternoon else 15, 12, 35, tzinfo=timezone.utc)
    end = now.replace(hour=21, minute=0, second=0) if reviewed else None
    _seed_run(session_factory, started_at=now - timedelta(minutes=30), dry_run=not (afternoon or reviewed))
    monkeypatch.setattr(practice_session, "reviewed_until", lambda config: end)
    monkeypatch.setattr(worker, "_background_live_execution_enabled", lambda: True)
    monkeypatch.setattr(topbot_profit_guard, "poll", lambda *args, **kw: {"trigger": None})
    params = topbot_strategy.normalize_params(dict(revision=reclaim.REVISION,
        initial_stop_points=50, take_profit_points=70))
    with session_factory() as db:
        config = db.get(BotConfig, 1)
        config.strategy_type = 'topbot_adaptive'
        config.strategy_params = params
        db.commit()

    depth = dict(ready=True, episode_at=now.isoformat(), persistence_seconds=0, imbalance=0,
                 bid_levels=10, ask_levels=10, bid=27390, ask=27390.75,
                 reclaim=dict(direction=-1, price=27392.75, strike=660, side="C"))
    windows = []
    def checkpoint(*args, reviewed_until):
        windows.append(reviewed_until)

    monkeypatch.setattr(reclaim, 'checkpoint', checkpoint)
    monkeypatch.setattr(reclaim, 'snapshot', lambda *args: depth)
    monkeypatch.setattr(topbot_depth.feed, 'ensure', lambda *args, **kw: None)
    monkeypatch.setattr(worker, '_evaluation_is_due', lambda *args, **kw: False)
    monkeypatch.setattr(market_archive, 'prepare_decision', lambda result: None)
    monkeypatch.setattr(forward_results, 'prepare_committed_record', lambda result: None)
    monkeypatch.setattr(topbot_audit, 'record', lambda *args, **kw: None)
    runtime = _runtime(session_factory)
    monkeypatch.setattr(runtime, '_client_for_user', lambda owner: object())
    actions = []

    def evaluate(db, **kwargs):
        signal = topbot_strategy.evaluate([], strategy_params=kwargs['config'].strategy_params,
                                          observation=depth, now=now, reviewed_until=windows[-1])
        actions.append(signal.action)
        assert signal.raw_payload["protective_stop_ticks"] == 200
        assert signal.raw_payload["take_profit_ticks"] == 280
        return SimpleNamespace(run=kwargs['run'], risk_events=[], status='dry_run_attempt')

    monkeypatch.setattr(worker, 'evaluate_bot_config', evaluate)
    arguments = dict(run_id=1, now=now, startup_recovery=False,
                     blocked_accounts=set(), probe_provider=False, probed_users=set())
    expected = not afternoon
    assert runtime._process_run(**arguments)['evaluated'] is expected
    assert windows == [end]
    assert not runtime._process_run(**arguments)['evaluated']
    assert actions == (['SELL'] if expected else [])
