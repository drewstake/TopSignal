"""Read-only recording health, reported separately from trading health.

Nothing here gates an evaluation, an order or readiness. A worker that is
trading normally can have unhealthy recording, and this report says so.
Every figure is an observation of this process and the local files it names;
it does not certify that any recording is complete.
"""
from datetime import datetime, timezone
from functools import lru_cache
import json
import os
import re
import shutil
import zlib
from pathlib import Path
from threading import Lock

from .trading_day import futures_session_is_open

from .probabilistic_shadow import cache_root, scope_hash

GIB = 1024**3
RECORDER_STALE_SECONDS = 60
QUEUE_AGE_SECONDS = 5
DURABLE_AGE_SECONDS = 30
REVIEW_WARNING_SECONDS = 7 * 86400


def _age(value, now):
    try:
        return (now-datetime.fromisoformat(str(value).replace('Z', '+00:00'))).total_seconds()
    except (TypeError, ValueError):
        return None


def _worker_evidence(owner, now, problems):
    from .topbot_depth import feed
    rows = []
    with feed.lock:
        streams = [(key[1], stream['state'].capture) for key, stream in feed.streams.items() if key[0] == str(owner)]
    for contract, capture in streams:
        status = capture.status() if capture is not None else {'state': 'unavailable'}
        # Durable progress, not a connected socket: how long since a batch actually
        # committed, and how many produced events are not yet durable.
        committed_age = _age(status.get('last_commit_completed_at'), now)
        status['durable_age_seconds'] = round(committed_age, 3) if committed_age is not None else None
        if 'produced_index' in status:
            status['uncommitted_events'] = status['produced_index']-status.get('durable_index', 0)
        rows.append({'contract_id': contract, **status})
        state = status['state']
        if (state == 'recording' and status.get('uncommitted_events', 0) > 0
                and (committed_age is None or committed_age > DURABLE_AGE_SECONDS)):
            problems.append(dict(code='worker_evidence_not_durable', contract_id=contract,
                                 seconds=status['durable_age_seconds'], uncommitted=status['uncommitted_events'],
                                 action='Events are arriving but no batch has committed recently; check the data disk.'))
        if state not in {'recording', 'closed'}:
            problems.append(dict(code='worker_evidence_'+state, contract_id=contract,
                                 category=status.get('error_category'), reason=status.get('blocked_reason'),
                                 action={'storage_blocked': 'Check the reported reason, the worker evidence storage policy and free disk space.',
                                         'retrying': 'Local storage is contended or failing; the writer is retrying.',
                                         'stalled': 'The writer has made no progress for five seconds; check the data disk.',
                                         'starting': 'The capture has not committed its first batch yet.'}.get(
                                             state, 'Inspect the recorder error category in the diagnostics log.')))
        if status.get('dropped_events'):
            problems.append(dict(code='worker_evidence_events_dropped', contract_id=contract,
                                 count=status['dropped_events'], last=status.get('last_drop'),
                                 action='This capture has index holes; replay cannot certify state after the first hole.'))
        if (status.get('oldest_queued_seconds') or 0) > QUEUE_AGE_SECONDS:
            problems.append(dict(code='worker_evidence_backlog', contract_id=contract,
                                 seconds=status['oldest_queued_seconds'], queued=status.get('queued_events'),
                                 action='Events are waiting longer than five seconds for a durable write.'))
        due = _age(status.get('storage', {}).get('review_due_at'), now)
        if due is not None and due > -REVIEW_WARNING_SECONDS and state != 'storage_blocked':
            problems.append(dict(code='worker_evidence_review_boundary_near', contract_id=contract,
                                 due_at=status['storage']['review_due_at'],
                                 action='Review the worker evidence storage policy before the configured age limit stops recording.'))
    return rows


def _depth_recorder(owner, root, now, problems):
    path = root / 'depth-recordings-v1' / 'recording-health.json'
    value = _receipt(path)
    if value.pop('owner_hash', None) != scope_hash(str(owner)):
        problems.append(dict(code='depth_recorder_status_unavailable',
                             action='Check the independent recorder and its health report. Capture cannot be verified.'))
        return {'state': 'not_reported'}
    # A fresh heartbeat may have arrived during the other health checks.
    age = _age(value.get('at'), now or datetime.now(timezone.utc))
    value.update(age_seconds=age, stale=age is None or not 0 <= age <= RECORDER_STALE_SECONDS)
    if value['stale'] or value.get('state') != 'recording':
        problems.append(dict(code='depth_recorder_not_recording', state=value.get('state'), reason=value.get('reason'),
                             age_seconds=age, action='The independent recorder is stopped, reconnecting or not reporting; history and charts have a gap until it resumes.'))
    if value.get('capacity_scan_stalled') or value.get('capacity_scan_failures'):
        problems.append(dict(code='depth_recorder_capacity_scan_slow', failures=value.get('capacity_scan_failures'),
                             age_seconds=value.get('capacity_scan_age_seconds'),
                             action='The storage walk is slow or failing; capture continues on conservative accounting until the stale limit.'))
    checked = now or datetime.now(timezone.utc)
    expected = value.get('totals_requested') and futures_session_is_open(checked, symbol='MNQ')
    ages = [_age(value.get(field), checked) for field in ('last_totals_sample_at', 'last_totals_write_at')]
    fresh = all(seconds is not None and 0 <= seconds <= DURABLE_AGE_SECONDS for seconds in ages)
    if value.get('totals_error') or (expected and (value.get('totals_recovering') or not fresh)):
        problems.append(dict(code='depth_totals_unavailable',
                             action='Check the independent order-book totals queue and writes. MNQ pricing for options may be stale.'))
    return value


