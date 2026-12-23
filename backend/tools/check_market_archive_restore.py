"""Restore a verified backup to a new isolated directory; check exact inputs/model.

Stdlib only: this never loads application credentials, connects to a provider or
starts a bot. Retain the restored evidence and receipt; no automatic deletion.
"""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from itertools import islice
import json
from pathlib import Path
import sqlite3
from threading import Lock
import zlib

from backup_market_cache import SQLITE_SUFFIXES, backup, checksum, filesystem_path, verify, verify_sqlite


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def restore_check(source, output):
    verify(source)
    backup(source, output)
    return verify_restored_content(output)


def verify_streamed_tree(root, manifest_sha256):
    """Deep verification of one complete, local stream snapshot, including reused files."""
    root = filesystem_path(root).resolve(strict=True)
    path = root/'backup-manifest.json'
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest_sha256:
        raise ValueError('Streamed manifest changed')
    manifest = json.loads(raw)
    del raw
    sqlite_lock = Lock()

    def check_group(group):
        for name, expected in group:
            member = (root/name).resolve(strict=True)
            if not member.is_relative_to(root) or not member.is_file():
                raise ValueError('Invalid backup member')
            with member.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if digest != expected['sha256'] or member.stat().st_size != expected['bytes']:
                raise ValueError('Backup checksum mismatch: '+name)
            if expected['sqlite'] or member.suffix in SQLITE_SUFFIXES:
                # Never double-book the scratch volume reserve or SQLite cache.
                with sqlite_lock:
                    verify_sqlite(member, expected['sha256'])

    # Keep only four groups in flight, even for hundreds of thousands of
    # small recordings. Propagate every failure before copying or publishing.
    entries = iter(manifest['files'].items())
    pending = deque()
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='restore') as pool:
        while group := tuple(islice(entries, 32)):
            pending.append(pool.submit(check_group, group))
            if len(pending) == 4:
                pending.popleft().result()
        for job in pending:
            job.result()
    if checksum(path) != manifest_sha256:
        raise ValueError('Streamed manifest changed during verification')
    return manifest


def verify_restored_content(output, *, streamed_manifest_sha256=None):
    """Check immutable restored files and the original decision dependencies."""
    if streamed_manifest_sha256 is None:
        verify(output)
    else:
        verify_streamed_tree(output, streamed_manifest_sha256)
    samples = []
    for path in sorted(output.glob('market-archive/v1/*/archive.sqlite3')):
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
            rows = db.execute('SELECT d.id,d.payload FROM decisions d JOIN decision_commits c ON c.id=d.id ORDER BY d.at DESC')
            for index, row in enumerate(rows):
                record = json.loads(zlib.decompress(row[1]))
                model = record['forecast'].get('artifact_sha256')
                # A rule-based BUY/SELL can legitimately use no probabilistic
                # model. The producer records model use in forecast/artifact
                # metadata, independently of the chosen trading direction.
                if not model and (record.get('artifact_status') != 'no_model_used'
                                  or record['forecast'].get('forecasts')):
                    raise ValueError('Original model missing or corrupt')
                # Check the latest decision even when it legitimately used no
                # model, then find the most recent model-bearing decision too.
                if index and not model:
                    continue
                if digest(record['input_ids']) != record['input_sha256'] or len(record['input_ids']) != len(record['input_receipts']):
                    raise ValueError('Decision input list corrupt')
                for identity in record['input_ids']:
                    payload = db.execute('SELECT payload FROM bars WHERE id=?', (identity,)).fetchone()
                    if payload is None or digest(json.loads(zlib.decompress(payload[0]))) != identity:
                        raise ValueError('Original input missing or corrupt')
                if model:
                    artifact = db.execute('SELECT payload FROM artifacts WHERE id=?', (model,)).fetchone()
                    if artifact is None or digest(json.loads(zlib.decompress(artifact[0]))) != model:
                        raise ValueError('Original model missing or corrupt')
                samples.append(dict(owner_directory=path.parent.name, decision=row[0], inputs=len(record['input_ids']),
                                    input_sha256=record['input_sha256'], model_sha256=model))
                if model:
                    break
    if not any(sample['model_sha256'] for sample in samples):
        raise ValueError('No confirmed archived decision with original model to restore')
    return dict(verified=True, samples=samples, restored_to=str(output))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(restore_check(args.source.resolve(), args.output.resolve())))
