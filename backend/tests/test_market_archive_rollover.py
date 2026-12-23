from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from app import bot_worker
from app.services import market_archive as archive
from app.services import market_archive_collector as collector
from app.services import market_archive_events, market_archive_scope as scopes
from test_bot_worker import _runtime, _seed_run, session_factory
from test_market_archive import CONTRACT as DEC, OTHER as MAR, Provider

CONFIG = 'scope:mnq-primary'
NOW = datetime(2026, 12, 23, 23, 24, tzinfo=timezone.utc)
JUN = 'CON.F.US.MNQ.M27'
OWNER = 'user-a'


def active(contract):
    return dict(id=contract, symbol_id='F.US.MNQ', active_contract=True, tick_size=.25, tick_value=.5)


class Market(Provider):
    def __init__(self):
        super().__init__()
        self.rows = [active(MAR)]
        self.searches = 0

    def search_contracts(self, *, search_text, live):
        assert search_text == 'MNQ' and live is False
        self.searches += 1
        return self.rows


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('TOPSIGNAL_MARKET_ARCHIVE_ENABLED', 'true')
    monkeypatch.setenv('TOPSIGNAL_MARKET_COLLECTION_ENABLED', 'true')
    monkeypatch.setenv('TOPSIGNAL_DATABENTO_CACHE_DIR', str(tmp_path))
    monkeypatch.setenv('TOPSIGNAL_MARKET_COLLECTION_SCOPES', json.dumps([
        dict(id='mnq-primary', owner=OWNER, account=101, contracts=[DEC])]))
    monkeypatch.setattr(scopes, '_deliveries', {})
    monkeypatch.setattr(scopes, '_health', {})
    monkeypatch.setattr(archive, '_health', {})
    monkeypatch.setattr(collector, 'sleep', lambda seconds: None)
    result = archive.Archive(OWNER)
    with result.transaction() as db:
        archive.set_state(db, 'config-contract:'+CONFIG, DEC)
        archive.set_state(db, 'cursor:'+DEC, archive.stamp(NOW))
        archive.refresh_day(db, DEC, NOW.date(), NOW, archive.stamp(NOW))
    return result


def test_roll_backfills_separate_minutes_with_restart_and_no_bot(store, session_factory, monkeypatch):
    _seed_run(session_factory)
    market = Market()
    scope, = scopes.configured_scopes()
    assert scopes.delivery(scope) == ((), 'delivery_pending')
    for minute in range(9):
        if minute == 1:
            scopes._deliveries.clear()  # Cold process, old environment seed
        assert collector.collect(OWNER, 101, CONFIG, DEC, market, now=NOW+timedelta(minutes=minute)) >= 0
        assert scopes.delivery(scope) == ((MAR,), None)
    assert market.searches == 10  # Second read only for a transition
    assert all(call['contract_id'] == MAR and not call['live'] for call in market.calls)
    assert len(market.calls) <= 18
    with store.reader() as db:
        assert archive.get_state(db, 'cursor:'+DEC) == archive.stamp(NOW)
        assert archive.get_state(db, 'config-contract:'+CONFIG) == MAR
        roll, = db.execute("SELECT payload FROM events WHERE kind='contract_roll'")
        assert archive.unpack(roll[0])['previous_contract'] == DEC
        assert not db.execute('SELECT 1 FROM heads WHERE stream=?', (archive.stream_key(DEC),)).fetchone()
    status = archive.status(OWNER, days=10)
    assert status['active_contract'] == MAR
    assert status['other_coverage'][0]['contract'] == DEC
    assert status['other_coverage'][0]['missing'] == 1380
    assert all(r['contract'] == MAR and not r['missing'] for r in status['coverage'])
    assert [r['day'] for r in status['coverage'] if r['observed'] == 1380] == [
        '2026-12-23', '2026-12-22', '2026-12-21', '2026-12-18', '2026-12-17']

    # Exercise the worker's existing stream replacement with no active run IDs.
    monkeypatch.setattr(market_archive_events, 'resume', lambda owner: None)
    monkeypatch.setattr(collector, 'request_collection', lambda *args: None)
    monkeypatch.setattr(bot_worker, 'create_streaming_runtime',
                        lambda **kw: SimpleNamespace(**kw, start=lambda: None, stop=lambda: True))
    worker = _runtime(session_factory)
    worker._replace_snapshot(owns_lease=True)
    worker._sync_archive_collection()
    worker._sync_account_streams([])
    assert worker._account_streams[OWNER, 101].archive_contracts == (MAR,)
    assert scopes.health(OWNER)['scopes'][0]['contracts'] == (MAR,)
    market.rows = [active(JUN)]
    collector.collect(OWNER, 101, CONFIG, DEC, market, now=NOW+timedelta(days=90))
    worker._sync_account_streams([])
    assert worker._account_streams[OWNER, 101].archive_contracts == (JUN,)