def _receipt(path):
    try:
        with path.open('rb') as stream:
            data = json.loads(stream.read(65537))
            return data if isinstance(data, dict) else {}
    except (ValueError, OSError, RecursionError):
        return {}


class StudyWatch:
    def __init__(self):
        self.lock = Lock()
        self.samples = {}
        self.raw_cursors = {}

    def check(self, key, contract, raw, processed, now):
        detail = raw.get('recording') if isinstance(raw.get('recording'), dict) else {}
        same = bool(contract) and raw.get('contract_id') == contract
        last_raw = detail.get('last_depth_at') if same else None
        through = processed.get('through') if processed.get('contract') == contract else None
        try:
            stamp = datetime.fromtimestamp(through, timezone.utc) if type(through) in (float, int) else None
            if stamp and stamp > now:
                stamp = None
        except (TypeError, ValueError, OverflowError, OSError):
            stamp = None
        receipt_age = _age(raw.get('at'), now)
        key = (*key, contract)
        with self.lock:
            # The recorder identifies depth receipts directly. Its general event clock also
            # identifies a market receipt when all intervening indices are depth/quote/trade.
            counts = detail.get('counts')
            total = detail.get('received_events')
            valid_counts = (isinstance(counts, dict) and type(total) is int and total >= 0
                            and all(type(counts.get(k, 0)) is int and counts.get(k, 0) >= 0
                                    for k in ('depth', 'trade', 'quote')))
            market_count = sum(counts.get(kind, 0) for kind in ('depth', 'trade', 'quote')) if valid_counts else 0
            run = detail.get('run_id') if valid_counts else None
            prior = self.raw_cursors.get(key)
            if not isinstance(last_raw, str):
                last_raw = None
            if same and run and prior and prior[0] == run:
                if total > prior[1] and total-prior[1] == market_count-prior[2]:
                    last_raw = detail.get('last_event_at') or last_raw
                elif total >= prior[1] and prior[3]:
                    last_raw = max(filter(None, (last_raw, prior[3])))
            age = _age(last_raw, now)
            if age is None or age < 0:
                last_raw = None
            self.raw_cursors[key] = (run, total, market_count, last_raw)
            if not contract:
                state = 'scope_unknown'
            elif not futures_session_is_open(now, symbol=contract):
                state = 'scheduled_closure'
            elif (not same or raw.get('state') != 'recording' or receipt_age is None
                  or not 0 <= receipt_age <= RECORDER_STALE_SECONDS or age is None
                  or not 0 <= age <= RECORDER_STALE_SECONDS):
                state = 'raw_feed_stale'
            else:
                tick = now.timestamp() - age
                previous = self.samples.get(key)
                previous_mark = previous[2] if previous else None
                mark = stamp.timestamp() if stamp else None
                restarted = previous is None or not 0 <= tick-previous[1] <= RECORDER_STALE_SECONDS
                advanced = mark is not None and previous_mark is not None and mark > previous_mark
                fresh = stamp is not None and (now - stamp).total_seconds() <= RECORDER_STALE_SECONDS
                since = tick if restarted else previous[0]
                if advanced or (previous_mark is None and fresh):
                    since = tick
                self.samples[key] = (since, tick, mark if mark is not None else previous_mark)
                state = ('study_stalled' if tick-since >= 300 else
                         'processing' if fresh else 'waiting_for_progress')
            if state in {'scope_unknown', 'scheduled_closure', 'raw_feed_stale'}:
                self.samples.pop(key, None)
        heartbeat_age = _age(processed.get('at'), now)
        return dict(contract_id=contract, state=state, last_raw_at=last_raw,
                    helper_fresh=(processed.get('contract') == contract and processed.get('state') == 'listening'
                                  and heartbeat_age is not None and 0 <= heartbeat_age <= 90),
                    last_processed_at=stamp.isoformat() if stamp else None)


