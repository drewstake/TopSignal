"""Recovery-path regressions. No host, credentials or trading services required."""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import math
from pathlib import Path
import json
import sqlite3
import zlib

import pytest

from tools import stream_market_backup as tool
from check_market_archive_restore import digest


def put(path, data=b'recording'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE records(id INTEGER)')
        db.execute('INSERT INTO records VALUES(1)')
        db.commit()
    return path


def archive(path):
    def packed(record):
        return zlib.compress(json.dumps(record).encode())
    database(path)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE decisions(id, at, payload);
            CREATE TABLE decision_commits(id);
            CREATE TABLE bars(id,payload);
            CREATE TABLE artifacts(id,payload);
            INSERT INTO decision_commits VALUES(1);
        """)
        bar, model = {'close': 12}, {'inputs': ['close']}
        inputs = [digest(bar)]
        record = dict(input_ids=inputs, input_sha256=digest(inputs), input_receipts=[{}],
                      forecast=dict(artifact_sha256=digest(model)))
        db.execute('INSERT INTO decisions VALUES(1,1,?)', (packed(record),))
        db.execute('INSERT INTO bars VALUES(?,?)', (digest(bar), packed(bar)))
        db.execute('INSERT INTO artifacts VALUES(?,?)', (digest(model), packed(model)))
        db.commit()


def sealed(source, folder='day'):
    raw = put(source/tool.DEPTH/folder/'00000000.ndjson.gz')
    put(raw.parent/'00000000.segment.json', json.dumps(dict(schema='mnq-depth-segment-v1',
        file=raw.name, bytes=raw.stat().st_size, sha256=tool.cache.checksum(raw))).encode())
    put(raw.parent/'00000001.ndjson.gz.partial')
    return raw


def stream(source, scratch, plan, start=0, prior=None):
    buf = BytesIO()
    tool.send(source, scratch, plan, start, buf, prior)
    buf.seek(0)
    return buf


def fixture(source, previous):
    sealed(source)
    sealed(source, 'totals/day')
    archive(source/'market-archive/v1/owner/archive.sqlite3')
    database(source/'market-archive/v1/owner/critical-spool.sqlite3')
    database(source/'topbot-worker-evidence-v1/worker.sqlite3')
    database(source/'trade-progress-v1/progress.sqlite3')
    database(source/'research-store-v1/research.sqlite3')
    database(source/'session-orderflow-v1/segments.sqlite3')
    put(source/'trade-progress-v1/progress.lock')
    put(source/'depth-heatmap-v1/skip')
    put(source/'depth-history-cache-v1/skip')
    put(source/'retired-journal-v1/id/journal.fernet')
    put(source/'execution-backups-v1/id/dump.fernet')
    put(source/'topbot-audit-backups-v1/id/verified.json')
    put(source/'backup-manifest.json', b'{}')
    put(previous/'sources/one.zip')
    put(previous/'versions/one/array')
    put(previous/'current.json')


def test_restore_original_decision_and_sealed_evidence(tmp_path, monkeypatch):
    source, history, prior = tmp_path/'live', tmp_path/'inputs', tmp_path/'prior'
    fixture(source, history)
    tool.cache.backup(history, prior)
    pin = tool.cache.checksum(prior/'backup-manifest.json')
    with pytest.raises(ValueError, match='manifest mismatch'):
        tool.inventory(source, prior, '0'*64)
    plan = tool.inventory(source, prior, pin)
    assert plan[0][0].endswith('/critical-spool.sqlite3')
    assert not any(name.endswith(('skip', '.partial', '.lock')) for name, _ in plan)
    root = tmp_path/'receiver'
    target = root/'backups'/'run'
    target.mkdir(parents=True)
    files = {}
    tool.receive(stream(source, tmp_path, plan, prior=prior), tool.cache.filesystem_path(target),
                 files, plan, 10**7)
    assert len(files) == len(plan)
    assert files['sources/one.zip']['origin'] == 'history'
    assert not (source/'sources/one.zip').exists()
    assert any(n.startswith('source-manifests/') for n in files)
    published = []
    monkeypatch.setattr(tool, 'publish', lambda config, result: published.append(result))
    config = dict(destination=root, remote_source=str(source), prior_manifest_sha256=pin, schedule='one time')
    result = tool.finish(config, 'run', files)
    assert published == [result] and result['restore']['samples'][0]['inputs'] == 1
    assert result['restore']['samples'][0]['model_sha256']
    put(target/'sources/one.zip', b'tampered')
    with pytest.raises(ValueError, match='checksum mismatch'):
        tool.finish(config, 'run', files)
    assert len(published) == 1


def test_wal_snapshot_excludes_uncommitted_and_sidecars(tmp_path):
    source, target = tmp_path/'live', tmp_path/'target'
    target.mkdir()
    live = database(source/'worker.sqlite3')
    with closing(sqlite3.connect(live)) as db:
        assert db.execute('pragma journal_mode=WAL').fetchone()[0] == 'wal'
        db.execute('INSERT INTO records VALUES (2)')
        db.commit()
        db.execute('INSERT INTO records VALUES (3)')
        plan = tool.inventory(source)
        assert len(plan) == 1
        tool.receive(stream(source, tmp_path, plan), target, {}, plan, 10**7)
        with closing(sqlite3.connect(target/live.name)) as restored:
            assert restored.execute('select id from records').fetchall() == [(1,), (2,)]
            assert restored.execute('pragma integrity_check').fetchone() == ('ok',)


@pytest.mark.parametrize('name', ['../a', '/escape', 'aux', 'C:/drive', 'file:stream', 'embedded\\name', 'x/../a'])
def test_reject_escape(tmp_path, name):
    with pytest.raises(ValueError):
        tool.safe_member(tmp_path, name)


def test_resume_only_complete_members(tmp_path):
    source, target = tmp_path/'source', tmp_path/'receiver'
    target.mkdir()
    put(source/'a')
    put(source/'b', b'data before disconnect')
    plan = tool.inventory(source)
    ledger = tmp_path/'ledger'
    buf = stream(source, tmp_path, plan).getvalue()
    with ledger.open('wb') as log, pytest.raises(EOFError):
        tool.receive(BytesIO(buf[:buf.index(b'before disconnect')]), target, {}, plan, 1000, log)
    files = tool.completed(ledger, plan, target)
    assert list(files) == ['a'] and not (target/'b').exists()
    assert list(tmp_path.glob('*.partial'))
    tool.receive(stream(source, tmp_path, plan, start=1), target, files, plan, 1000)
    assert list(files) == ['a', 'b']
    assert (source/'b').read_bytes() == (target/'b').read_bytes()


def test_reject_corrupt_depth_and_transport_or_oversize(tmp_path):
    source, target = tmp_path/'source', tmp_path/'receiver'
    target.mkdir()
    member = sealed(source)
    plan = tool.inventory(source)
    raw = stream(source, tmp_path, plan).getvalue()
    with pytest.raises(ValueError, match='capacity'):
        tool.receive(BytesIO(raw), target, {}, plan, 1)
    with pytest.raises(ValueError, match='checksum'):
        tool.receive(BytesIO(raw.replace(b'\nrecording', b'\ntampering')), target, {}, plan, 1000)
    put(member, b'tampering')
    with pytest.raises(ValueError, match='Sealed record changed'):
        stream(source, tmp_path, plan)


def test_overlapping_snapshot_stops_before_walk(tmp_path, monkeypatch):
    monkeypatch.setattr(tool, 'remote', lambda *args, **kwargs: '1')
    monkeypatch.setattr(tool, 'walk', lambda *args: pytest.fail('walked while busy'))
    with pytest.raises(RuntimeError, match='running'):
        tool.pull(dict(destination=tmp_path, stream_helper='C:/helper.py'), 'a'*32)


def test_unhealthy_recorder_stops_before_inventory(tmp_path, monkeypatch):
    for name in ('stage', 'scratch', 'live'):
        (tmp_path/name).mkdir()
    monkeypatch.setattr(tool.cache, '_set_windows_priority', lambda priority: None)
    monkeypatch.setattr(tool.cache, '_IO_GUARD', None)
    monkeypatch.setattr(tool, 'walk', lambda *args: pytest.fail('walked while unhealthy'))
    with pytest.raises(RuntimeError, match='deferred'):
        tool.host(dict(remote_source=tmp_path/'live', remote_staging=tmp_path/'stage',
                       scratch=tmp_path/'scratch', recorder_status=tmp_path/'missing'), 'a'*32, None)


def test_bounded_ssh_chunks_resume_then_reject_failed_restore(tmp_path, monkeypatch):
    source = tmp_path/'source'
    fixture(source, source)
    receiver = tmp_path/'receiver'
    receiver.mkdir()
    plan = tool.inventory(source)
    raw = json.dumps(plan).encode()
    calls, publications = [], []

    class Channel:
        def __init__(self, command, **kwargs):
            assert 'StrictHostKeyChecking=yes' in command and 'BatchMode=yes' in command
            self.returncode = 0
            if '--offset' not in command[-1]:
                return
            offset = int(command[-1].split()[-1])
            calls.append(offset)
            self.stdout = BytesIO()
            tool.line(self.stdout, sha256(raw).hexdigest())
            tool.send(source, tmp_path, plan[:offset+5], offset, self.stdout)
            self.stdout.seek(0)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, timeout):
            return raw, None

        def wait(self, timeout):
            return self.returncode

        def kill(self):
            self.returncode = 1

    monkeypatch.setattr(tool, 'remote', lambda *args, **kwargs: '0')
    monkeypatch.setattr(tool.subprocess, 'Popen', Channel)
    monkeypatch.setattr(tool, 'publish', lambda config, result: publications.append(result))
    restore = tool.restore_check
    monkeypatch.setattr(tool, 'restore_check', lambda *args: dict(verified=False))
    config = dict(destination=receiver, remote_source=str(source), schedule='once',
                  stream_helper='C:/helper.py', ssh_key='key', ssh_host='test')
    identity = '1'*32
    with pytest.raises(ValueError, match='Restore failed'):
        tool.pull(config, identity)
    assert not publications and calls == list(range(0, len(plan), 5))
    monkeypatch.setattr(tool, 'restore_check', restore)
    result = tool.pull(config, identity, resume=True)
    assert publications == [result] and calls == list(range(0, len(plan), 5))

def test_prepaid_reads_bound_every_byte_without_rounding_each_marker(tmp_path):
    now = [1.]
    def sleep(seconds):
        now[0] += math.ceil(seconds*64)/64
    health = put(tmp_path/'health', json.dumps(dict(at=tool.utc(), state='recording',
                 storage=dict(scan_stalled=False, scan_error=None, blocked_reason=None))).encode())
    guard = tool.RecordingGuard(8, health, clock=lambda: now[0], sleep=sleep)
    total = 0
    for size in [1024]*3072+[tool.MIB, 124, 3*tool.MIB, 0]:
        guard.check(size)
        total += size
        assert total <= (now[0]-1)*guard.rate
        assert 0 <= guard.remaining < tool.MIB
    assert now[0]-1 <= 1.01
    now[0] += 30
    guard.check(tool.MIB)
    assert now[0] >= 32
    now[0] += 3
    put(health, b'{}')
    with pytest.raises(RuntimeError, match='deferred'):
        guard.check(1)


def test_incremental_link_pairs_and_revalidate_both_copies(tmp_path, monkeypatch):
    source, root = tmp_path/'source', tmp_path/'receiver'
    fixture(source, source)
    worker = database(source/'topbot-worker-evidence-v1/zzz.sqlite3')
    original = source/'topbot-worker-evidence-v1/worker.sqlite3'
    original, worker = sorted([original, worker], key=lambda p: (p.stat().st_ctime_ns, p.name))
    publications = []
    monkeypatch.setattr(tool, 'publish', lambda config, result: publications.append(result))
    config = dict(destination=root, remote_source=str(source), schedule='test')
    def run(key, prior):
        target = root/'backups'/key
        target.mkdir(parents=True)
        plan = tool.inventory(source, compare=bool(prior))
        shared = tool.unchanged(plan, prior)
        delta = [entry for entry in plan if entry[0] not in shared]
        files = {}
        tool.receive(stream(source, tmp_path, delta), target, files, delta, 10**7)
        for name in shared:
            tool.link_member(prior['backup'], target, name)
        files.update(shared)
        return tool.finish(config, key, files, prior)
    first = run('a'*32, None)
    pointer = json.loads((root/'latest-verified.json').read_bytes())
    prior = tool.prior_snapshot(root, pointer, config)
    with pytest.raises(ValueError, match='not verified'):
        tool.prior_snapshot(root, dict(pointer, sha256='1'*64), config)
    assert not first['reused_files']
    put(source/'execution-backups-v1/today/dump.fernet')
    name = tool.DEPTH+'/day/00000000.ndjson.gz'
    marker = source/tool.DEPTH/'totals/day/00000000.segment.json'
    marker.write_bytes(marker.read_bytes()+b' ')
    shared = tool.unchanged(tool.inventory(source, compare=True), prior)
    assert name in shared and not any('/totals/' in n for n in shared)
    assert original.relative_to(source).as_posix() in shared
    assert worker.relative_to(source).as_posix() not in shared
    assert 'trade-progress-v1/progress.sqlite3' not in shared
    assert 'market-archive/v1/owner/critical-spool.sqlite3' not in shared
    second = run('b'*32, prior)
    assert second['reused_files'] == len(shared) and second['incremental_from'] == 'a'*32
    assert second['transferred_bytes'] < second['verified_bytes']
    backup = Path(second['destination'])/name
    restored = Path(second['restore']['restored_to'])/name
    assert backup.samefile(prior['backup']/name)
    assert restored.samefile(prior['restore']/name) and not backup.samefile(restored)
    usage = tool.receiver_bytes(root)
    assert usage < sum(size for _, size in tool.walk(root))
    put(restored, b'tampering')
    with pytest.raises(ValueError, match='checksum mismatch'):
        run('c'*32, prior)
    assert len(publications) == 2 and backup.read_bytes() == b'recording'
    put(backup, b'tampering')
    with pytest.raises(ValueError, match='checksum mismatch'):
        run('d'*32, prior)
    assert len(publications) == 2
