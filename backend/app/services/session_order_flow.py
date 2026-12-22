"""Read-only market context. No dependency on strategy, orders, or bot decisions."""
from collections import OrderedDict
from concurrent.futures import Future
from datetime import datetime, timezone
import json
import os
import re
import subprocess
from threading import BoundedSemaphore, Lock
from time import monotonic

from tools.read_session_flow import InventoryPaused, VERSION, flow_window, read_session_flow, session_bounds
from .depth_history import history_source_path
from .probabilistic_shadow import cache_root, scope_hash

_lock = Lock()
_cache = OrderedDict()
_active = {}
_followers = BoundedSemaphore(4)


def _preparing(query):
    # No complete inventory yet. Publish no price, direction or provisional totals.
    now = datetime.now(timezone.utc)
    start, _ = session_bounds(now)
    empty = flow_window({}, start, start)
    return dict(schema=VERSION, contract_id=query['contract_id'], data_live=query['data_live'],
                generated_at=now.isoformat(), session_start=start.isoformat(), through=start.isoformat(),
                session=empty, windows={str(n): empty for n in (5, 15, 60)},
                classification=dict(method='projectx_reported_type', mapping={'0': 'Buy', '1': 'Sell'},
                                    aggressor_verified=False,
                                    source='https://gateway.docs.projectx.com/docs/realtime/'),
                coverage=dict(status='building', stale=True, inventory_pending=True,
                              reasons={'history_building': 1}, processed_segments=0, pending_segments=0,
                              first_received_at=None, last_received_at=None,
                              exchange_completeness_verified=False, sealed_only=True),
                bias='unavailable', absorption='unavailable', notes=['Inventory incomplete'])


def account_session_flow(*, user_id, contract_id, data_live=False):
    config_path = history_source_path()
    revision = (config_path.stat().st_mtime_ns, config_path.stat().st_size) if config_path.exists() else None
    minute = datetime.now(timezone.utc).replace(second=0, microsecond=0).isoformat()
    root = cache_root()
    key = (scope_hash(str(user_id)), contract_id, data_live, minute, str(config_path), revision, str(root))
    # One reader for the process-wide inventory. Matching dashboard and
    # maintainer requests can share its result, never a different scope's.
    with _lock:
        cached = _cache.get(key)
        if cached and monotonic()-cached[0] < cached[2]:
            return json.loads(cached[1])
        pending = _active.get(key)
        if pending is None:
            if _active:
                raise RuntimeError('Session order flow is being updated. Try again shortly.')
            _active[key] = future = Future()
    if pending is not None:
        if not _followers.acquire(blocking=False):
            raise RuntimeError('Session order flow is being updated. Try again shortly.')
        try:
            return json.loads(pending.result(timeout=41 if revision else 13))
        except TimeoutError as exc:
            raise RuntimeError('Session order flow is still being updated.') from exc
        finally:
            _followers.release()
    try:
        query = dict(owner_hash=key[0], contract_id=contract_id, data_live=data_live)
        if revision is None:
            try:
                result = read_session_flow(root/'depth-recordings-v1', query)
            except RuntimeError as exc:
                if not isinstance(exc.__cause__, InventoryPaused):
                    raise
                result = _preparing(query)
            result['source'] = 'This backend'
        else:
            config = json.loads(config_path.read_text(encoding='utf-8-sig'))
            if not config.get('session_flow_reader_path'):
                raise RuntimeError('Session order-flow reader is not installed on the recording host yet.')
            for field in ('python_path', 'session_flow_reader_path', 'research_recording_root'):
                if not re.fullmatch(r'[A-Za-z]:/[A-Za-z0-9_./-]+', config.get(field, '')) or '..' in config[field]:
                    raise RuntimeError('Session order-flow source configuration is invalid.')
            if not re.fullmatch(r'[A-Za-z0-9_.-]+@[A-Za-z0-9.-]+', config['ssh_target']):
                raise RuntimeError('Session order-flow source configuration is invalid.')
            completed = subprocess.run(['ssh', '-T', '-i', config['identity_file'], '-o', 'BatchMode=yes',
                '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=5', '-o', 'ForwardAgent=no',
                '-o', 'ClearAllForwardings=yes', config['ssh_target'], config['python_path'], '-B',
                config['session_flow_reader_path'], '--root', config['research_recording_root']],
                input=json.dumps(query), text=True, encoding='utf-8', capture_output=True, timeout=40,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            if completed.returncode or len(completed.stdout) > 65536:
                raise RuntimeError('Session order-flow recordings are unavailable.')
            result = json.loads(completed.stdout)
            if (result.get('schema') != 'session-provider-flow-v1' or result.get('contract_id') != contract_id
                    or result.get('data_live') is not data_live):
                raise RuntimeError('Session order-flow source returned a different market scope.')
            result['source'] = str(config.get('label', 'Recording host'))[:80]
        encoded = json.dumps(result, allow_nan=False)
        with _lock:
            _cache[key] = (monotonic(), encoded, 1 if result['coverage']['status'] == 'building' else 20)
            _cache.move_to_end(key)
            while len(_cache) > 16:
                _cache.popitem(last=False)
        future.set_result(encoded)
        return result
    except Exception as exc:
        error = exc if isinstance(exc, RuntimeError) else RuntimeError('Session order-flow recordings are unavailable.')
        future.set_exception(error)
        if error is exc:
            raise
        raise error from exc
    finally:
        with _lock:
            del _active[key]
