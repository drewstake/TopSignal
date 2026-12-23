"""Recovery-path regressions. No host, credentials or trading services required."""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import math
from pathlib import Path
import json
import sqlite3
import sys
import threading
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


def test_resume_at_first_missing_byte(tmp_path):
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
    saved = tool.checkpoint(target, tool.transfer_key(None, None, 1, 'b'))
    assert saved['offset'] == len(b'data ')
    resumed = BytesIO()
    tool.send(source, tmp_path, plan, 1, resumed, resume=saved)
    assert b'data before disconnect' not in resumed.getvalue()
    resumed.seek(0)
    tool.receive(resumed, target, files, plan, 1000, resume=saved)
    assert list(files) == ['a', 'b']
    assert (source/'b').read_bytes() == (target/'b').read_bytes()


def test_progress_separates_partial_and_complete_bytes_without_network(tmp_path, monkeypatch):
    identity = 'c'*32
    stage = tmp_path/'transfers'/identity
    target = tmp_path/'backups'/identity
    raw = json.dumps([['a', [3, None, 'live']], ['b', [9, None, 'live']]]).encode()
    digest = sha256(raw).hexdigest()
    put(stage/'inventory.json', raw)
    put(stage/'inventory.sha256', digest.encode())
    put(stage/'base.json', b'null')
    put(stage/'completed.ndjson', b'["a", {"bytes":3}]\n')
    put(target/'a', b'abc')
    key = tool.transfer_key(identity, digest, 1, 'b')
    put(tool.partial_path(target, key, None), b'part')
    put(target.parent/'unrelated.partial', b'junk')
    monkeypatch.setattr(tool, 'remote', lambda *args, **kwargs: pytest.fail('unexpected network request'))
    assert tool.progress(dict(destination=tmp_path), identity) == dict(
        completed_files=1, completed_bytes=3, partial_bytes=4, saved_bytes=7,
        estimated_transfer_bytes=12, reused_files=0)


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
    with pytest.raises(tool.RecorderDeferred, match='deferred'):
        tool.host(dict(remote_source=tmp_path/'live', remote_staging=tmp_path/'stage',
                       scratch=tmp_path/'scratch', recorder_status=tmp_path/'missing'), 'a'*32, None)