_study_watch = StudyWatch()


@lru_cache(maxsize=96)
def _roll_segment(marker, root, manifest_items, file_identity, contract, current, rolled):
    """Cache only the compact result for an immutable segment and its verified file identity."""
    from tools.read_depth_history import verified_rows
    rows = verified_rows(marker, dict(manifest_items), root, raw_events=True)
    for row in reversed(rows):
        if row['kind'] == 'roll':
            if rolled or row['payload']['next_contract'] != current:
                raise ValueError('Unexpected contract roll')
            rolled = True
        if row['contract_id'] != (contract if rolled else current) or row['source'] != 'projectx':
            raise ValueError('Wrong market scope')
        if rolled and row['kind'] in ('depth', 'quote', 'trade'):
            return rolled, row['received_at']
    return rolled, None


def _sealed_before_roll(root, owner_hash, contract, raw, depth, now):
    """Find the last market receipt for the study in the current recorder's sealed tail."""
    from tools.read_depth_history import child_signature, read_manifest, session_bounds, timestamp
    try:
        detail = raw['recording']
        run = detail['run_id']
        count = detail['sealed_segments']
        started = timestamp(raw['started_at'])
        if (depth['stale'] or depth['state'] != 'recording' or raw['state'] != 'recording'
                or depth['pid'] != raw['pid'] or depth['started_at'] != raw['started_at']
                or raw['data_live'] is not False or detail['counts']['roll'] != 1
                or not 0 <= (now - timestamp(raw['at'])).total_seconds() <= RECORDER_STALE_SECONDS
                or not re.fullmatch('[0-9a-f]{32}', run) or not 0 < count <= 100_000_000):
            return None
        folder = root / started.date().isoformat() / run
        limit = 16 * 1024**2
        last_index = detail['durable_event_index']
        rolled = False
        for index in range(count-1, max(-1, count-65), -1):
            marker = folder / f'{index:08d}.segment.json'
            m = read_manifest(marker, root)
            limit -= m['uncompressed_bytes']
            if (limit < 0 or m['schema'] != 'mnq-depth-segment-v1' or m['file'] != f'{index:08d}.ndjson.gz'
                    or m['owner_hash'] != owner_hash or m['capture_id'] != run or m['source'] != 'projectx'
                    or m['data_live'] is not False or m['synthetic'] is not False
                    or m['last_index'] != last_index or m['events'] < 1):
                return None
            identity = tuple(child_signature(folder / m['file'], folder))
            rolled, value = _roll_segment(marker, root, tuple(m.items()), identity, contract, raw['contract_id'], rolled)
            if value:
                # Only the latest regular close qualifies. Never bridge a missed open session.
                received = timestamp(value)
                _, close = session_bounds(now)
                if (started <= received <= timestamp(raw['at'])
                        and abs((close - received).total_seconds()) <= RECORDER_STALE_SECONDS):
                    return value
                return None
            last_index = m['first_index'] - 1
    except (OSError, ValueError, TypeError, KeyError, OverflowError, EOFError, RecursionError, zlib.error):
        return None
    return None


def _study_status(owner, root, now, depth, problems):
    raw_path = os.getenv('TOPSIGNAL_DEPTH_RECORDER_STATUS')
    if not raw_path:
        return []
    # Only compare private receipts under this authenticated owner's registration.
    raw = _receipt(Path(raw_path)) if depth.get('state') != 'not_reported' else {}
    folder = root / 'imbalance-study-v1' / scope_hash(str(owner))
    result = []
    for path in folder.glob('*/scope.json'):
        scope = _receipt(path)
        if (str(scope.get('account')) != path.parent.name or not isinstance(scope.get('contract'), str)
                or not scope['contract']):
            problems.append(dict(code='independent_study_scope_unavailable',
                                 action='Check the account and contract registration for the independent study.'))
            continue
        sample = _study_watch.check((owner, scope['account']), scope.get('contract'), raw,
                                    _receipt(path.with_name('independent.json')), now)
        contract = sample['contract_id']
        current = raw.get('contract_id')
        if contract and current and contract != current:
            problems.append(dict(code='independent_study_contract_mismatch', contract_id=contract,
                                 action=f'The raw recorder is on {current}. Review the study and bot contract before the next session.'))
            if sample['state'] == 'scheduled_closure':
                last = _sealed_before_roll(root / 'depth-recordings-v1', folder.name, contract, raw, depth, now)
                if last:
                    sample.update(last_raw_at=last, last_raw_source='sealed_before_roll')
        elif sample['state'] == 'raw_feed_stale' or not current:
            problems.append(dict(code='independent_study_raw_unavailable', contract_id=contract,
                                 action='Check the raw market feed and recorder status for this study.'))
        if not sample['helper_fresh']:
            problems.append(dict(code='independent_study_status_unavailable', contract_id=contract,
                                 action='Check the study task. There is no recent listening heartbeat for this contract.'))
        result.append(dict(account=scope['account'], config=scope.get('config'), **sample))
        if sample['state'] == 'study_stalled':
            problems.append(dict(code='independent_study_stalled', contract_id=sample['contract_id'],
                                 action='Raw market data is advancing. Check the independent study task and its last processed market time.'))
    return result


