"""Bounded catch-up for a cache too large to stage a snapshot and transport tar.

Run as a pair of protected helpers over pinned SSH. Only a frozen inventory
and one temporary online SQLite snapshot need space on the recording PC.
The receiver retains a complete backup and a separate full restore.
"""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_market_cache as cache
from backup_io import BackupIO
from check_market_archive_restore import restore_check
from run_market_archive_backup import atomic_json, publish, remote, ssh_options, utc

MIB = 1024**2
LIMIT = 250_000_000_000
FLOOR = 5_000_000_000
PLAN_RESERVE = 512 * MIB
DEPTH = 'depth-recordings-v1'


class RecordingGuard(BackupIO):
    def check(self, size=0):
        inspect = self.clock() >= self.next_check
        super().check(size)
        if inspect:
            storage = json.loads(self.status_path.read_bytes())['storage']
            if storage['scan_stalled'] or storage['blocked_reason'] or storage['scan_error']:
                raise RuntimeError('Backup deferred by recorder storage health')


def safe_member(root, name):
    if (not name or any(c in name for c in '\\:\x00<>|"*?') or
            any(not part or part in ('.', '..') or part.endswith((' ', '.'))
                or PureWindowsPath(part).is_reserved() for part in name.split('/'))):
        raise ValueError('Invalid backup member')
    path = root / name
    if not path.resolve().is_relative_to(root):
        raise ValueError('Backup member escaped root')
    return path


def walk(root, *, live=False):
    """Use directory-entry sizes. Fail on inaccessible trees and reparse points."""
    stack = [root]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                cache.io_checkpoint()
                info = entry.stat(follow_symlinks=False)
                if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or stat.S_ISLNK(info.st_mode)):
                    raise ValueError('Linked backup member')
                path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    if live and path.parent == root and entry.name in ('depth-heatmap-v1', 'depth-history-cache-v1'):
                        continue
                    stack.append(path)
                elif stat.S_ISREG(info.st_mode):
                    yield path, info.st_size
                else:
                    raise ValueError('Unsupported backup member')


def inventory(source, prior=None, pin=None):
    """Freeze sealed names first. Check both halves of each pair at transfer."""
    files = {}
    for path, size in walk(source, live=True):
        name = path.relative_to(source).as_posix()
        if name.startswith(DEPTH+'/'):
            if not name.endswith('.segment.json'):
                continue
            if not re.fullmatch(r'\d{8}\.segment\.json', path.name):
                raise ValueError('Invalid depth marker')
            member = name.removesuffix('.segment.json')+'.ndjson.gz'
            files[member] = [safe_member(source, member).stat().st_size, None, 'live']
        if name == 'trade-progress-v1/progress.lock':
            continue
        if (name.endswith(('-wal', '-shm', '-journal'))
                and Path(name.rsplit('-', 1)[0]).suffix in cache.SQLITE_SUFFIXES):
            if not path.with_name(path.name.rsplit('-', 1)[0]).is_file():
                raise ValueError('Orphaned SQLite sidecar')
            continue
        if name == 'backup-manifest.json':
            digest = cache.checksum(path)
            files['source-manifests/'+digest+'.json'] = [size, digest, 'manifest']
        else:
            files[name] = [size, None, 'live']
    # Only fill missing immutable historical inputs from an explicitly pinned
    # verified snapshot. They are never written back to the recording host.
    if prior:
        manifest = prior/'backup-manifest.json'
        raw = manifest.read_bytes()
        cache.io_checkpoint(len(raw))
        if hashlib.sha256(raw).hexdigest() != pin:
            raise ValueError('Historical manifest mismatch')
        for name, record in json.loads(raw)['files'].items():
            if name.startswith(('versions/', 'sources/')) or name == 'current.json':
                if name in files or not re.fullmatch('[0-9a-f]{64}', record['sha256']):
                    raise ValueError('Historical inputs conflict with live cache or lack a checksum')
                if safe_member(prior, name).stat().st_size != record['bytes'] or record['sqlite']:
                    raise ValueError('Invalid immutable input')
                files[name] = [record['bytes'], record['sha256'], 'history']

    def priority(pair):
        path = Path(pair[0])
        if path.name in {'critical-spool.sqlite3', 'optional-quotes.sqlite3'}:
            return 0, pair[0]
        if path.parts[0] == DEPTH:
            return 3, pair[0]
        if path.parts[0] == 'topbot-worker-evidence-v1' and path.suffix in cache.SQLITE_SUFFIXES:
            return 2, pair[0]
        return 1, pair[0]
    return sorted(files.items(), key=priority)


