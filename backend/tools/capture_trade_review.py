"""Explicit, bounded evidence capture. No provider calls or application writes.

Run using the deployed environment. PostgreSQL uses a repeatable-read read-only
transaction; each optional SQLite file uses an independent online backup. This
is not a cross-database atomic snapshot. Credentials are never exported.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

TABLES = ('accounts', 'projectx_trade_events', 'projectx_trade_day_syncs',
          'bot_order_attempts', 'bot_runs', 'bot_configs', 'journal_entries',
          'expenses', 'payouts', 'position_lifecycles')


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def short_signals(root, owner, through):
    """Export compact, committed decision-time receipts. Each recording has its own snapshot."""
    from app.services.market_archive import location, unpack
    from app.services.topbot_replay_index import Capture
    from app.services.topbot_depth import utc
    rows = []
    archive = location(owner, root)
    if archive.is_file():
        with closing(sqlite3.connect(archive.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            for payload, in db.execute("""SELECT e.payload FROM events e JOIN decision_commits c
                    ON c.id=substr(e.id,14) WHERE e.kind='mnq_short_signal' AND e.at<=?
                    AND c.confirmed_at<=?""", (through, through)):
                rows.append(dict(unpack(payload), origin='worker_decision'))
    blocked = root/'blocked-trades-v1'/'sessions.sqlite3'
    if blocked.is_file():
        with closing(sqlite3.connect(blocked.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            for id_, account, config, payload in db.execute("""SELECT id,account,config,
                    json_extract(snapshot,'$.short_signal') FROM signals WHERE owner=? AND side='SELL'
                    AND at<=? AND json_type(snapshot,'$.short_signal')='object'""", (owner, through)):
                rows.append(dict(json.loads(payload), origin='blocked_recorder', blocked_id=id_,
                                 account=account, config=config))
    folder = root/'topbot-worker-evidence-v1'/hashlib.sha256(owner.encode()).hexdigest()
    end = utc(through)
    for sidecar in folder.glob('*.metadata.json'):
        meta = json.loads(sidecar.read_bytes())
        if meta.get('short_signal_index') != 1 or utc(meta['started_at']) > end:
            continue
        name = sidecar.name.removesuffix('.metadata.json')
        if name != meta['capture_id'] or meta['owner_hash'] != folder.name:
            raise ValueError('Short signal capture scope mismatch')
        with closing(Capture(sidecar.with_name(name+'.sqlite3'))) as cap:
            cap.check_scope(owner, meta['contract_id'])
            if cap.meta != meta:
                raise ValueError('Short signal capture metadata mismatch')
            for batch, in cap.db.execute('SELECT batch FROM short_signal_batches ORDER BY batch'):
                prior = cap.db.execute('SELECT id,hash,last_index FROM batches WHERE id=?', (batch-1,)).fetchone()
                _, _, events = next(cap.batches(*(prior or (0, cap.meta_hash, 0))))
                for event in events:
                    if utc(event['received_at']) <= end:
                        rows.extend(event.get('short_signals', ()))
    return rows


def capture(release, owner, output, *, max_sqlite_bytes=100_000_000, shorts_only=False):
    from dotenv import load_dotenv
    load_dotenv(release / 'backend' / '.env', override=True)
    sys.path.insert(0, str(release / 'backend'))
    from app.db import engine
    from app.services.probabilistic_shadow import cache_root
    from sqlalchemy import inspect, text
    from backup_market_cache import backup_sqlite
    root = cache_root().resolve()
    output = output.resolve()
    if not output.is_relative_to(root):
        raise ValueError('Evidence capture must be under TOPSIGNAL_DATABENTO_CACHE_DIR')
    if output.exists():
        raise FileExistsError('Use a unique evidence directory')
    owner_hash = hashlib.sha256(owner.encode()).hexdigest()
    sources = {
        'progress.sqlite3': root / 'trade-progress-v1/progress.sqlite3',
        'exit-results.sqlite3': root / 'topbot-exit-study-v1' / owner_hash / 'results.sqlite3',
        'exit-replay-jobs.sqlite3': root / 'topbot-exit-study-v1' / owner_hash / 'replay-jobs.sqlite3',
        'history-sync.sqlite3': root / 'trade-history-sync-v1/state.sqlite3',
    }
    tables_to_read = TABLES
    if shorts_only:
        sources = {'exit-results.sqlite3': sources['exit-results.sqlite3']}
        tables_to_read = ('accounts', 'projectx_trade_events', 'bot_order_attempts', 'bot_configs')
    planned = sum(p.stat().st_size + (Path(str(p)+'-wal').stat().st_size if Path(str(p)+'-wal').exists() else 0)
                  for p in sources.values() if p.exists())
    if planned > max_sqlite_bytes:
        raise ValueError('SQLite capture exceeds explicit size bound')
    if shutil.disk_usage(root).free < planned * 2 + 10_000_000_000:
        raise OSError('Capture free-space floor')
    output.mkdir(parents=True)
    started = datetime.now(timezone.utc).isoformat()
    manifest = dict(schema=1, owner=owner, capture_started_at=started, source_release=str(release),
                    consistency='execution transaction; independently timed SQLite online snapshots',
                    planned_sqlite_bytes=planned, scope='mnq_short_research' if shorts_only else 'full_trade_review',
                    files={}, sources={}, exclusions=[])
    manifest['source_code_sha256'] = {name:digest(release/name) for name in (
        'backend/app/services/projectx_trades.py','backend/app/services/trade_progress.py',
        'backend/app/services/projectx_hubs.py','backend/app/services/topbot_study_worker.py',
        'backend/app/services/topbot_study.py','backend/app/services/topbot_study_store.py',
        'backend/app/services/topbot_depth.py','backend/app/services/short_signal_research.py',
        'backend/app/services/short_exit_replay.py','backend/tools/weekly_shorts.py') if (release/name).exists()}
    release_manifest = release / 'release-manifest.json'
    if release_manifest.exists():
        manifest['release_manifest_sha256'] = digest(release_manifest)
        # Deployment metadata, not private environment.
        shutil.copyfile(release_manifest, output / 'release-manifest.json')
    data = {'_snapshot_at': started, '_owner': owner}
    with engine.connect() as connection:
        if engine.dialect.name == 'postgresql':
            connection = connection.execution_options(isolation_level='REPEATABLE READ')
            connection.execute(text('SET TRANSACTION READ ONLY'))
            connection.execute(text("SET LOCAL statement_timeout='20s'"))
            manifest['database_bytes'] = connection.execute(text('select pg_database_size(current_database())')).scalar()
        inspector = inspect(connection)
        tables = set(inspector.get_table_names())
        for table in tables_to_read:
            if table not in tables or 'user_id' not in {c['name'] for c in inspector.get_columns(table)}:
                data[table] = []
                manifest['exclusions'].append({'source': table, 'state': 'unavailable_schema'})
                continue
            # Identifiers are the hardcoded allowlist above. Never dump credentials.
            rows = connection.execute(text(f'SELECT * FROM {table} WHERE user_id=:owner'), {'owner': owner}).mappings()
            data[table] = [dict(row) for row in rows]
            manifest['sources'][table] = {'rows': len(data[table]), 'scope': owner}
        connection.rollback()
    with gzip.open(output / 'execution.json.gz', 'wt', encoding='utf-8') as f:
        data['mnq_short_signals'] = short_signals(root, owner, started)
        json.dump(data, f, default=str)
    for name, source in sources.items():
        before = datetime.now(timezone.utc).isoformat()
        if not source.exists():
            manifest['sources'][name] = {'state': 'no_store'}
            continue
        with closing(sqlite3.connect(source.as_uri()+'?mode=ro', uri=True)) as src:
            with closing(sqlite3.connect(output / name)) as dst:
                backup_sqlite(src, dst, timeout_seconds=90)
        manifest['sources'][name] = dict(state='captured', path=str(source), started_at=before,
                                         completed_at=datetime.now(timezone.utc).isoformat())
    for path in output.iterdir():
        if path.is_file():
            manifest['files'][path.name] = dict(bytes=path.stat().st_size, sha256=digest(path))
    manifest['capture_completed_at'] = datetime.now(timezone.utc).isoformat()
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2, default=str), encoding='utf-8')
    return manifest


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--release-root', type=Path, default=Path(__file__).resolve().parents[2])
    p.add_argument('--owner', required=True)
    p.add_argument('--output', required=True, type=Path)
    p.add_argument('--max-sqlite-bytes', type=int, default=100_000_000)
    p.add_argument('--shorts-only', action='store_true', help='Capture only the sources needed for the MNQ short recap')
    a = p.parse_args()
    result = capture(a.release_root.resolve(), a.owner, a.output, max_sqlite_bytes=a.max_sqlite_bytes, shorts_only=a.shorts_only)
    print(json.dumps({'output': str(a.output), 'files': result['files'], 'database_bytes': result.get('database_bytes')}))


if __name__ == '__main__':
    main()