def test_recovery_requires_fresh_depth_and_every_pinned_trade_scope(tmp_path, monkeypatch):
    health = dict(at=tool.utc(), last_frame_at=tool.utc(), state='recording', reason=None,
                  started_at='start', connection_started_at='connection', errors=1, reconnects=1,
                  storage=dict(scan_stalled=False, scan_error=None, blocked_reason=None))
    status = put(tmp_path/'depth', json.dumps(health).encode())
    config = dict(recorder_status=status, remote_source=tmp_path/'live',
                  progress_scopes_sha256=sha256(b'[["owner", 1], ["owner", 2]]').hexdigest())
    path = config['remote_source']/'trade-progress-v1/progress.sqlite3'
    path.parent.mkdir(parents=True)
    at = tool.time.time()
    data = dict(coverage_ready=True, active_positions=0, positions_without_fresh_mark=0,
                oldest_queued_seconds=0, observed_at=at, last_successful_write=at,
                last_snapshot_success=at, process_started_at=at-100, reconnects=3,
                snapshot_failures=0, queue_overflow_events=0, commit_failures=0, discarded_after_write_failure=0)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript("""CREATE TABLE trade_progress_meta(key PRIMARY KEY,value);
            CREATE TABLE trade_progress_scopes(owner,account,enabled,heartbeat,error);""")
        for account in (1, 2):
            db.execute("INSERT INTO trade_progress_scopes VALUES('owner', ?, 1, ?, NULL)", (account, at))
            db.execute("INSERT INTO trade_progress_meta VALUES('diagnostics:'||json_array('owner',?),?)",
                       (account, json.dumps(data)))
        healthy = tool.recorder_epoch(config)
        for change in [dict(coverage_ready=False), dict(active_positions=1), dict(last_successful_write=at-11),
                       dict(last_snapshot_success=at-50), dict(positions_without_fresh_mark=1)]:
            db.execute("UPDATE trade_progress_meta SET value=? WHERE rowid=2", (json.dumps(data|change),))
            with pytest.raises(tool.RecorderDeferred):
                tool.recorder_epoch(config)
        db.execute("UPDATE trade_progress_meta SET value=?", (json.dumps(data|dict(reconnects=4)),))
        assert healthy != tool.recorder_epoch(config)
        for statement in ["UPDATE trade_progress_scopes SET heartbeat=0", "UPDATE trade_progress_scopes SET error='down'",
                          "UPDATE trade_progress_scopes SET enabled=0 WHERE account=2"]:
            db.execute(statement)
            with pytest.raises(tool.RecorderDeferred):
                tool.recorder_epoch(config)
            db.execute("UPDATE trade_progress_scopes SET enabled=1, heartbeat=?, error=NULL", (at,))
        db.execute('DELETE FROM trade_progress_meta WHERE rowid=2')
        with pytest.raises(tool.RecorderDeferred):
            tool.recorder_epoch(config)
        db.execute("INSERT INTO trade_progress_meta VALUES('diagnostics:'||json_array('owner',2),?)", (json.dumps(data),))
    for change in [dict(last_frame_at='2020-01-01T00:00:00+00:00'), dict(state='stopped'),
                   dict(storage=health['storage']|dict(scan_error='busy'))]:
        put(status, json.dumps(health|change).encode())
        with pytest.raises(tool.RecorderDeferred):
            tool.recorder_epoch(config)
    put(status, json.dumps(health).encode())
    for folder in ('scratch', 'remote_staging'):
        config[folder] = tmp_path/folder
        config[folder].mkdir()
    monkeypatch.setattr(tool.cache, '_set_windows_priority', lambda priority: None)
    monkeypatch.setattr(tool.cache, '_IO_GUARD', None)
    with pytest.raises(tool.RecorderDeferred, match='changed since'):
        tool.host(config, 'a'*32, 0, recovered=healthy)