def depth_hash(path):
    marker = path.with_name(path.name.split('.')[0]+'.segment.json')
    raw = marker.read_bytes()
    cache.io_checkpoint(len(raw))
    receipt = json.loads(raw)
    if (receipt.get('schema') != 'mnq-depth-segment-v1'
            or receipt.get('file') != marker.name.removesuffix('.segment.json')+'.ndjson.gz'
            or not re.fullmatch(r'[a-f0-9]{64}', receipt['sha256'])
            or (path.parent/receipt['file']).stat().st_size != receipt['bytes']):
        raise ValueError('Invalid depth receipt')
    return receipt['sha256'] if marker != path else hashlib.sha256(raw).hexdigest()


@contextmanager
def snapshot(path, scratch):
    if path.suffix not in cache.SQLITE_SUFFIXES:
        yield path
        return
    with tempfile.TemporaryDirectory(dir=scratch, prefix='online-') as directory:
        copy = Path(directory)/'snapshot.sqlite3'
        with closing(sqlite3.connect(cache.readonly_sqlite_uri(path), uri=True)) as src:
            size = src.execute('PRAGMA page_size').fetchone()[0] * src.execute('PRAGMA page_count').fetchone()[0]
            if shutil.disk_usage(scratch).free < FLOOR + 2*size:
                raise OSError('SQLite scratch capacity')
            with closing(sqlite3.connect(copy)) as dest:
                cache.backup_sqlite(src, dest, timeout_seconds=cache.snapshot_deadline(size))
                if dest.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                    raise ValueError('Could not seal SQLite snapshot')
        yield copy


def line(stream, data):
    stream.write(json.dumps(data, separators=(',', ':')).encode() + b'\n')


def send(source, scratch, plan, start, out, prior=None):
    # A separate bounded SSH call continues at the next complete member.
    if not 0 <= start < len(plan):
        raise ValueError('Invalid snapshot offset')
    deadline = time.monotonic() + 1800
    for index in range(start, len(plan)):
        if index > start and time.monotonic() >= deadline:
            break
        name, (_, expected, origin) = plan[index]
        path = safe_member(prior if origin == 'history' else source,
                           'backup-manifest.json' if origin == 'manifest' else name)
        if name.startswith(DEPTH+'/'):
            expected = depth_hash(path)
        before = None if expected else cache.source_state(path)
        with snapshot(path, scratch) as item:
            size = item.stat().st_size
            line(out, [index, name, size])
            digest = hashlib.sha256()
            with item.open('rb') as stream:
                while block := stream.read(MIB):
                    cache.io_checkpoint(len(block))
                    digest.update(block)
                    out.write(block)
            actual = digest.hexdigest()
            if expected and actual != expected:
                raise ValueError('Sealed record changed')
            if item == path and not expected and (cache.source_state(path) != before or cache.checksum(path) != actual):
                raise ValueError('Source changed while copying')
            line(out, actual)
    line(out, None)