def report(owner, *, now=None):
    as_of_override = now
    now = now or datetime.now(timezone.utc)
    root = cache_root()
    problems = []
    result = dict(as_of=now.isoformat(), scope='recording only; trading health is reported by readiness and worker status',
                  storage_root=str(root))
    try:
        result['worker_evidence'] = _worker_evidence(owner, now, problems)
    except Exception as exc:
        result['worker_evidence'] = {'status_error': type(exc).__name__}
        problems.append(dict(code='worker_evidence_status_unavailable', action='Inspect the backend log.'))
    try:
        from .market_archive_decisions import health as decision_health
        decisions = result['decision_archive'] = decision_health()
        lost = sum(decisions.get(k, 0) for k in ('failed', 'dropped_queue_full', 'dropped_shutdown', 'unwritten_at_shutdown'))
        if lost:
            problems.append(dict(code='decision_copies_not_archived', count=lost, last_error=decisions.get('last_error'),
                                 action='Those decisions exist in the execution database without a local archive copy.'))
        if (decisions.get('oldest_queued_seconds') or 0) > 60:
            problems.append(dict(code='decision_archive_backlog', seconds=decisions['oldest_queued_seconds'],
                                 queued=decisions['queued'], action='The archive disk is contended; copies are waiting.'))
    except Exception as exc:
        result['decision_archive'] = {'status_error': type(exc).__name__}
        problems.append(dict(code='decision_archive_status_unavailable', action='Check the decision archive writer.'))
    try:
        from .market_archive_events import health as event_health
        events = result['broker_events'] = event_health(owner)
        process = events.get('process', {})
        if process.get('critical_unrecoverable'):
            problems.append(dict(code='broker_events_lost', count=process['critical_unrecoverable'],
                                 action='Broker observations were lost before a durable local write.'))
        if events.get('backlog', 0) and events.get('retry_records', 0):
            problems.append(dict(code='broker_event_archive_backlog', backlog=events['backlog'],
                                 action='Durably spooled broker events are waiting for the archive writer.'))
        # The durable quote counters are cumulative for the life of the file; they
        # stay visible in this section. Only losses since this process started
        # are a current problem, so one past fault cannot mask today's health.
        if process.get('optional_quotes_dropped'):
            problems.append(dict(code='optional_quote_samples_dropped', count=process['optional_quotes_dropped'],
                                 action='Sampled quotes are optional evidence; losses are counted, not reconstructed.'))
    except Exception as exc:
        result['broker_events'] = {'status_error': type(exc).__name__}
        problems.append(dict(code='broker_event_status_unavailable', action='Check the broker event archive writer.'))
    from .short_signal_research import print_health
    result['short_signal_prints'] = print_health(owner, now)
    result['depth_recorder'] = _depth_recorder(owner, root, as_of_override, problems)
    result['independent_studies'] = _study_status(owner, root, as_of_override or datetime.now(timezone.utc),
                                                  result['depth_recorder'], problems)
    from .market_archive import backup_status
    backup = result['backup'] = backup_status()
    if backup.get('stale'):
        problems.append(dict(code='off_device_backup_stale', status=backup.get('status'),
                             last_verified_at=backup.get('last_verified_at'), last_failure=backup.get('last_failure'),
                             action='No verified off-device cache backup within 36 hours. Check the archive backup job.'))
    try:
        ancestor = root
        while not ancestor.exists():
            ancestor = ancestor.parent
        usage = shutil.disk_usage(ancestor)
        result['disk'] = dict(free_bytes=usage.free, total_bytes=usage.total)
        if usage.free < 10*GIB:
            problems.append(dict(code='recording_disk_low', free_bytes=usage.free,
                                 action='Below the 10 GiB floor recorders stop writing rather than delete data.'))
    except OSError as exc:
        result['disk'] = {'status_error': type(exc).__name__}
        problems.append(dict(code='recording_disk_unavailable', action='The recording volume cannot be read.'))
    result.update(recording_healthy=not problems, problems=problems,
                  limitations=['Counters reset when the backend restarts; durable files keep their own status.',
                               'Events never delivered by the provider or lost before receipt cannot be counted.',
                               'Healthy means no known fault now, not that any recording is complete.'])
    return result
