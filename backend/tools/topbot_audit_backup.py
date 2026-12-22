"""Verified, append-only local TopBot snapshots. The scheduled job only reads the live log."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.topbot_storage import DATABASE, ROUTE, check_identity, read_route, valid_owner


RESERVE = 20 * 1024**3


def write_json(path, data):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True, indent=2)
        handle.flush()
        os.fsync(handle.fileno())


def facts(db):
    guards = db.execute("SELECT account,state FROM daily_profit_guard ORDER BY account").fetchall()
    return dict(last_event=db.execute("SELECT max(seq) FROM events").fetchone()[0],
                fills=db.execute("SELECT count(*) FROM fill_identity").fetchone()[0],
                guards=len(guards), guard_sha256=sha256(json.dumps(guards).encode()).hexdigest())


def copy_database(source, target, *, token=None, install=None):
    target.parent.mkdir(parents=True, exist_ok=False)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        # Pin a consistent WAL snapshot across the receipt and the SQLite backup.
        src.execute("BEGIN")
        if token:
            check_identity(src, token)
        expected = facts(src)
        size = src.execute("PRAGMA page_count").fetchone()[0] * src.execute("PRAGMA page_size").fetchone()[0]
        if shutil.disk_usage(target.parent).free < RESERVE + 2 * size:
            raise OSError("TopBot backup capacity floor")
        with closing(sqlite3.connect(target)) as dest:
            src.backup(dest, pages=512)
            if install:
                with dest:
                    dest.execute("CREATE TABLE audit_storage(token TEXT PRIMARY KEY)")
                    dest.execute("INSERT INTO audit_storage VALUES(?)", (install,))
            # Consolidate every committed page in one file before verifying it.
            if dest.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise ValueError("Could not seal action log copy")
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as restored:
        if token or install:
            check_identity(restored, token or install)
        if restored.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or facts(restored) != expected:
            raise ValueError("TopBot snapshot verification failed")
    with target.open("rb") as handle:
        return dict(**expected, bytes=target.stat().st_size, sha256=file_digest(handle, "sha256").hexdigest())


def legacy_owners(directory):
    owners = {path.name: None for path in directory.iterdir() if valid_owner(path.name)}
    if not owners or (directory / ROUTE).exists():
        raise ValueError("Expected unmigrated TopBot action storage")
    return owners


def snapshot(directory, output, *, before=False):
    root, owners = (directory, legacy_owners(directory)) if before else read_route(directory)
    now = datetime.now(timezone.utc)
    name = ("before-" if before else "") + now.strftime("%Y%m%dT%H%M%S%fZ")
    pending = output / (name + ".partial")
    pending.mkdir(parents=True, exist_ok=False)
    receipts = {owner: copy_database(root / owner / DATABASE, pending / owner / DATABASE, token=token)
                for owner, token in owners.items()}
    write_json(pending / "verified.json", dict(started=now.isoformat(), files=receipts))
    pending.rename(output / name)
    return output / name


def migrate(directory, destination, before):
    """Offline only. Called under owned STOP, after both flat broker gates."""
    owners = legacy_owners(directory)
    receipts = json.loads((before / "verified.json").read_bytes())["files"]
    if owners.keys() != receipts.keys() or destination.exists() or destination == directory:
        raise ValueError("Invalid preflight snapshot or occupied destination")
    for owner, receipt in receipts.items():
        with (before / owner / DATABASE).open("rb") as handle:
            if file_digest(handle, "sha256").hexdigest() != receipt["sha256"]:
                raise ValueError("Preflight copy changed")
    destination.mkdir(parents=True, exist_ok=False)
    verified = {}
    for owner in owners:
        owners[owner] = uuid4().hex
        verified[owner] = copy_database(directory / owner / DATABASE, destination / owner / DATABASE,
                                        install=owners[owner])
    write_json(destination / "cutover.json", verified)
    # This rename is the commit point. A failed copy never publishes a route.
    pending = directory / (ROUTE + ".partial")
    write_json(pending, dict(root=str(destination), owners=owners))
    pending.rename(directory / ROUTE)
    (directory / "retired-v1").touch(exist_ok=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--before", action="store_true")
    args = parser.parse_args()
    print(snapshot(args.directory.resolve(), args.output.resolve(), before=args.before))