def receive(stream, root, files, plan, budget, ledger=None):
    used = sum(item['bytes'] for item in files.values())
    seen = {n.casefold() for n in files}
    initial = len(files)
    temporary = root.parent/(root.name+'.'+uuid4().hex+'.partial')
    while True:
        header = json.loads(stream.readline(16384))
        if header is None:
            if stream.read(1) or len(files) == initial:
                raise ValueError('Invalid or empty stream')
            return
        index, name, size = header
        if (type(index) is not int or index != len(files) or index >= len(plan)
                or name.casefold() in seen or name != plan[index][0] or type(size) is not int
                or not 0 <= size <= budget-used):
            raise ValueError('Invalid transfer sequence or capacity exceeded')
        if shutil.disk_usage(root).free < size+FLOOR:
            raise OSError('Off-device volume reserve')
        target = safe_member(root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        if target.exists():
            raise FileExistsError('Existing backup member')
        with temporary.open('xb') as output:
            remaining = size
            while remaining:
                block = stream.read(min(remaining, MIB))
                if not block:
                    raise EOFError('Incomplete transfer')
                output.write(block)
                digest.update(block)
                remaining -= len(block)
        if (json.loads(stream.readline(100)) != digest.hexdigest()
                or plan[index][1][1] and digest.hexdigest() != plan[index][1][1]):
            raise ValueError('Transport checksum mismatch')
        temporary.rename(target)
        files[name] = dict(bytes=size, sha256=digest.hexdigest(), sqlite=target.suffix in cache.SQLITE_SUFFIXES,
                           origin=plan[index][1][2])
        if ledger is not None:
            line(ledger, [name, files[name]])
            if len(files) % 1000 == 0 or size >= 16*MIB:
                ledger.flush()
        seen.add(name.casefold())
        used += size


def host(config, identity, offset):
    if not re.fullmatch('[0-9a-f]{32}', identity):
        raise ValueError('Invalid snapshot identity')
    source = cache.filesystem_path(config['remote_source'])
    stage = Path(config['remote_staging']).resolve(strict=True)
    scratch = Path(config['scratch']).resolve(strict=True)
    if not source.is_dir() or any(cache.filesystem_path(p).is_relative_to(source) or
                                  source.is_relative_to(cache.filesystem_path(p)) for p in (stage, scratch)):
        raise ValueError('Snapshot overlap')
    cache._set_windows_priority(0x4000)
    if not config.get('recorder_status'):
        raise ValueError('Recorder health guard required')
    cache._IO_GUARD = RecordingGuard(8, config['recorder_status'])
    cache.io_checkpoint()
    prior = cache.filesystem_path(config['prior']) if config.get('prior') else None
    if prior and prior.parent != cache.filesystem_path(stage):
        raise ValueError('Historical snapshot outside staging')
    path = stage/(identity + '.inventory.json')
    if offset is None:
        if (shutil.disk_usage(stage).free < FLOOR + PLAN_RESERVE
                or sum(size for _, size in walk(cache.filesystem_path(stage))) + PLAN_RESERVE > LIMIT):
            raise OSError('Staging capacity')
        plan = inventory(source, prior, config.get('prior_manifest_sha256'))
        data = json.dumps(plan).encode()
        if len(data) > PLAN_RESERVE:
            raise OSError('Inventory capacity')
        with path.open('xb') as stream:
            stream.write(data)
        cache.io_checkpoint(len(data))
        sys.stdout.buffer.write(data)
    else:
        data = path.read_bytes()
        cache.io_checkpoint(len(data))
        line(sys.stdout.buffer, hashlib.sha256(data).hexdigest())
        send(source, scratch, json.loads(data), offset, sys.stdout.buffer, prior)


def require_idle(config):
    running = remote(config, """@(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match 'backup_market_cache|stream_market_backup' }).Count""", timeout=120)
    if int(running.strip()):
        raise RuntimeError('Another snapshot is running')


def coverage(files):
    sealed = sum(name.startswith(DEPTH+'/') and name.endswith('.segment.json') for name in files)
    totals = sum(name.startswith(DEPTH+'/totals/') and name.endswith('.segment.json') for name in files)
    required = ('sources/', 'versions/', 'current.json', 'market-archive/v1/', 'topbot-worker-evidence-v1/',
                'trade-progress-v1/progress.sqlite3', 'retired-journal-v1/', 'execution-backups-v1/',
                'topbot-audit-backups-v1/', 'research-store-v1/', 'session-orderflow-v1/')
    if not 0 < totals < sealed or any(not any(name.startswith(prefix) for name in files) for prefix in required):
        raise ValueError('Missing required recovery data')
    if not any(name.startswith('sources/') and name.endswith('.zip') for name in files):
        raise ValueError('Missing original source archives')
    if not any(name.startswith('retired-journal-v1/') and name.endswith('/journal.fernet') for name in files):
        raise ValueError('Missing Journal recovery')
    if not any(name.startswith('topbot-worker-evidence-v1/') and name.endswith('.sqlite3') for name in files):
        raise ValueError('Missing worker evidence')
    return sealed


def finish(config, identity, files):
    root = Path(config['destination']).resolve(strict=True)
    dest = root/'backups'/identity
    sealed = coverage(files)
    if any(not entry['sqlite'] and name.endswith('.sqlite3') for name, entry in files.items()):
        raise ValueError('Missing database verification')
    for name, record in files.items():
        if name.startswith(DEPTH+'/') and name.endswith('.ndjson.gz'):
            if depth_hash(cache.filesystem_path(dest/name)) != record['sha256']:
                raise ValueError('Restored depth pair mismatch')
    manifest = dest/'backup-manifest.json'
    if manifest.exists():
        if json.loads(manifest.read_bytes())['files'] != files:
            raise ValueError('Conflicting backup manifest')
    else:
        atomic_json(manifest, dict(created_at=utc(), source=config['remote_source'], files=files,
                    prior_manifest_sha256=config.get('prior_manifest_sha256'),
                    depth_snapshot=dict(sealed_segments=sealed, active_partials_excluded=True)))
    print(utc(), 'Verifying and restoring', flush=True)
    restored = restore_check(dest, root/'restore-checks'/(identity+'-'+uuid4().hex[:8]))
    if not restored['verified']:
        raise ValueError('Restore failed')
    result = dict(schema=1, status='verified', destination=str(dest), last_verified_at=utc(),
                  last_restore_at=utc(), restore=restored, verified_files=len(files),
                  verified_bytes=sum(v['bytes'] for v in files.values()), schedule=config['schedule'])
    atomic_json(root/'backup-receipts'/(identity+'.json'), result)
    publish(config, result)
    return result


def completed(ledger, plan, dest):
    files = {}
    if ledger.exists():
        with ledger.open('rb') as stream:
            for entry in stream:
                name, record = json.loads(entry)
                if (name in files or name != plan[len(files)][0]
                        or safe_member(dest, name).stat().st_size != record['bytes']):
                    raise ValueError('Invalid resume record')
                files[name] = record
    # Hash and integrity checks are mandatory on the whole set before publication.
    return files


def pull(config, identity, resume=False):
    root = Path(config['destination']).resolve(strict=True)
    if not root.is_dir():
        raise OSError('Authorized backup destination unavailable')
    helper = config['stream_helper']
    if not re.fullmatch(r'C:/[a-zA-Z0-9_./-]+', helper) or not re.fullmatch('[0-9a-f]{32}', identity):
        raise ValueError('Invalid helper path or identity')
    require_idle(config)
    command = ['ssh', '-T', *ssh_options(config), '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes',
               config['ssh_host'], '"C:/Program Files/TopSignalPython312/python.exe" -I -B '+helper+' --send '+identity]
    def invoke(offset=None):
        args = command if offset is None else command[:-1]+[command[-1]+' --offset '+str(offset)]
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    used = sum(size for _, size in walk(cache.filesystem_path(root)))
    capacity = min(LIMIT-used, shutil.disk_usage(root).free-FLOOR)
    if capacity < 2*PLAN_RESERVE:
        raise OSError('Insufficient receiver capacity')
    print(utc(), 'Checking inventory', identity, flush=True)
    stage = root/'transfers'/identity
    dest = root/'backups'/identity
    frozen = stage/'inventory.json'
    ledger = stage/'completed.ndjson'
    if resume:
        raw = frozen.read_bytes()
    else:
        with invoke() as proc:
            try:
                raw, _ = proc.communicate(timeout=7200)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            if proc.returncode or not 0 < len(raw) <= PLAN_RESERVE:
                raise RuntimeError('Host inventory failed')
        stage.mkdir(parents=True, exist_ok=False)
        frozen.write_bytes(raw)
        dest.mkdir(parents=True, exist_ok=False)
    plan = json.loads(raw)
    if len(dict(plan)) != len(plan):
        raise ValueError('Duplicate inventory members')
    plan_hash = hashlib.sha256(raw).hexdigest()
    count = len(plan)
    coverage(dict(plan))
    target = cache.filesystem_path(dest)
    if not target.is_dir() or target.parent != cache.filesystem_path(root/'backups'):
        raise ValueError('Invalid destination')
    files = completed(ledger, plan, target)
    previous = sum(record['bytes'] for record in files.values())
    budget = (capacity+previous)//2 - 2*PLAN_RESERVE - count*4096
    if previous + sum(entry[1][0] for entry in plan[len(files):]) > budget:
        raise OSError('Backup and restore capacity insufficient')
    with ledger.open('ab') as progress:
        while len(files) < count:
            print(utc(), 'Receiving', len(files), 'of', count, flush=True)
            require_idle(config)
            with invoke(len(files)) as proc:
                timer = threading.Timer(7200, proc.kill)
                timer.start()
                try:
                    if json.loads(proc.stdout.readline(100)) != plan_hash:
                        raise ValueError('Inventory changed')
                    receive(proc.stdout, target, files, plan, budget, progress)
                    if proc.wait(timeout=15):
                        raise RuntimeError('Sender failed')
                    progress.flush()
                    os.fsync(progress.fileno())
                except BaseException:
                    proc.kill()
                    raise
                finally:
                    timer.cancel()
    return finish(config, identity, files)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--send')
    parser.add_argument('--offset', type=int)
    parser.add_argument('--resume')
    args = parser.parse_args()
    settings = json.loads(Path(__file__).with_name('stream-config.json').read_text(encoding='utf-8-sig'))
    if args.send:
        host(settings, args.send, args.offset)
    else:
        import msvcrt
        cache._set_windows_priority(0x4000)
        with Path(settings['lock_file']).open('a+b') as lock:
            lock.write(b'0')
            lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            attempt = args.resume or uuid4().hex
            try:
                receipt = pull(settings, attempt, bool(args.resume))
                print(utc(), 'Verified', receipt['verified_files'], receipt['verified_bytes'], flush=True)
            except Exception as exc:
                atomic_json(Path(settings['destination'])/'backup-receipts'/(uuid4().hex+'.failed.json'),
                            dict(snapshot=attempt, failed_at=utc(), error=type(exc).__name__))
                raise