def test_probe_streak_resets_on_deferral_or_restart_and_is_bounded(monkeypatch):
    config = dict(stream_helper='C:/helper.py', ssh_key='key', ssh_host='test')
    clock = [0]
    monkeypatch.setattr(tool.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(tool.time, 'sleep', lambda delta: clock.__setitem__(0, clock[0]+delta))
    replies = iter(['a', 'a', None, 'a', 'a', 'b', 'b', 'b', 'ssh', 'malformed'])
    def probe(args, **kwargs):
        assert 'StrictHostKeyChecking=yes' in args and args[-1].endswith('--probe-recorders')
        token = next(replies, None)
        code = 255 if token == 'ssh' else tool.DEFERRED if not token else 0
        return tool.subprocess.CompletedProcess(args, code, stdout=b'' if code else (token*64+'\r\n').encode())
    monkeypatch.setattr(tool.subprocess, 'run', probe)
    assert tool.wait_recorders(config, 200) == 'b'*64
    assert clock[0] == 105
    for _ in range(2):
        with pytest.raises(RuntimeError, match='probe failed'):
            tool.wait_recorders(config, 200)
    with pytest.raises(TimeoutError):
        tool.wait_recorders(config, 125)
    assert clock[0] == 125


def test_deferrals_do_not_recreate_frozen_inventory_or_reset_retry_budget(monkeypatch):
    calls, deadlines = [], []
    def defer(config, identity, resume, recovered):
        calls.append((identity, resume, recovered))
        raise tool.SenderDeferred(frozen=len(calls) >= 2)
    def recover(config, deadline):
        deadlines.append(deadline)
        clock[0] += 30
        return 'f'*64
    clock = [0]
    monkeypatch.setattr(tool.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(tool, 'pull_once', defer)
    monkeypatch.setattr(tool, 'wait_recorders', recover)
    with pytest.raises(tool.SenderDeferred):
        tool.pull(dict(auto_resume_recorders=True), '1'*32)
    assert deadlines == [tool.WAIT_BUDGET]*tool.MAX_RECOVERIES
    assert calls == [('1'*32, False, None), ('1'*32, False, 'f'*64)] + [
        ('1'*32, True, 'f'*64)]*(tool.MAX_RECOVERIES-1)


RESET = b'client_loop: send disconnect: Connection reset\r\n'


@pytest.mark.parametrize('message', [
    RESET, b'client_loop: send disconnect: Broken pipe\n',
    b'ssh: connect to host archive port 22: Connection timed out',
    b'Timeout, server archive not responding.', b'Connection reset by 10.0.0.2 port 22',
])
def test_only_allowlisted_network_diagnostics_qualify(message):
    assert tool.transient_ssh(255, message)
    for code in (0, 1, tool.DEFERRED, -1):
        assert not tool.transient_ssh(code, message)
    for bad in [b'', b'Permission denied (publickey).', b'Host key verification failed.',
                b'unknown\n'+message, message+b'protocol failure', b'x'*4097]:
        assert not tool.transient_ssh(255, bad)


def test_network_probe_backoff_and_three_fresh_samples(monkeypatch):
    config = dict(stream_helper='C:/helper.py', ssh_key='key', ssh_host='test',
                  auto_resume_recorders=True, auto_resume_network=True)
    times, delays = [0], []
    def delay(seconds):
        times[0] += seconds
        delays.append(seconds)
    token = b'b'*64+b'\n'
    replies = iter([token, token, RESET, RESET, RESET, RESET, RESET, token, token, token,
                    b'Host key verification failed.'])
    def probe(args, **kwargs):
        reply = next(replies, RESET)
        ok = reply == token
        return tool.subprocess.CompletedProcess(args, 0 if ok else 255,
                                                stdout=token if ok else b'', stderr=b'' if ok else reply)
    monkeypatch.setattr(tool.time, 'monotonic', lambda: times[0])
    monkeypatch.setattr(tool.time, 'sleep', delay)
    monkeypatch.setattr(tool.subprocess, 'run', probe)
    assert tool.wait_recorders(config, 600) == 'b'*64
    assert delays == [15, 15, 15, 30, 60, 120, 120, 15, 15]
    with pytest.raises(RuntimeError, match='diagnostic'):
        tool.wait_recorders(config, 600)
    with pytest.raises(TimeoutError):
        tool.wait_recorders(config, 600)
    assert times == [600]


@pytest.mark.parametrize('failure', ['deferred', 'ssh', 'manual', 'disabled', 'corrupt', 'malformed',
                                     'reset', 'tampered', 'removed', 'changed_ledger', 'network_disabled',
                                     'denied', 'warning', 'corrupt_reset', 'bad_frame_reset'])
def test_only_confirmed_interruptions_reopen_frozen_transfer_at_saved_byte(tmp_path, monkeypatch, failure):
    identity, token = '1'*32, 'f'*64
    root = tmp_path/'receiver'
    root.mkdir()
    plan = [['a', [9, None, 'live']]]
    raw = json.dumps(plan).encode()
    pin = sha256(raw).hexdigest()
    calls, probes = [], []

    class Channel:
        def __init__(self, args, **kwargs):
            self.stdin, self.stdout = BytesIO(), BytesIO()
            calls.append(args[-1])
            self.returncode = 0
            if len(calls) == 1:
                return
            tool.line(self.stdout, ['stream-v2', pin])
            if len(calls) == 2:
                self.returncode = {'manual': -1, 'ssh': 255}.get(failure, tool.DEFERRED)
                if failure not in ('ssh', 'deferred', 'disabled', 'malformed', 'corrupt'):
                    if failure != 'manual':
                        self.returncode = 255
                    diagnostic = {'denied': b'Permission denied (publickey).',
                                  'warning': b'Host key verification failed.\n'+RESET}.get(failure, RESET)
                    kwargs['stderr'].write(diagnostic)
                if failure in ('malformed', 'bad_frame_reset'):
                    self.stdout.write(b'bad\n')
                else:
                    tool.line(self.stdout, [0, 'a', 9, 0])
                    corrupt = failure in ('corrupt', 'corrupt_reset')
                    self.stdout.write(b'recording' if corrupt else b'rec')
                    if corrupt:
                        tool.line(self.stdout, ['0'*64, None])
            else:
                assert len(calls) == 3 and args[-1].endswith('--offset 0 --recovered '+token)
                tool.line(self.stdout, [0, 'a', 9, 3])
                self.stdout.write(b'ording')
                tool.line(self.stdout, [sha256(b'recording').hexdigest(), None])
                tool.line(self.stdout, None)
            self.stdout.seek(0)

        def communicate(self, timeout):
            return raw, None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            if len(calls) == 3:
                saved = json.loads(self.stdin.getvalue())
                assert saved['offset'] == 3 and saved['prefix'] == sha256(b'rec').hexdigest()

        def wait(self, timeout):
            return self.returncode

        def kill(self):
            self.returncode = -1

    monkeypatch.setattr(tool, 'remote', lambda *a, **kw: '0')
    monkeypatch.setattr(tool, 'coverage', lambda files: None)
    monkeypatch.setattr(tool, 'finish', lambda *a: 'finished')
    monkeypatch.setattr(tool.subprocess, 'Popen', Channel)
    def recover(cfg, end):
        probes.append(end)
        if failure == 'changed_ledger':
            put(root/'transfers'/identity/'completed.ndjson', b'changed')
        if failure in ('tampered', 'removed'):
            path = next((root/'backups').glob('*.partial'))
            if failure == 'tampered':
                put(path, b'xyz')
            else:
                path.rename(path.with_suffix('.moved'))
        return token
    monkeypatch.setattr(tool, 'wait_recorders', recover)
    monkeypatch.setattr(tool.time, 'sleep', lambda seconds: None)
    config = dict(destination=root, stream_helper='C:/helper.py', ssh_key='key', ssh_host='test',
                  auto_resume_recorders=failure != 'disabled', auto_resume_network=failure != 'network_disabled')
    if failure in ('deferred', 'reset'):
        assert tool.pull(config, identity) == 'finished'
        assert len(probes) == 1 and (root/'backups'/identity/'a').read_bytes() == b'recording'
    elif failure in ('tampered', 'removed', 'changed_ledger'):
        with pytest.raises(ValueError, match='checkpoint changed'):
            tool.pull(config, identity)
        assert len(calls) == 2 and len(probes) == 1
    else:
        error = {'disabled': tool.SenderDeferred, 'corrupt': ValueError, 'malformed': ValueError,
                 'bad_frame_reset': ValueError, 'corrupt_reset': ValueError}
        with pytest.raises(error.get(failure, tool.StreamEnded)):
            tool.pull(config, identity)
        assert len(calls) == 2 and not probes


def test_reset_on_real_child_pipes_keeps_ledger_and_partial(tmp_path, monkeypatch):
    # An isolated child emits the observed Windows OpenSSH reset and exit
    # status on real handles. No live network or recorder is involved.
    root, identity = tmp_path/'receiver', 'b'*32
    stage = root/'transfers'/identity
    raw = json.dumps([['a', [3, None, 'live']], ['b', [9, None, 'live']]]).encode()
    pin = sha256(raw).hexdigest()
    put(stage/'inventory.json', raw)
    put(stage/'inventory.sha256', pin.encode())
    put(stage/'base.json', b'null')
    put(stage/'completed.ndjson', b'["a", {"bytes":3}]\n')
    put(root/'backups'/identity/'a', b'abc')
    token, commands, probes = 'c'*64, [], []
    script = r"""
import hashlib,json,sys
attempt,pin=sys.argv[1:]
print(json.dumps(['stream-v2',pin]),flush=True)
resume=json.loads(sys.stdin.buffer.readline())
offset=0 if resume is None else resume['offset']
print(json.dumps([1,'b',9,offset]),flush=True)
if attempt=='1':
    assert resume is None
    sys.stdout.buffer.write(b'rec')
    sys.stdout.buffer.flush()
    sys.stderr.write('client_loop: send disconnect: Connection reset\n')
    sys.exit(255)
assert offset==3 and resume['prefix']==hashlib.sha256(b'rec').hexdigest()
sys.stdout.buffer.write(b'ording')
sys.stdout.buffer.write(json.dumps([hashlib.sha256(b'recording').hexdigest(),None]).encode()+b'\nnull\n')
"""
    def child(config, args):
        commands.append(args)
        return [sys.executable, '-I', '-B', '-c', script, str(len(commands)), pin]
    def idle(config):
        # Lose the link again at readmission. The original checkpoint and
        # health checks must still be required on the next attempt.
        if len(commands) == 1 and len(probes) == 1:
            raise tool.SSHDisconnected()
    monkeypatch.setattr(tool, 'ssh_helper', child)
    monkeypatch.setattr(tool, 'require_idle', idle)
    monkeypatch.setattr(tool, 'wait_recorders', lambda cfg, end: probes.append(end) or token)
    monkeypatch.setattr(tool.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(tool, 'coverage', lambda files: None)
    monkeypatch.setattr(tool, 'finish', lambda config, identity, files, previous: files)
    config = dict(destination=root, auto_resume_recorders=True, auto_resume_network=True)
    result = tool.pull(config, identity, resume=True)
    assert len(commands) == len(probes) == 2
    assert commands[-1].endswith('--offset 1 --recovered '+token)
    assert list(result) == ['a', 'b']
    assert (root/'backups'/identity/'b').read_bytes() == b'recording'
    assert len((stage/'completed.ndjson').read_bytes().splitlines()) == 2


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
            self.stdin = BytesIO()
            self.stdout = BytesIO()
            tool.line(self.stdout, ['stream-v2', sha256(raw).hexdigest()])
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


def test_only_measured_work_reduces_pacing_and_never_banks_slow_reads(tmp_path, monkeypatch):
    clock = [0.]
    def advance(seconds):
        clock[0] += seconds
    health = put(tmp_path/'health', json.dumps(dict(at=tool.utc(), state='recording',
                 storage=dict(scan_stalled=False, scan_error=None, blocked_reason=None))).encode())
    guard = tool.RecordingGuard(8, health, clock=lambda: clock[0], sleep=advance)
    monkeypatch.setattr(tool.cache, '_IO_GUARD', guard)
    with tool.measured_reads():
        advance(.05)
        tool.cache.io_checkpoint(tool.MIB)
        assert clock[0] == pytest.approx(.125, abs=1e-6)
        advance(.5)
        tool.cache.io_checkpoint(tool.MIB)
        assert clock[0] == pytest.approx(.625, abs=1e-6)
        tool.cache.io_checkpoint(tool.MIB)
        assert clock[0] == pytest.approx(.75, abs=1e-6)
    advance(60)
    tool.read_block(BytesIO(b'a'*tool.MIB), tool.MIB)
    assert clock[0] == pytest.approx(60.875, abs=1e-6)
    # All elapsed time from an idle socket is excluded, even for prepaid reads.
    total, started = 0, clock[0]
    for size in [100, 300000, 700, 450000, 200000]*12:
        with tool.measured_reads():
            advance(.003)
            tool.cache.io_checkpoint(size)
        total += size
        assert total <= (clock[0]-started)*guard.rate + 1
    with tool.measured_reads(), pytest.raises(tool.RecorderDeferred):
        put(health, b'{}')
        advance(3)
        tool.cache.io_checkpoint(tool.MIB)
    assert guard.read_started is None


def test_depth_batch_boundaries_disconnect_and_per_file_resume(tmp_path):
    class Writes(BytesIO):
        def __init__(self):
            super().__init__()
            self.sizes = []

        def write(self, data):
            self.sizes.append(len(data))
            return super().write(data)

    source, target = tmp_path/'source', tmp_path/'target'
    target.mkdir()
    for index in range(12):
        sealed(source, f'day{index:02d}')
    plan = tool.inventory(source)
    buf = Writes()
    tool.send(source, tmp_path, plan, 0, buf)
    raw = buf.getvalue()
    assert len(buf.sizes) == 3 and raw.endswith(b'null\n')
    assert max(buf.sizes) <= tool.MIB
    cut = raw.index(b'\nrecording', buf.sizes[0])+4
    files = {}
    with pytest.raises(tool.StreamEnded):
        tool.receive(BytesIO(raw[:cut]), target, files, plan, 100000)
    assert len(files) == 16
    key = tool.transfer_key(None, None, 16, plan[16][0])
    partial = tool.checkpoint(target, key)
    assert partial['offset'] == 3
    tail = BytesIO()
    tool.send(source, tmp_path, plan, 16, tail, resume=partial)
    tool.receive(BytesIO(tail.getvalue()), target, files, plan, 100000, resume=partial)
    assert list(files) == [name for name, _ in plan]
    for name, record in files.items():
        assert tool.cache.checksum(source/name) == tool.cache.checksum(target/name) == record['sha256']


def test_depth_batch_health_limit_short_write_and_database_boundary(monkeypatch):
    raw, name = BytesIO(), tool.DEPTH+'/day/00000000.ndjson.gz'
    batch = tool.DepthBatch(raw)
    batch.begin(name).write(b'a'*tool.MIB)
    batch.write(b'b')
    assert raw.tell() == tool.MIB
    assert batch.begin('archive.sqlite3') is raw and raw.tell() == tool.MIB+1
    batch.begin(name).write(b'c')
    def defer():
        raise tool.RecorderDeferred('deferred')
    with monkeypatch.context() as patch:
        patch.setattr(tool.cache, 'io_checkpoint', defer)
        with pytest.raises(tool.RecorderDeferred):
            batch.flush()
    assert raw.tell() == tool.MIB+1
    monkeypatch.setattr(raw, 'write', lambda data: len(data)-1)
    with pytest.raises(OSError, match='Incomplete depth batch'):
        batch.flush()


def test_parallel_checks_cover_all_groups_and_both_copies(tmp_path, monkeypatch):
    root = tmp_path/'backup'
    files = {}
    for n in range(136):
        path = put(root/f'{n}.bin', bytes([n])*1024)
        files[path.name] = dict(bytes=1024, sha256=tool.cache.checksum(path), sqlite=False, reused=True)
    manifest = put(root/'backup-manifest.json', json.dumps(dict(files=files)).encode())
    pin = tool.cache.checksum(manifest)
    original = tool.hashlib.file_digest
    pair = threading.Barrier(2, timeout=5)
    threads = set()
    def observe(stream, algorithm):
        if Path(stream.name).name in ('0.bin', '32.bin'):
            threads.add(threading.get_ident())
            pair.wait()
        return original(stream, algorithm)
    with monkeypatch.context() as patch:
        patch.setattr(tool.hashlib, 'file_digest', observe)
        assert tool.verify_streamed_tree(root, pin)['files'] == files
    assert len(threads) == 2
    with pytest.raises(ValueError, match='manifest changed'):
        tool.verify_streamed_tree(root, 'f'*64)
    for index in (34, 135):
        item = root/f'{index}.bin'
        old = item.read_bytes()
        put(item, b'x'*len(old))
        with pytest.raises(ValueError, match='checksum mismatch'):
            tool.verify_restored_content(root, streamed_manifest_sha256=pin)
        put(item, old)
    files['../outside'] = files.pop('0.bin')
    put(tmp_path/'outside', (root/'0.bin').read_bytes())
    put(manifest, json.dumps(dict(files=files)).encode())
    with pytest.raises(ValueError, match='Invalid backup member'):
        tool.verify_streamed_tree(root, tool.cache.checksum(manifest))


@pytest.mark.parametrize('marked', [True, False])
def test_parallel_verifier_fails_closed_on_invalid_sqlite_with_matching_hash(tmp_path, marked):
    path = put(tmp_path/'data.sqlite3', b'not a database')
    record = dict(bytes=path.stat().st_size, sha256=tool.cache.checksum(path), sqlite=marked)
    manifest = put(tmp_path/'backup-manifest.json', json.dumps(dict(files={path.name: record})).encode())
    with pytest.raises(sqlite3.DatabaseError):
        tool.verify_streamed_tree(tmp_path, tool.cache.checksum(manifest))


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


def test_database_retry_uses_retained_snapshot_even_if_live_data_changes(tmp_path):
    source, target = tmp_path/'live', tmp_path/'receiver'
    target.mkdir()
    db = database(source/'progress.sqlite3')
    plan = tool.inventory(source)
    metadata = dict(identity='a'*32, plan_hash='b'*64)
    key = tool.transfer_key('a'*32, 'b'*64, 0, db.name)
    buf = BytesIO()
    with pytest.raises(EOFError, match='acknowledgement'):
        tool.send(source, tmp_path, plan, 0, buf, acknowledgements=BytesIO(), **metadata)
    sealed = tmp_path/(key+'.sqlite3')
    expected = sealed.read_bytes()
    header_length = buf.getvalue().index(b'\n')+1
    sent = 3073
    with pytest.raises(EOFError):
        tool.receive(BytesIO(buf.getvalue()[:header_length+sent]), target, {}, plan, 10**6, **metadata)
    partial = tool.checkpoint(target, key)
    assert partial['offset'] == sent
    with closing(sqlite3.connect(db)) as live:
        live.execute('INSERT INTO records VALUES (2)')
        live.commit()
    # A second disconnect after more bytes must keep the original snapshot.
    out = BytesIO()
    with pytest.raises(EOFError, match='acknowledgement'):
        tool.send(source, tmp_path, plan, 0, out, resume=partial, acknowledgements=BytesIO(b'bad\n'), **metadata)
    assert out.getvalue().split(b'\n', 1)[1].startswith(expected[sent:])
    with pytest.raises(EOFError):
        tool.receive(BytesIO(out.getvalue()[:out.getvalue().index(b'\n')+1+127]),
                     target, {}, plan, 10**6, resume=partial, **metadata)
    partial = tool.checkpoint(target, key)
    assert partial['offset'] == sent+127 and sealed.read_bytes() == expected
    ack = (key+' '+sha256(expected).hexdigest()+'\n').encode()
    out = BytesIO()
    tool.send(source, tmp_path, plan, 0, out, resume=partial, acknowledgements=BytesIO(ack), **metadata)
    assert not sealed.exists()
    out.seek(0)
    returned = BytesIO()
    files = {}
    with (tmp_path/'ledger').open('ab') as ledger:
        tool.receive(out, target, files, plan, 10**6, ledger, resume=partial,
                     acknowledgements=returned, **metadata)
    assert returned.getvalue() == ack
    assert (target/db.name).read_bytes() == expected
    assert files[db.name]['source_state'] is None
    assert files == tool.completed(tmp_path/'ledger', plan, target)
    with closing(sqlite3.connect(target/db.name)) as restored:
        assert restored.execute('SELECT id FROM records').fetchall() == [(1,)]


def test_legacy_snapshot_tail_only_and_full_hash_gate(tmp_path):
    source, target = tmp_path/'live', tmp_path/('b'*32)
    target.mkdir()
    db = database(source/'worker.sqlite3')
    plan = tool.inventory(source)
    key = tool.transfer_key(None, None, 0, db.name)
    sealed = database(tmp_path/'saved'/'snapshot.sqlite3')
    data = sealed.read_bytes()
    partial = put(tmp_path/(target.name+'.'+'f'*32+'.partial'), data[:-54])
    seed = dict(key=key, partial=partial.name, prefix=tool.cache.checksum(partial),
                offset=len(data)-54, state=tool.regular(sealed), size=len(data),
                sha256=tool.cache.checksum(sealed), snapshot=str(sealed))
    saved = tool.checkpoint(target, key, seed)
    ack = (key+' '+seed['sha256']+'\n').encode()
    with pytest.raises(ValueError, match='snapshot changed'):
        tool.send(source, tmp_path, plan, 0, BytesIO(), resume=saved,
                  seed=dict(seed, state=[]), acknowledgements=BytesIO(ack))
    buf = BytesIO()
    tool.send(source, tmp_path, plan, 0, buf, resume=saved, seed=seed, acknowledgements=BytesIO(ack))
    header, tail = buf.getvalue().split(b'\n', 1)
    assert json.loads(header)[3] == len(data)-54 and tail[:54] == data[-54:] and len(tail) < 200
    put(partial, b'x'+data[1:-54])
    with pytest.raises(ValueError, match='checksum mismatch'):
        tool.checkpoint(target, key, seed)
    put(partial, data[:-54])
    damaged = header+b'\n'+bytes([tail[0]^1])+tail[1:]
    with pytest.raises(ValueError, match='checksum mismatch'):
        tool.receive(BytesIO(damaged), target, {}, plan, 10**6, seed=seed, resume=saved)
    assert not (target/db.name).exists()
    put(partial, data[:-54])
    buf.seek(0)
    tool.receive(buf, target, {}, plan, 10**6, seed=seed, resume=saved)
    assert (target/db.name).read_bytes() == sealed.read_bytes() == data


def test_reject_mismatched_partial_and_wrong_scope_or_changed_source(tmp_path):
    source, target = tmp_path/'live', tmp_path/'receiver'
    target.mkdir()
    member = put(source/'sample', b'0123456789')
    plan = tool.inventory(source)
    key = tool.transfer_key(None, None, 0, member.name)
    temp = put(tool.partial_path(target, key, None), b'0123')
    saved = tool.checkpoint(target, key)
    for wrong in (dict(saved, key='f'*64), dict(saved, offset=-1), dict(saved, offset=11),
                  dict(saved, prefix='a'*64)):
        with pytest.raises(ValueError):
            tool.send(source, tmp_path, plan, 0, BytesIO(), resume=wrong)
    buf = BytesIO()
    tool.send(source, tmp_path, plan, 0, buf, resume=saved)
    put(temp, b'xxxx')
    with pytest.raises(ValueError, match='prefix changed'):
        tool.receive(BytesIO(buf.getvalue()), target, {}, plan, 1000, resume=saved)
    assert temp.read_bytes() == b'xxxx'
    put(member, b'changed')
    with pytest.raises(ValueError, match='prefix mismatch'):
        tool.send(source, tmp_path, plan, 0, BytesIO(), resume=saved)
    with pytest.raises(ValueError, match='Unexpected byte offset'):
        tool.receive(BytesIO(buf.getvalue()), target, {}, plan, 1000)
    with pytest.raises(ValueError, match='capacity'):
        tool.receive(BytesIO(buf.getvalue()), target, {}, plan, 7, resume=saved)


def test_interrupted_marker_and_missing_database_snapshot(tmp_path):
    source, target = tmp_path/'live', tmp_path/'receiver'
    target.mkdir()
    raw = sealed(source)
    marker = raw.parent/'00000000.segment.json'
    plan = [item for item in tool.inventory(source) if item[0].endswith('.json')]
    key = tool.transfer_key(None, None, 0, plan[0][0])
    put(tool.partial_path(target, key, None), marker.read_bytes()[:25])
    saved = tool.checkpoint(target, key)
    buf = BytesIO()
    tool.send(source, tmp_path, plan, 0, buf, resume=saved)
    buf.seek(0)
    tool.receive(buf, target, {}, plan, 10000, resume=saved)
    assert (target/plan[0][0]).read_bytes() == marker.read_bytes()
    db = database(tmp_path/'db'/'worker.sqlite3')
    key = tool.transfer_key(None, None, 0, db.name)
    with pytest.raises(ValueError, match='No matching sealed snapshot'):
        tool.send(db.parent, tmp_path, tool.inventory(db.parent), 0, BytesIO(),
                  resume=dict(saved, key=key), acknowledgements=BytesIO())
