"""Bounded catch-up for a cache too large to stage a snapshot and transport tar.

Run as a pair of protected helpers over pinned SSH. Only a frozen inventory
and one temporary online SQLite snapshot need space on the recording PC.
The receiver retains a complete backup and a separate full restore.
"""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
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
from check_market_archive_restore import verify_restored_content, verify_streamed_tree
from run_market_archive_backup import SSHDisconnected, atomic_json, publish, remote, ssh_options, transient_ssh, utc

MIB = 1024**2
LIMIT = 250_000_000_000
FLOOR = 5_000_000_000
PLAN_RESERVE = 512 * MIB
DEPTH = 'depth-recordings-v1'
DEFERRED = 75  # Dedicated sender exit status. SSH transport failures use 255.
MAX_RECOVERIES = 8
WAIT_BUDGET = 4*3600


class RecorderDeferred(RuntimeError):
    """Local recorder admission failed on the recording PC."""


class StreamEnded(EOFError):
    """Sender closed stdout while the receiver was waiting for data."""


class CutFrame(ValueError):
    """A bounded frame ended before its newline. Require network evidence to retry."""


class NetworkDeferred(RuntimeError):
    def __init__(self, key):
        super().__init__('SSH transfer interrupted')
        self.key = key


class SenderDeferred(RuntimeError):
    """Explicit remote deferral, before or after freezing the inventory."""

    def __init__(self, *, frozen):
        super().__init__('Sender deferred by recorder health')
        self.frozen = frozen


class RecordingGuard(BackupIO):
    # Reserve at most one MiB in advance. A 1 KiB marker used to incur a
    # full 15.6 ms Windows timer tick on each read. Never bank idle time.
    remaining = 0
    read_started = None
    read_seconds = 0
    last_read = None

    @contextmanager
    def measuring_reads(self):
        # Only time synchronous reads or SQLite backup steps. Never count
        # SSH backpressure, idle time, or our own pacing sleeps as disk work.
        if self.read_started is not None:
            raise RuntimeError('Nested backup read')
        self.read_started = self.clock()
        if self.last_read is not None and self.rate and self.read_started-self.last_read >= MIB/self.rate:
            self.read_seconds = 0
        try:
            yield
        finally:
            self.last_read = self.clock()
            self.read_started = None

    def check(self, size=0):
        now = self.clock()
        previous_check = self.next_check
        if size and self.read_started is not None:
            self.read_seconds += max(0, now-self.read_started)
        charge = max(0, size-self.remaining)
        if 0 < charge < MIB:
            charge = MIB
        self.remaining += charge-size
        if charge:
            # A slow disk can satisfy at most the current reservation. No
            # elapsed time carries into a second block or the next transfer.
            if self.read_started is not None:
                charge -= min(charge, MIB, int(self.read_seconds*self.rate))
            self.read_seconds = 0
        try:
            super().check(charge)  # Check health even when using a prepaid block.
        except RuntimeError as exc:
            # The shared BackupIO helper predates typed deferrals. Fail closed
            # on any other exception, including future changes to its contract.
            if str(exc) != 'Backup deferred: recorder health is unavailable, stale or under pressure':
                raise
            raise RecorderDeferred(str(exc)) from exc
        inspected = self.next_check != previous_check
        if inspected:
            health = json.loads(self.status_path.read_bytes())
            storage = health['storage']
            if storage['scan_stalled'] or storage['blocked_reason'] or storage['scan_error']:
                raise RecorderDeferred('Backup deferred by recorder storage health')
        if self.read_started is not None:
            self.read_started = self.clock()
        if inspected:
            return health


@contextmanager
def measured_reads():
    guard = cache._IO_GUARD
    if isinstance(guard, RecordingGuard):
        with guard.measuring_reads():
            yield
    else:
        yield


def read_block(stream, length):
    with measured_reads():
        block = stream.read(length)
        cache.io_checkpoint(len(block))
    return block