@pytest.mark.parametrize('rows', [[], [active(MAR), active(DEC)], [active(JUN)], [active('CON.F.US.MNQ.U26')],
                                  [dict(active(MAR), tick_value=5)], [dict(active(MAR), symbol_id='F.US.NQ')]])
def test_invalid_or_unexpected_delivery_cannot_move_archive(store, rows):
    market = Market()
    market.rows = rows
    collector._collect_safe(OWNER, 101, CONFIG, DEC, market, lambda: True)
    assert not market.calls
    assert scopes.health(OWNER)['error'] == 'ValueError'
    with store.reader() as db:
        assert archive.get_state(db, 'config-contract:'+CONFIG) == DEC
        assert archive.get_state(db, 'cursor:'+DEC) == archive.stamp(NOW)
        assert not db.execute("SELECT 1 FROM events WHERE kind='contract_roll'").fetchone()


def test_confirmation_disagreement_and_lost_lease_do_not_publish(store):
    market = Market()
    answers = iter([[active(MAR)], [active(DEC)]])
    market.search_contracts = lambda **kw: next(answers)
    with pytest.raises(ValueError, match='changed'):
        collector.collect(OWNER, 101, CONFIG, DEC, market, now=NOW)
    market = Market()
    assert collector.collect(OWNER, 101, CONFIG, DEC, market, now=NOW, allowed=lambda: market.searches < 2) == 0
    assert not market.calls
    assert scopes.delivery(scopes.configured_scopes()[0])[0] == ()
    with store.reader() as db:
        assert archive.get_state(db, 'config-contract:'+CONFIG) == DEC


def test_failed_lookup_keeps_committed_subscription_and_other_scopes_stay_pinned(store):
    market = Market()
    collector.collect(OWNER, 101, CONFIG, DEC, market, now=NOW)
    market.rows = []
    collector._collect_safe(OWNER, 101, CONFIG, DEC, market, lambda: True)
    scope, = scopes.configured_scopes()
    assert scopes.delivery(scope) == ((MAR,), 'ValueError')
    assert not scopes.health(OWNER)['running']
    assert scopes.delivery(dict(scope, account=202))[0] == ()
    assert scopes.delivery(dict(scope, id='fixed')) == ((DEC,), None)
    provider = Provider()  # No contract search
    collector.collect(OWNER, 101, 'scope:fixed', DEC, provider, now=NOW+timedelta(minutes=10))
    assert {row['contract_id'] for row in provider.calls} == {DEC}


def test_history_yields_writer_and_can_resume_without_duplicate_revisions(store, monkeypatch):
    from threading import Event
    stop = Event()
    start = archive.trading_day_bounds_utc(NOW.date())[0]
    with store.transaction() as db:
        archive.set_state(db, 'cursor:'+MAR, archive.stamp(start))
    market = Market()
    batches = []
    insert = collector.put_bars

    def track(db, rows, received):
        batches.append(len(rows))
        return insert(db, rows, received)

    def interrupt(seconds):
        # A separate zero-wait writer must be able to commit before the next batch.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as pool:
            event = dict(kind='connection', received_at=archive.stamp(NOW), contract=MAR, payload={})
            assert pool.submit(archive.Archive(OWNER, write_timeout=0).events, [event]).result() == 1
        stop.set()

    monkeypatch.setattr(collector, 'put_bars', track)
    monkeypatch.setattr(collector, 'sleep', interrupt)
    collector.collect(OWNER, 101, CONFIG, DEC, market, now=NOW, allowed=lambda: not stop.is_set())
    with store.reader() as db:
        assert archive.get_state(db, 'cursor:'+MAR) == archive.stamp(start)
        assert db.execute('SELECT count(*) FROM coverage WHERE stream=? AND day=?',
                          (archive.stream_key(MAR), NOW.date().isoformat())).fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM heads WHERE stream=? AND at<?',
                          (archive.stream_key(MAR), '2026-12-23T23:00')).fetchone()[0] == collector.HISTORY_BATCH
    monkeypatch.setattr(collector, 'sleep', lambda seconds: None)
    collector.collect(OWNER, 101, CONFIG, DEC, market, now=NOW)
    assert max(batches) == collector.HISTORY_BATCH
    with store.reader() as db:
        assert archive.get_state(db, 'cursor:'+MAR) == archive.stamp(start+timedelta(days=1))
        assert db.execute('SELECT count(*) FROM revisions WHERE stream=? AND at<?',
                          (archive.stream_key(MAR), '2026-12-23T23:00')).fetchone()[0] == 1380
        assert db.execute('SELECT count(*) FROM heads WHERE stream=?',
                          (archive.stream_key(MAR, 1440, 'derived_1m'),)).fetchone()[0] == 1