def recorder_epoch(config):
    """Read only small live diagnostics. Never expose scope identifiers over SSH."""
    health = RecordingGuard(8, config['recorder_status']).check()
    now = datetime.now(timezone.utc)
    if (health['state'] != 'recording' or health['reason'] or health['storage']['scan_stalled'] is not False
            or any(not 0 <= (now-datetime.fromisoformat(health[key])).total_seconds() <= 30
                   for key in ('at', 'last_frame_at'))):
        raise RecorderDeferred('Depth recorder not ready')
    epoch = [health['started_at'], health['connection_started_at'], health['errors'], health['reconnects']]
    path = Path(config['remote_source'])/'trade-progress-v1/progress.sqlite3'
    with closing(sqlite3.connect(cache.readonly_sqlite_uri(path), uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        rows = db.execute("""SELECT owner,account,heartbeat,error,value FROM trade_progress_scopes
            LEFT JOIN trade_progress_meta ON key='diagnostics:'||json_array(owner,account)
            WHERE enabled=1 ORDER BY owner,account""").fetchall()
    scopes = hashlib.sha256(json.dumps([row[:2] for row in rows]).encode()).hexdigest()
    if not rows or scopes != config['progress_scopes_sha256']:
        raise RecorderDeferred('Trade recorder enrollment changed')
    at = time.time()
    for _, _, heartbeat, error, raw in rows:
        data = json.loads(raw) if raw else {}
        if (error or data.get('coverage_ready') is not True or data.get('active_positions') != 0
                or data.get('positions_without_fresh_mark') != 0 or data.get('oldest_queued_seconds') != 0
                or not 0 <= at-(heartbeat or 0) < 10
                or any(not 0 <= at-(data.get(key) or 0) < age for key, age in
                       [('observed_at', 10), ('last_successful_write', 10), ('last_snapshot_success', 45)])):
            raise RecorderDeferred('Trade recorder not ready')
        epoch.append([data[k] for k in ('process_started_at', 'reconnects', 'snapshot_failures',
                                        'queue_overflow_events', 'commit_failures', 'discarded_after_write_failure')])
    return hashlib.sha256(json.dumps(epoch).encode()).hexdigest()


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


def inventory(source, prior=None, pin=None, *, compare=False):
    """Freeze sealed names first. Check both halves of each pair at transfer."""
    files = {}
    latest = {}
    for path, size in walk(source, live=True):
        name = path.relative_to(source).as_posix()
        if name.startswith(DEPTH+'/'):
            if not name.endswith('.segment.json'):
                continue
            if not re.fullmatch(r'\d{8}\.segment\.json', path.name):
                raise ValueError('Invalid depth marker')
            member = name.removesuffix('.segment.json')+'.ndjson.gz'
            member_size = safe_member(source, member).stat().st_size
            # The first transfer validates pairs as it sends them. Subsequent
            # inventories need their identities before selecting the delta.
            if compare:
                raw, digest = depth_receipt(path)
                files[member] = [member_size, digest, 'live']
                files[name] = [len(raw), hashlib.sha256(raw).hexdigest(), 'live']
            else:
                files[member] = [member_size, None, 'live']
                files[name] = [size, None, 'live']
            continue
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
            state = cache.source_state(path) if reusable_source(name) else None
            files[name] = [size, None, 'live', state]
            if compare and state and path.suffix in cache.SQLITE_SUFFIXES:
                latest[path.parent] = max(latest.get(path.parent, (0, '')), (path.stat().st_ctime_ns, name))
    for _, active in latest.values():
        files[active][3] = None  # Always snapshot the newest worker in each scope.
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


def reusable_source(name):
    # Only closed worker captures qualify for database reuse. Exclude
    # every other live database, including spools and progress.
    return (Path(name).suffix not in cache.SQLITE_SUFFIXES
            or name.startswith('topbot-worker-evidence-v1/'))


def depth_receipt(path):
    marker = path.with_name(path.name.split('.')[0]+'.segment.json')
    if marker.stat().st_size > MIB:
        raise ValueError('Oversized depth receipt')
    with measured_reads():
        raw = marker.read_bytes()
        cache.io_checkpoint(len(raw))
    receipt = json.loads(raw)
    if (receipt.get('schema') != 'mnq-depth-segment-v1'
            or receipt.get('file') != marker.name.removesuffix('.segment.json')+'.ndjson.gz'
            or not re.fullmatch(r'[a-f0-9]{64}', receipt['sha256'])
            or (path.parent/receipt['file']).stat().st_size != receipt['bytes']):
        raise ValueError('Invalid depth receipt')
    return raw, receipt['sha256']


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
                cache.io_checkpoint()  # Opening a live database can require a lengthy WAL read.
                with measured_reads():
                    cache.backup_sqlite(src, dest, timeout_seconds=cache.snapshot_deadline(size))
                if dest.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                    raise ValueError('Could not seal SQLite snapshot')
        yield copy


def line(stream, data):
    stream.write(json.dumps(data, separators=(',', ':')).encode() + b'\n')


def read_frame(stream, limit):
    raw = stream.readline(limit)
    if not raw:
        raise StreamEnded('Missing sender frame')
    if not raw.endswith(b'\n'):
        if len(raw) < limit:
            raise CutFrame('Interrupted sender frame')
        raise ValueError('Invalid sender frame')
    return json.loads(raw)


def send_control(stream, message, selection=None):
    try:
        stream.write(message)
        if selection:
            stream.write(selection)
        stream.flush()
    except BrokenPipeError as exc:
        # Closing buffered stdin in Popen.__exit__ would otherwise try to
        # flush the same failed write again and mask the SSH exit status.
        try:
            stream.close()
        except BrokenPipeError:
            pass
        raise StreamEnded('Sender closed the control pipe') from exc


def transfer_key(identity, plan_hash, index, name):
    raw = json.dumps([identity, plan_hash, index, name], separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


def regular(path, *, exclusive=False):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or (exclusive and info.st_nlink != 1)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError('Unsafe partial or snapshot')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def partial_path(root, key, seed):
    if seed and seed['key'] == key:
        name = seed['partial']
        if not re.fullmatch(re.escape(root.name)+r'\.[a-f0-9]{32}\.partial', name):
            raise ValueError('Invalid legacy partial')
        return safe_member(root.parent, name)
    return root.parent/(root.name+'.'+key+'.partial')


def prefix_hash(stream, length):
    digest = hashlib.sha256()
    while length:
        block = read_block(stream, min(length, MIB))
        if not block:
            raise EOFError('Short checkpoint prefix')
        digest.update(block)
        length -= len(block)
    return digest


def checkpoint(root, key, seed=None):
    path = partial_path(root, key, seed)
    pinned = seed if seed and seed['key'] == key else None
    if not path.exists() and not pinned:
        return None
    state = regular(path, exclusive=True)
    size = state[2]
    with path.open('rb') as stream:
        if pinned:
            if not pinned['offset'] <= size <= pinned['size']:
                raise ValueError('Legacy partial size mismatch')
            digest = prefix_hash(stream, pinned['offset'])
            if digest.hexdigest() != pinned['prefix']:
                raise ValueError('Legacy partial checksum mismatch')
            while block := stream.read(MIB):
                digest.update(block)
        else:
            digest = prefix_hash(stream, size)
    if state != regular(path, exclusive=True):
        raise ValueError('Partial changed during validation')
    return dict(key=key, offset=size, prefix=digest.hexdigest())


@contextmanager
def transfer_source(path, scratch, key, resume, seed):
    """Retain only sealed online snapshots until durable receiver acknowledgement."""
    if not key or path.suffix not in cache.SQLITE_SUFFIXES:
        with snapshot(path, scratch) as item:
            yield item, False
        return
    if seed and seed['key'] == key:
        # Pre-upgrade snapshot and prefix were independently identified and
        # hashed on the two PCs. Never delete or replace the original files.
        item = Path(seed['snapshot'])
        if (not resume or item.resolve(strict=True) != item or regular(item) != seed['state']
                or item.stat().st_size != seed['size'] or list(item.parent.glob(item.name+'-*'))):
            raise ValueError('Legacy snapshot changed')
        yield item, True
        return
    copy = scratch/(key+'.sqlite3')
    receipt = scratch/(key+'.sealed.json')
    if receipt.exists():
        info = json.loads(receipt.read_bytes())
        if (info['key'] != key or info['state'] != regular(copy)
                or list(scratch.glob(copy.name+'-*'))):
            raise ValueError('Sealed snapshot changed')
        yield copy, True
    else:
        if resume or copy.exists():
            raise ValueError('No matching sealed snapshot for partial database')
        with snapshot(path, scratch) as item:
            os.link(item, copy)
            atomic_json(receipt, dict(key=key, state=regular(copy)))
            yield copy, False
    # Reached only after the receiver durably committed this exact member.
    # On disconnect both disposable scratch files stay available for resume.
    copy.unlink()
    receipt.unlink()


class DepthBatch:
    """Coalesce stream-v2 writes without combining file identities or hashes."""

    def __init__(self, output):
        self.output = output
        self.pending = bytearray()
        self.members = 0

    def begin(self, name):
        depth = name.startswith(DEPTH+'/')
        if not depth or self.members >= 16:
            self.flush()
        if not depth:
            return self.output
        self.members += 1
        return self

    def write(self, data):
        if len(self.pending)+len(data) > MIB:
            self.flush()
            self.members = 1
        if len(data) > MIB:
            raise ValueError('Oversized depth write')
        self.pending.extend(data)

    def flush(self):
        if self.pending:
            cache.io_checkpoint()
            if self.output.write(self.pending) != len(self.pending):
                raise OSError('Incomplete depth batch write')
            self.pending.clear()
        self.members = 0


def send(source, scratch, plan, start, out, prior=None, *, identity=None, plan_hash=None,
         resume=None, seed=None, acknowledgements=None):
    # A separate bounded SSH call continues at the next complete member.
    if not 0 <= start < len(plan):
        raise ValueError('Invalid snapshot offset')
    deadline = time.monotonic() + 1800
    buffered_marker = None
    batch = DepthBatch(out)
    for index in range(start, len(plan)):
        if index > start and time.monotonic() >= deadline:
            break
        name, (_, expected, origin, *_) = plan[index]
        out = batch.begin(name)
        key = transfer_key(identity, plan_hash, index, name)
        partial = resume if index == start else None
        offset = partial['offset'] if partial else 0
        if partial and (partial['key'] != key or type(offset) is not int or offset < 0):
            raise ValueError('Wrong checkpoint scope or offset')
        pinned = seed if seed and seed['key'] == key else None
        path = safe_member(prior if origin == 'history' else source,
                           'backup-manifest.json' if origin == 'manifest' else name)
        if name.startswith(DEPTH+'/'):
            if name.endswith('.segment.json'):
                if buffered_marker and buffered_marker[0] == name:
                    raw = buffered_marker[1]
                else:
                    raw, _ = depth_receipt(path)
                actual = hashlib.sha256(raw).hexdigest()
                if expected and expected != actual:
                    raise ValueError('Depth marker changed')
                if partial and (offset > len(raw) or hashlib.sha256(raw[:offset]).hexdigest() != partial['prefix']):
                    raise ValueError('Depth prefix mismatch')
                line(out, [index, name, len(raw), offset])
                out.write(raw[offset:])
                line(out, [actual, None])
                buffered_marker = None
                continue
            raw, digest = depth_receipt(path)
            if expected and digest != expected:
                raise ValueError('Depth marker changed')
            expected = digest
            buffered_marker = (name.removesuffix('.ndjson.gz')+'.segment.json', raw)
        before = None if expected else cache.source_state(path)
        durable = acknowledgements is not None and path.suffix in cache.SQLITE_SUFFIXES
        with transfer_source(path, scratch, key if durable else None, partial, pinned) as (item, retained):
            size = item.stat().st_size
            if offset > size:
                raise ValueError('Offset exceeds source')
            with item.open('rb') as stream:
                # A pinned, pre-hashed legacy snapshot can seek directly. All
                # other resumes re-read the prefix locally under the I/O guard.
                fast = pinned and retained and partial and offset == pinned['offset']
                if fast:
                    if partial['prefix'] != pinned['prefix']:
                        raise ValueError('Legacy checkpoint mismatch')
                    stream.seek(offset)
                else:
                    digest = prefix_hash(stream, offset)
                    if partial and digest.hexdigest() != partial['prefix']:
                        raise ValueError('Partial prefix mismatch')
                line(out, [index, name, size, offset])
                remaining = size-offset
                while remaining:
                    block = read_block(stream, min(remaining, MIB))
                    if not block:
                        raise EOFError('Source truncated')
                    if not fast:
                        digest.update(block)
                    out.write(block)
                    remaining -= len(block)
            actual = pinned['sha256'] if fast else digest.hexdigest()
            if (expected and actual != expected) or (pinned and actual != pinned['sha256']):
                raise ValueError('Sealed record changed')
            stable = before if not retained and before and cache.source_state(path) == before else None
            if item == path and not expected and (not stable or cache.checksum(path) != actual):
                raise ValueError('Source changed while copying')
            line(out, [actual, stable if reusable_source(name) else None])
            if durable:
                out.flush()
                if acknowledgements.readline(256) != (key+' '+actual+'\n').encode():
                    raise EOFError('Database acknowledgement missing')
    batch.flush()
    line(batch.output, None)


def receive(stream, root, files, plan, budget, ledger=None, *, identity=None, plan_hash=None,
            resume=None, seed=None, acknowledgements=None):
    used = sum(item['bytes'] for item in files.values())
    seen = {n.casefold() for n in files}
    initial = len(files)
    report = time.monotonic()+60
    while True:
        header = read_frame(stream, 16384)
        if header is None:
            if stream.read(1) or len(files) == initial:
                raise ValueError('Invalid or empty stream')
            return
        index, name, size, offset = header
        if (type(index) is not int or index != len(files) or index >= len(plan)
                or name.casefold() in seen or name != plan[index][0] or type(size) is not int
                or not 0 <= size <= budget-used):
            raise ValueError('Invalid transfer sequence or capacity exceeded')
        key = transfer_key(identity, plan_hash, index, name)
        partial = resume if index == initial else None
        if (type(offset) is not int or not 0 <= offset <= size
                or offset != (partial['offset'] if partial else 0) or (partial and partial['key'] != key)):
            raise ValueError('Unexpected byte offset or identity')
        temporary = partial_path(root, key, seed)
        if shutil.disk_usage(root).free < size-offset+FLOOR:
            raise OSError('Off-device volume reserve')
        target = safe_member(root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        if target.exists():
            raise FileExistsError('Existing backup member')
        if partial and regular(temporary, exclusive=True)[2] != offset:
            raise ValueError('Partial size changed')
        with temporary.open('r+b' if partial else 'xb') as output:
            if partial:
                digest = prefix_hash(output, offset)
                if digest.hexdigest() != partial['prefix']:
                    raise ValueError('Receiver prefix changed')
                output.seek(offset)
                print(utc(), 'Continuing at byte', offset, 'of', size, flush=True)
            remaining = size-offset
            while remaining:
                block = stream.read(min(remaining, MIB))
                if not block:
                    output.flush()
                    os.fsync(output.fileno())
                    raise StreamEnded('Incomplete transfer')
                output.write(block)
                digest.update(block)
                remaining -= len(block)
            if target.suffix in cache.SQLITE_SUFFIXES or size >= 16*MIB:
                output.flush()
                os.fsync(output.fileno())
        actual, stable = read_frame(stream, 512)
        if (actual != digest.hexdigest() or regular(temporary, exclusive=True)[2] != size
                or (seed and seed['key'] == key and (actual != seed['sha256'] or size != seed['size']))
                or plan[index][1][1] and digest.hexdigest() != plan[index][1][1]):
            raise ValueError('Transport checksum mismatch')
        temporary.rename(target)
        files[name] = dict(bytes=size, sha256=digest.hexdigest(), sqlite=target.suffix in cache.SQLITE_SUFFIXES,
                           origin=plan[index][1][2], source_state=stable)
        if ledger is not None:
            line(ledger, [name, files[name]])
            ledger.flush()
            if acknowledgements is not None and files[name]['sqlite']:
                os.fsync(ledger.fileno())
                send_control(acknowledgements, (key+' '+actual+'\n').encode())
        seen.add(name.casefold())
        used += size
        if ledger is not None and time.monotonic() >= report:
            ledger.flush()
            print(utc(), 'Received', len(files), 'files and', used, 'bytes', flush=True)
            report = time.monotonic()+60


def host(config, identity, offset, *, compare=False, select=False, recovered=None):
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
    if recovered is not None and recorder_epoch(config) != recovered:
        raise RecorderDeferred('Recorder changed since last healthy probe')
    prior = cache.filesystem_path(config['prior']) if config.get('prior') else None
    if prior and prior.parent != cache.filesystem_path(stage):
        raise ValueError('Historical snapshot outside staging')
    path = stage/(identity + '.inventory.json')
    if offset is None:
        if (shutil.disk_usage(stage).free < FLOOR + PLAN_RESERVE
                or sum(size for _, size in walk(cache.filesystem_path(stage))) + PLAN_RESERVE > LIMIT):
            raise OSError('Staging capacity')
        plan = inventory(source, prior, config.get('prior_manifest_sha256'), compare=compare)
        data = json.dumps(plan).encode()
        if len(data) > PLAN_RESERVE:
            raise OSError('Inventory capacity')
        cache.io_checkpoint(len(data))
        with path.open('xb') as stream:
            stream.write(data)
        sys.stdout.buffer.write(data)
    else:
        data = path.read_bytes()
        cache.io_checkpoint(len(data))
        plan_hash = hashlib.sha256(data).hexdigest()
        line(sys.stdout.buffer, ['stream-v2', plan_hash])
        sys.stdout.buffer.flush()
        plan = json.loads(data)
        resume = json.loads(sys.stdin.buffer.readline(512))
        if select:
            selection = sys.stdin.buffer.read(len(plan))
            if len(selection) != len(plan) or not set(selection) <= {0, 1}:
                raise ValueError('Invalid selection')
            plan = [entry for entry, take in zip(plan, selection) if take]
        send(source, scratch, plan, offset, sys.stdout.buffer, prior, identity=identity,
             plan_hash=plan_hash, resume=resume, seed=config.get('resume_seed'), acknowledgements=sys.stdin.buffer)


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


def prior_snapshot(root, pointer, config):
    """Only a published, verified local pair with the pinned manifest qualifies."""
    if not pointer:
        return None
    key = pointer['identity']
    if not re.fullmatch('[0-9a-f]{32}', key):
        raise ValueError('Invalid previous identity')
    receipt = json.loads((root/'backup-receipts'/(key+'.json')).read_bytes())
    backup = root/'backups'/key
    restored = Path(receipt['restore']['restored_to']).resolve(strict=True)
    manifest = backup/'backup-manifest.json'
    if (receipt['status'] != 'verified' or not receipt['restore']['verified']
            or Path(receipt['destination']) != backup or backup.resolve() != backup
            or restored.parent != root/'restore-checks' or not restored.name.startswith(key+'-')
            or cache.checksum(manifest) != pointer['sha256'] or pointer['sha256'] != receipt['manifest_sha256']
            or cache.checksum(restored/'backup-manifest.json') != pointer['sha256']):
        raise ValueError('Previous backup or isolated restore is not verified')
    previous = json.loads(manifest.read_bytes())
    if (previous['source'] != config['remote_source']
            or previous.get('prior_manifest_sha256') != config.get('prior_manifest_sha256')):
        raise ValueError('Different recovery source')
    return dict(backup=cache.filesystem_path(backup), restore=cache.filesystem_path(restored),
                files=previous['files'], identity=key)


def unchanged(plan, previous):
    if not previous:
        return {}
    matches = {}
    for name, (size, expected, origin, *extra) in plan:
        old = previous['files'].get(name)
        if not old or old['origin'] != origin:
            continue
        if expected:
            # Sealed data, its marker, or explicitly pinned history.
            same = old['sha256'] == expected and old['bytes'] == size
        else:
            state = extra[0] if extra else None
            same = state and reusable_source(name) and old.get('source_state') == state
        if same:
            matches[name] = dict(old, reused=True)
    # Both halves must match. A changed receipt requires a fresh payload too.
    for name in list(matches):
        if name.startswith(DEPTH+'/'):
            base = name.rsplit('.', 2)[0]
            if base+'.segment.json' not in matches or base+'.ndjson.gz' not in matches:
                matches.pop(name)
    return matches


def link_member(source, target, name):
    original = safe_member(source, name)
    member = safe_member(target, name)
    member.parent.mkdir(parents=True, exist_ok=True)
    if not member.exists():
        os.link(original, member)
    elif not member.samefile(original):
        raise ValueError('Prior link conflicts with received data')


def restore_check(source, output, previous=None):
    """Restore sealed files only. Never hard-link a backup to its restore."""
    checksum = cache.checksum(source/'backup-manifest.json')
    manifest = verify_streamed_tree(source, checksum)
    output.mkdir(parents=True, exist_ok=False)
    source, target = cache.filesystem_path(source), cache.filesystem_path(output)
    for name, record in manifest['files'].items():
        if record.get('reused'):
            link_member(previous['restore'], target, name)
            if (target/name).samefile(source/name):
                raise ValueError('Backup and restore share a file')
        else:
            member = safe_member(target, name)
            member.parent.mkdir(parents=True, exist_ok=True)
            # All SQLite files were sealed by the online API. Require the
            # restored bytes to match the backup manifest exactly.
            shutil.copyfile(source/name, member)
    shutil.copyfile(source/'backup-manifest.json', target/'backup-manifest.json')
    if cache.checksum(target/'backup-manifest.json') != checksum:
        raise ValueError('Restore manifest changed')
    return verify_restored_content(output, streamed_manifest_sha256=checksum)


def finish(config, identity, files, previous=None):
    root = Path(config['destination']).resolve(strict=True)
    dest = root/'backups'/identity
    sealed = coverage(files)
    if any(not entry['sqlite'] and name.endswith('.sqlite3') for name, entry in files.items()):
        raise ValueError('Missing database verification')
    for name, record in files.items():
        if name.startswith(DEPTH+'/') and name.endswith('.ndjson.gz'):
            if depth_receipt(cache.filesystem_path(dest/name))[1] != record['sha256']:
                raise ValueError('Restored depth pair mismatch')
    manifest = dest/'backup-manifest.json'
    if manifest.exists():
        if json.loads(manifest.read_bytes())['files'] != files:
            raise ValueError('Conflicting backup manifest')
    else:
        atomic_json(manifest, dict(created_at=utc(), source=config['remote_source'], files=files,
                    prior_manifest_sha256=config.get('prior_manifest_sha256'),
                    depth_snapshot=dict(sealed_segments=sealed, active_partials_excluded=True)))
    pin = cache.checksum(manifest)
    print(utc(), 'Verifying and restoring', flush=True)
    restored = restore_check(dest, root/'restore-checks'/(identity+'-'+uuid4().hex[:8]), previous)
    if not restored['verified']:
        raise ValueError('Restore failed')
    if cache.checksum(manifest) != pin or cache.checksum(Path(restored['restored_to'])/manifest.name) != pin:
        raise ValueError('Manifest changed before publication')
    result = dict(schema=1, status='verified', destination=str(dest), last_verified_at=utc(),
                  last_restore_at=utc(), restore=restored, verified_files=len(files),
                  manifest_sha256=pin,
                  incremental_from=previous['identity'] if previous else None,
                  reused_files=sum(bool(v.get('reused')) for v in files.values()),
                  transferred_bytes=sum(v['bytes'] for v in files.values() if not v.get('reused')),
                  verified_bytes=sum(v['bytes'] for v in files.values()), schedule=config['schedule'])
    atomic_json(root/'backup-receipts'/(identity+'.json'), result)
    publish(config, result)
    atomic_json(root/'latest-verified.json', dict(identity=identity, sha256=result['manifest_sha256']))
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


def receiver_bytes(root):
    seen = set()
    used = 0
    for path, size in walk(cache.filesystem_path(root)):
        # Windows directory entries alone do not carry the physical file ID.
        info = path.stat()
        key = (info.st_dev, info.st_ino)
        if info.st_ino and info.st_nlink > 1:
            if key in seen:
                continue
            seen.add(key)
        used += size
    return used


def local_transfer(config, identity):
    if not re.fullmatch('[0-9a-f]{32}', identity):
        raise ValueError('Invalid snapshot identity')
    root = Path(config['destination']).resolve(strict=True)
    stage = root/'transfers'/identity
    raw = (stage/'inventory.json').read_bytes()
    plan_hash = hashlib.sha256(raw).hexdigest()
    if plan_hash != (stage/'inventory.sha256').read_text():
        raise ValueError('Invalid frozen inventory')
    previous = prior_snapshot(root, json.loads((stage/'base.json').read_bytes()), config)
    plan = json.loads(raw)
    reused = unchanged(plan, previous)
    plan = [entry for entry in plan if entry[0] not in reused]
    dest = cache.filesystem_path(root/'backups'/identity)
    files = completed(stage/'completed.ndjson', plan, dest)
    return plan_hash, plan, reused, dest, files


def progress(config, identity):
    """Local read only. Report saved bytes separately from completed members."""
    plan_hash, plan, reused, dest, files = local_transfer(config, identity)
    done = sum(record['bytes'] for record in files.values())
    partial = 0
    if len(files) < len(plan):
        key = transfer_key(identity, plan_hash, len(files), plan[len(files)][0])
        path = partial_path(dest, key, config.get('resume_seed'))
        if path.exists():
            partial = regular(path, exclusive=True)[2]
    return dict(completed_files=len(files), completed_bytes=done, partial_bytes=partial,
                saved_bytes=done+partial, estimated_transfer_bytes=sum(row[1][0] for row in plan),
                reused_files=len(reused))


def ssh_helper(config, arguments):
    helper = config['stream_helper']
    if not re.fullmatch(r'C:/[a-zA-Z0-9_./-]+', helper):
        raise ValueError('Invalid helper path')
    return ['ssh', '-T', *ssh_options(config), '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes',
            config['ssh_host'], '"C:/Program Files/TopSignalPython312/python.exe" -I -B '+helper+' '+arguments]


def network_enabled(config):
    return config.get('auto_resume_network') is True and config.get('auto_resume_recorders') is True


def recovery_checkpoint(config, identity, key):
    """Pin the exact resume inputs across a network wait under the receiver lock."""
    root = Path(config['destination']).resolve(strict=True)
    stage = root/'transfers'/identity
    if (root/'backup-receipts'/(identity+'.json')).exists():
        raise ValueError('Snapshot already verified')
    hashes = tuple(cache.checksum(stage/name) for name in
                   ('inventory.json', 'inventory.sha256', 'base.json', 'completed.ndjson'))
    if hashes[0] != (stage/'inventory.sha256').read_text():
        raise ValueError('Invalid frozen inventory')
    target = cache.filesystem_path(root/'backups'/identity)
    if key is None:
        # Connection failed at the first idle check of an existing resume.
        pin, plan, _, target, files = local_transfer(config, identity)
        if len(files) >= len(plan):
            raise ValueError('No unfinished member to resume')
        key = transfer_key(identity, pin, len(files), plan[len(files)][0])
    return hashes, key, checkpoint(target, key, config.get('resume_seed'))


def wait_recorders(config, deadline):
    previous, consecutive, delay = None, 0, 15
    while time.monotonic() < deadline:
        result = subprocess.run(ssh_helper(config, '--probe-recorders'), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        retry = network_enabled(config) and transient_ssh(result.returncode, result.stderr)
        if retry and not result.stdout:
            previous, consecutive = None, 0
        elif result.stderr:
            raise RuntimeError('Unexpected recorder probe diagnostic')
        elif result.returncode == DEFERRED and not result.stdout:
            previous, consecutive = None, 0
        elif not result.returncode and re.fullmatch(rb'[0-9a-f]{64}\r?\n', result.stdout):
            epoch = result.stdout.strip().decode('ascii')
            consecutive = consecutive+1 if epoch == previous else 1
            previous = epoch
            if consecutive == 3 and time.monotonic() < deadline:
                return epoch
        else:
            raise RuntimeError('Recorder probe failed')
        if not retry:
            delay = 15
        time.sleep(min(delay, max(0, deadline-time.monotonic())))
        if retry:
            delay = min(120, delay*2)
    raise TimeoutError('Recorder recovery wait exhausted')


def pull(config, identity, resume=False):
    # The receiver keeps its original exclusive lock. No task or detached
    # watcher survives a manual stop. Recovery types share the same limits.
    remaining, recovered = WAIT_BUDGET, None
    for attempt in range(MAX_RECOVERIES+1):
        try:
            return pull_once(config, identity, resume, recovered)
        except SenderDeferred as exc:
            if config.get('auto_resume_recorders') is not True or attempt >= MAX_RECOVERIES:
                raise
            resume, saved = exc.frozen, None
            reason = 'Recorder health deferred transfer.'
        except NetworkDeferred as exc:
            if not network_enabled(config) or attempt >= MAX_RECOVERIES:
                raise
            resume = True
            saved = recovery_checkpoint(config, identity, exc.key)
            reason = 'SSH network interruption.'
        print(utc(), reason, 'Waiting for recovery', attempt+1, flush=True)
        started = time.monotonic()
        if saved:
            time.sleep(min(15, max(0, remaining)))
        recovered = wait_recorders(config, started+remaining)
        if saved and saved != recovery_checkpoint(config, identity, saved[1]):
            raise ValueError('Backup checkpoint changed during network recovery')
        remaining -= time.monotonic()-started
        if remaining <= 0:
            raise TimeoutError('Backup recovery wait exhausted')
        print(utc(), 'Three healthy probes. Rechecking backup admission', identity, flush=True)


def pull_once(config, identity, resume, recovered):
    root = Path(config['destination']).resolve(strict=True)
    if not root.is_dir():
        raise OSError('Authorized backup destination unavailable')
    if not re.fullmatch('[0-9a-f]{32}', identity):
        raise ValueError('Invalid snapshot identity')
    try:
        require_idle(config)
    except SSHDisconnected as exc:
        if not resume:
            raise
        raise NetworkDeferred(None) from exc
    stage = root/'transfers'/identity
    latest = stage/'base.json' if resume else root/'latest-verified.json'
    pointer = json.loads(latest.read_bytes()) if latest.exists() else None
    previous = prior_snapshot(root, pointer, config)
    selection = None

    def invoke(offset=None, errors=None):
        suffix = (' --compare' if previous else '') if offset is None else ' --offset '+str(offset)
        if selection:
            suffix += ' --select'
        if recovered:
            suffix += ' --recovered '+recovered
        args = ssh_helper(config, '--send '+identity+suffix)
        return subprocess.Popen(args, stdin=subprocess.PIPE if offset is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=errors,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    used = receiver_bytes(root)
    capacity = min(LIMIT-used, shutil.disk_usage(root).free-FLOOR)
    if capacity < 2*PLAN_RESERVE:
        raise OSError('Insufficient receiver capacity')
    print(utc(), 'Checking inventory', identity, flush=True)
    dest = root/'backups'/identity
    frozen = stage/'inventory.json'
    ledger = stage/'completed.ndjson'
    if resume:
        raw = frozen.read_bytes()
        if hashlib.sha256(raw).hexdigest() != (stage/'inventory.sha256').read_text():
            raise ValueError('Invalid frozen inventory')
    else:
        with invoke() as proc:
            try:
                raw, _ = proc.communicate(timeout=7200)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            if proc.returncode == DEFERRED and not raw:
                raise SenderDeferred(frozen=False)
            if proc.returncode or not 0 < len(raw) <= PLAN_RESERVE:
                raise RuntimeError('Host inventory failed')
        recovered = None
        stage.mkdir(parents=True, exist_ok=False)
        frozen.write_bytes(raw)
        (stage/'inventory.sha256').write_text(hashlib.sha256(raw).hexdigest())
        atomic_json(stage/'base.json', pointer)
        dest.mkdir(parents=True, exist_ok=False)
    plan = json.loads(raw)
    if len(dict(plan)) != len(plan):
        raise ValueError('Duplicate inventory members')
    plan_hash = hashlib.sha256(raw).hexdigest()
    coverage(dict(plan))
    reused = unchanged(plan, previous)
    if reused:
        selection = bytes(name not in reused for name, _ in plan)
        plan = [entry for entry, take in zip(plan, selection) if take]
    count = len(plan)
    print(utc(), 'Reusing', len(reused), 'files. Transferring', count,
          'estimated bytes', sum(item[1][0] for item in plan), flush=True)
    target = cache.filesystem_path(dest)
    if not target.is_dir() or target.parent != cache.filesystem_path(root/'backups'):
        raise ValueError('Invalid destination')
    files = completed(ledger, plan, target)
    received = sum(record['bytes'] for record in files.values())
    budget = (capacity+received)//2 - 2*PLAN_RESERVE - (count+len(reused))*4096
    if received + sum(entry[1][0] for entry in plan[len(files):]) > budget:
        raise OSError('Backup and restore capacity insufficient')
    with ledger.open('ab') as progress:
        while len(files) < count:
            key = transfer_key(identity, plan_hash, len(files), plan[len(files)][0])
            seed = config.get('resume_seed')
            partial = checkpoint(target, key, seed)
            print(utc(), 'Receiving', len(files), 'of', count, 'saved bytes in next file',
                  partial['offset'] if partial else 0, flush=True)
            try:
                require_idle(config)
            except SSHDisconnected as exc:
                raise NetworkDeferred(key) from exc
            # A private file avoids filling a stderr pipe while the binary
            # stream is flowing. Only inspect a bounded, complete diagnostic.
            with tempfile.TemporaryFile(dir=stage) as errors, invoke(len(files), errors) as proc:
                timer = threading.Timer(7200, proc.kill)
                timer.start()
                try:
                    if read_frame(proc.stdout, 128) != ['stream-v2', plan_hash]:
                        raise ValueError('Inventory or sender protocol changed')
                    send_control(proc.stdin, json.dumps(partial, separators=(',', ':')).encode()+b'\n', selection)
                    receive(proc.stdout, target, files, plan, budget, progress, identity=identity,
                            plan_hash=plan_hash, resume=partial, seed=seed, acknowledgements=proc.stdin)
                    status = proc.wait(timeout=15)
                    if status == 255:
                        raise StreamEnded('SSH failed after stream boundary')
                    if status:
                        raise RuntimeError('Sender failed')
                    recovered = None
                    progress.flush()
                    os.fsync(progress.fileno())
                except (StreamEnded, CutFrame) as exc:
                    try:
                        status = proc.wait(timeout=15)
                    except BaseException:
                        proc.kill()
                        raise
                    errors.seek(0)
                    diagnostic = errors.read(4097)
                    if status == DEFERRED and not diagnostic and isinstance(exc, StreamEnded):
                        progress.flush()
                        os.fsync(progress.fileno())
                        raise SenderDeferred(frozen=True) from exc
                    if len(files) < count and network_enabled(config) and transient_ssh(status, diagnostic):
                        progress.flush()
                        os.fsync(progress.fileno())
                        next_key = transfer_key(identity, plan_hash, len(files), plan[len(files)][0])
                        raise NetworkDeferred(next_key) from exc
                    print(utc(), 'Sender stopped with exit status', status, file=sys.stderr, flush=True)
                    raise
                except BaseException:
                    proc.kill()
                    raise
                finally:
                    timer.cancel()
    for name in reused:
        link_member(previous['backup'], target, name)
    files.update(reused)
    return finish(config, identity, files, previous)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--send')
    mode.add_argument('--probe-recorders', action='store_true')
    mode.add_argument('--progress')
    mode.add_argument('--resume')
    parser.add_argument('--offset', type=int)
    parser.add_argument('--recovered')
    parser.add_argument('--compare', action='store_true')
    parser.add_argument('--select', action='store_true')
    args = parser.parse_args()
    if args.send is None and (args.offset is not None or args.compare or args.select or args.recovered is not None):
        parser.error('Sender arguments require --send')
    if args.resume is not None and not re.fullmatch('[0-9a-f]{32}', args.resume):
        parser.error('Invalid resume identity')
    settings = json.loads(Path(__file__).with_name('stream-config.json').read_text(encoding='utf-8-sig'))
    if args.progress is not None:
        print(json.dumps(progress(settings, args.progress)))
    elif args.send is not None or args.probe_recorders:
        try:
            if args.probe_recorders:
                cache._set_windows_priority(0x4000)
                print(recorder_epoch(settings))
            else:
                host(settings, args.send, args.offset, compare=args.compare, select=args.select, recovered=args.recovered)
        except RecorderDeferred:
            sys.exit(DEFERRED)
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
