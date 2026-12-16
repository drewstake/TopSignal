"""Daily MNQ research coverage from local, committed recorder evidence."""
from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import zlib

from tools.read_depth_history import child_signature, read_manifest, safe_path, timestamp, verified_rows
from tools.recording_inventory import directories
from .trading_day import futures_session_is_open, trading_day_bounds_utc

CONTRACT = re.compile(r"CON\.F\.US\.MNQ\.[A-Z0-9]{1,12}")
CAPTURE = re.compile(r"[a-f0-9]{32}")
CACHE_BYTES = 128 * 1024**2
FREE_FLOOR = 10 * 1024**3
CACHE_VERSION = "second-quality-v2"
ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error, zlib.error, EOFError)
GOOD = "usable"
UNVERIFIED = "unchecked"
REASONS = {
    GOOD: "Usable observations", UNVERIFIED: "Worker inputs saved, continuity unverified",
    "absent": "No saved observations", "unknown": "Coverage unknown", "pending": "Awaiting sealed observations",
    "overlap": "Capture or contract boundary", "reset": "Reset or reconnect", "clock": "Unreliable provider time",
    "stale": "Stale bid or ask", "missing_side": "Missing bid or ask", "crossed": "Locked or crossed book",
    "invalid": "Invalid observation", "quality_unknown": "Book quality was not recorded",
    "unreadable": "Unreadable recording", "hole": "Missing recorder inputs",
    "worker_quality": "Worker book or receipt continuity failed",
}


@lru_cache(maxsize=128)
def schedule(day: date):
    start, end = trading_day_bounds_utc(day)
    cursor, stop = int(start.timestamp()), int(end.timestamp()) + 1
    periods = []
    while cursor < stop:
        if futures_session_is_open(datetime.fromtimestamp(cursor, timezone.utc), symbol="MNQ"):
            if periods and periods[-1][1] == cursor:
                periods[-1][1] = cursor + 60
            else:
                periods.append([cursor, cursor + 60])
        cursor += 60
    return periods


def recent_sessions(day: date, count=5):
    result = []
    while len(result) < count:
        if schedule(day):
            result.append(day)
        day -= timedelta(days=1)
    return result


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def quality(p):
    if any(key not in p for key in ("quality_flags", "side_age_ms", "provider_age_ms")):
        return "quality_unknown"
    flags = set(p["quality_flags"])
    if flags & {"connect", "disconnect", "end", "roll", "reset", "gap", "epoch_changed", "contract_changed",
                "receipt_gap", "receipt_time_reversed"}:
        return "reset"
    bid, ask = p.get("best_bid"), p.get("best_ask")
    if not number(bid) or not number(ask) or min(bid, ask) <= 0 or "missing_side" in flags:
        return "missing_side"
    if bid >= ask or "locked_or_crossed" in flags:
        return "crossed"
    for field, reason in (("side_age_ms", "stale"), ("provider_age_ms", "clock")):
        ages = p.get(field) or {}
        if any(not number(ages.get(side)) or not 0 <= ages[side] <= 2000 for side in ("bid", "ask")):
            return reason
    if flags:
        return "invalid"
    return GOOD


def append_span(out, a, b, stream, reason):
    if b <= a:
        return
    if out and out[-1][1] == a and out[-1][2:] == [stream, reason]:
        out[-1][1] = b
    else:
        out.append([a, b, stream, reason])


def summarize_segment(rows, chain):
    seconds = {}
    for row in rows:
        contract = row["contract_id"]
        if not CONTRACT.fullmatch(contract):
            continue
        at = int(timestamp(row["received_at"]).timestamp())
        p = row["payload"]
        raw_id, generation = p.get("source_capture_id"), p.get("generation")
        if raw_id is None or generation is None:
            stream, state = f"{contract}/{chain}", "quality_unknown"
        else:
            if not CAPTURE.fullmatch(raw_id) or type(generation) is not int:
                raise ValueError("Invalid source capture identity")
            stream, state = f"{contract}/{raw_id}/{generation}/{chain}", quality(p)
        old = seconds.get(at)
        if old and old[0] != stream:
            state = "overlap"
        elif old and old[1] != GOOD:
            state = old[1]
        seconds[at] = (stream, state)
    spans = []
    for at, (stream, state) in sorted(seconds.items()):
        append_span(spans, at, at+1, stream, state)
    return spans


def cache_db(root, owner):
    directory = root / "mnq-coverage-v1" / owner
    if shutil.disk_usage(root).free < FREE_FLOOR:
        return None
    safe_path(directory, root)
    directory.mkdir(parents=True, exist_ok=True)
    path = safe_path(directory / "segments.sqlite3", root)
    db = sqlite3.connect(path, timeout=.5)
    try:
        size = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={CACHE_BYTES // size}")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("CREATE TABLE IF NOT EXISTS facts(path TEXT PRIMARY KEY, identity TEXT, payload BLOB, digest TEXT)")
        return db
    except BaseException:
        db.close()
        raise


def cached_fact(index, key, identity):
    if index is not None:
        try:
            old = index.execute("SELECT payload,digest FROM facts WHERE path=? AND identity=?", (key, identity)).fetchone()
            if old and sha256(old[0]).hexdigest() == old[1]:
                return json.loads(zlib.decompress(old[0]))
        except (sqlite3.Error, ValueError, zlib.error):
            pass  # The sealed source is authoritative if the optional cache is damaged.
    return None


def save_fact(index, key, identity, value):
    if index is not None:
        packed = zlib.compress(json.dumps(value, separators=(",", ":")).encode())
        try:
            index.execute("INSERT OR REPLACE INTO facts VALUES(?,?,?,?)", (key, identity, packed, sha256(packed).hexdigest()))
        except sqlite3.Error:
            pass


@contextmanager
def optional_cache(root, owner):
    try:
        index = cache_db(root, owner)
    except (sqlite3.Error, OSError):
        index = None
    try:
        yield index
    finally:
        if index is not None:
            try:
                index.commit()
            except sqlite3.Error:
                pass
            index.close()


def segment_facts(index, marker, m, totals, observe=None):
    raw = marker.parent / m["file"]
    signature = child_signature(raw, marker.parent)
    if signature[2] != m["bytes"]:
        raise ValueError("Recording length changed")
    identity = sha256(json.dumps([CACHE_VERSION, m, signature], sort_keys=True).encode()).hexdigest()
    key = str(marker.relative_to(totals))
    # A dataset needs the verified observations themselves, even on a summary cache hit.
    old = cached_fact(index, key, identity) if observe is None else None
    if old is not None:
        return old
    rows = verified_rows(marker, m, totals)
    if rows[0]["received_at"] != m["first_received_at"] or rows[-1]["received_at"] != m["last_received_at"]:
        raise ValueError("Recording time bounds mismatch")
    spans = summarize_segment(rows, m["capture_id"])
    if child_signature(raw, marker.parent) != signature:
        raise ValueError("Recording changed during verification")
    if observe is not None:
        observe(key, m, rows)
    save_fact(index, key, identity, spans)
    return spans


def market_facts(root, owner, start, end, *, observe=None, persist=True):
    totals = root / "depth-recordings-v1" / "totals"
    spans, errors, through = [], 0, None
    if not totals.is_dir():
        return spans, errors, through
    safe_path(totals, root)
    with (optional_cache(root, owner) if persist else nullcontext()) as index:
        for day_dir, _ in directories(totals, r"\d{4}-\d{2}-\d{2}"):
            for run, _ in directories(day_dir, r"[a-f0-9]{32}"):
                safe_path(run, totals)
                # A run stays in its launch-date directory across midnight and can span weeks.
                names = sorted(p for p in run.glob("*.segment.json") if re.fullmatch(r"\d{8}\.segment\.json", p.name))
                if not names:
                    continue

                def manifest(path):
                    return read_manifest(path, totals, validated_parent=run)

                try:
                    head, tail = manifest(names[0]), manifest(names[-1])
                    if head["owner_hash"] != owner or head["data_live"] is not False:
                        continue
                    if timestamp(tail["last_received_at"]).timestamp() < start or timestamp(head["first_received_at"]).timestamp() >= end:
                        continue
                    lo = bisect_left(names, start, key=lambda p: timestamp(manifest(p)["last_received_at"]).timestamp())
                    hi = bisect_left(names, end, key=lambda p: timestamp(manifest(p)["first_received_at"]).timestamp())
                    selected = names[max(0, lo-1):hi+1]
                except ERRORS:
                    # A damaged boundary receipt must not hide readable neighbors.
                    selected = names
                previous = None
                for n, marker in enumerate(selected):
                    try:
                        m = manifest(marker)
                        if m["owner_hash"] != owner or m["data_live"] is not False:
                            continue
                        if (m["capture_id"] != run.name or m["schema"] != "mnq-depth-segment-v1"
                                or m["source"] != "projectx" or m["synthetic"] is not False):
                            raise ValueError("Invalid sealed segment")
                        first, last = (timestamp(m[k]).timestamp() for k in ("first_received_at", "last_received_at"))
                        if last < first:
                            raise ValueError("Receipt time reversal")
                        if last < start or first >= end:
                            previous = m["last_index"]
                            continue
                        try:
                            facts = segment_facts(index, marker, m, totals, observe)
                        except ERRORS:
                            spans.append([int(first), int(last)+1, "", "unreadable"])
                            raise
                        if previous is not None and previous+1 != m["first_index"]:
                            spans.append([int(first), int(first)+1, "", "hole"])
                        previous = m["last_index"]
                        spans.extend(facts)
                        if facts:
                            through = max(through or 0, min(end, facts[-1][1]))
                    except ERRORS:
                        errors += 1
                        previous = None
                    if index is not None and n % 32 == 31:
                        try:
                            index.commit()
                        except sqlite3.Error:
                            pass
    return spans, errors, through


def sqlite_read(path):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def file_version(path):
    def version(f):
        try:
            st = f.stat()
            return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino
        except FileNotFoundError:
            return None
    return version(path), version(Path(str(path)+"-wal"))


@lru_cache(maxsize=512)
def capture_bounds(path, version, owner):
    from .topbot_evidence import SCHEMA, canonical
    with closing(sqlite_read(path)) as db:
        meta = json.loads(db.execute("SELECT value FROM metadata").fetchone()[0])
        if meta["owner_hash"] != owner or not CONTRACT.fullmatch(meta["contract_id"]):
            return None
        if meta["schema"] != SCHEMA or meta["capture_id"] != path.stem:
            raise ValueError("Invalid worker capture")
        bounds = []
        for order in ("ASC", "DESC"):
            row = db.execute(f"SELECT previous_hash,hash,payload FROM batches ORDER BY id {order} LIMIT 1").fetchone()
            if row is None:
                return None
            decoder = zlib.decompressobj()
            raw = decoder.decompress(row[2], 6*1024**2)
            if not decoder.eof or decoder.unused_data or sha256(row[0].encode()+raw).hexdigest() != row[1]:
                raise ValueError("Worker batch integrity failed")
            sample = json.loads(raw.splitlines()[0 if order == "ASC" else -1])
            if sample["capture_id"] != path.stem:
                raise ValueError("Worker capture mismatch")
            bounds.append(timestamp(sample["received_at"]).timestamp())
        if bounds[1] < bounds[0]:
            raise ValueError("Reversed worker capture")
        return bounds[0], bounds[1], meta["contract_id"], sha256(canonical(meta)).hexdigest()


def worker_facts(root, owner, start, end):
    with optional_cache(root, owner) as cache:
        return read_worker(root, owner, start, end, cache)


def read_worker(root, owner, start, end, cache):
    from . import topbot_replay_index as replay
    evidence = Path(os.environ.get("TOPSIGNAL_TOPBOT_EVIDENCE_DIR") or root / "topbot-worker-evidence-v1")
    folder = safe_path(evidence/owner, evidence)
    spans, errors, through = [], 0, None
    mirror = replay.mirror_status()
    checkpoint_root = Path(os.environ.get("TOPSIGNAL_REPLAY_CHECKPOINT_DIR") or root/replay.SCHEMA)
    for path in folder.glob("*.sqlite3"):
        if not CAPTURE.fullmatch(path.stem):
            continue
        try:
            safe_path(path, evidence)
            version = file_version(path)
            identity = json.dumps(["worker-bounds-v1", str(path), version])
            key = f"worker/{path.stem}"
            bounds = cached_fact(cache, key, identity)
            if bounds is None:
                bounds = capture_bounds(path, version, owner)
                if bounds is not None and file_version(path) == version:
                    save_fact(cache, key, identity, bounds)
            if bounds is None:
                continue
            first, last, contract, meta_hash = bounds
            if last < start or first >= end:
                continue
            stream = f"{contract}/{path.stem}"
            spans.append([int(first), int(last)+1, stream, UNVERIFIED])
            through = max(through or 0, min(int(last)+1, end))
            check = safe_path(checkpoint_root/owner/path.name, checkpoint_root)
            if not mirror["available"] or not check.is_file():
                continue
            with closing(sqlite_read(check)) as ix, closing(sqlite_read(path)) as source:
                binding = dict(ix.execute("SELECT key,value FROM meta"))
                if binding != {"schema": replay.SCHEMA, "capture_id": path.stem, "meta_sha256": meta_hash,
                               "reader_fingerprint": mirror["fingerprint"]}:
                    continue
                previous = None
                prior_damaged = False
                for batch, final, a, b, holes, unready, silence, digest, damaged in ix.execute(
                    "SELECT s.first_batch,s.last_batch,s.first_at,s.last_at,s.index_holes,s.not_ready_events,"
                    "s.max_gap_seconds,c.batch_hash,c.damaged FROM segments s JOIN checkpoints c ON c.batch_id=s.last_batch "
                    "ORDER BY s.first_batch"
                ):
                    begin, finish = timestamp(a).timestamp(), timestamp(b).timestamp()
                    started_damaged, prior_damaged = prior_damaged, bool(damaged)
                    if finish < start or begin >= end:
                        previous = None
                        continue
                    anchor = source.execute("SELECT hash FROM batches WHERE id=?", (final,)).fetchone()
                    if not anchor or anchor[0] != digest:
                        raise ValueError("Worker checkpoint anchor mismatch")
                    state = "hole" if holes or damaged or started_damaged else "worker_quality" if unready or silence >= 1 else GOOD
                    left = math.ceil(begin)
                    if state == GOOD and previous and previous[0]+1 == batch and previous[1] == GOOD and 0 <= begin-previous[2] < 1:
                        left = math.floor(previous[2])
                    # Require complete seconds of checked inputs on both sides of each decision.
                    spans.append([left, math.floor(finish), stream, state])
                    previous = final, state, finish
        except ERRORS:
            errors += 1
    return spans, errors, through


def partition(ranges, periods, missing):
    events = defaultdict(list)
    for start, end, stream, reason in ranges:
        if end > start:
            events[start].append(((stream, reason), 1))
            events[end].append(((stream, reason), -1))
    for a, b in periods:
        events[a].append((("", "open"), 1))
        events[b].append((("", "open"), -1))
    active, out, last = Counter(), [], None
    for at, changes in sorted(events.items()):
        if last is not None and at > last and active.get(("", "open")):
            items = [(s, r) for s, r in active if r != "open"]
            streams = {s for s, _ in items if s}
            issues = sorted({r for _, r in items if r not in (GOOD, UNVERIFIED)})
            states = {r for _, r in items}
            reason = (issues[0] if issues else "overlap" if len(streams)>1 else GOOD if GOOD in states
                      else UNVERIFIED if UNVERIFIED in states else missing)
            append_span(out, last, at, next(iter(streams)) if len(streams)==1 else "", reason)
        for key, delta in changes:
            active[key] += delta
            if active[key] == 0:
                del active[key]
        last = at
    return out


def build_day(root, owner, day, now=None):
    if not re.fullmatch(r"[a-f0-9]{64}", owner):
        raise ValueError("Invalid coverage scope")
    root, day = Path(root), date.fromisoformat(day)
    now = now or datetime.now(timezone.utc)
    base = schedule(day)
    cutoff = int(now.timestamp())
    periods = [[a,min(b,cutoff)] for a,b in base if a<cutoff]
    result = dict(day=day.isoformat(), as_of=now.isoformat(), scheduled=sum(b-a for a,b in base),
                  elapsed=sum(b-a for a,b in periods), periods=periods,
                  session_start=base[0][0] if base else None, session_end=base[-1][1] if base else None,
                  complete=bool(base and cutoff>=base[-1][1]))
    for name, reader in (("market", market_facts), ("worker", worker_facts)):
        try:
            spans, errors, through = reader(root, owner, periods[0][0], periods[-1][1]) if periods else ([], 0, None)
        except ERRORS:
            spans, errors, through = [], 1, None
        if name == "market" and periods and periods[-1][1] == cutoff and not result["complete"]:
            # The independent writer normally seals every minute. Older silence is a visible gap.
            spans.append([max(through or 0, cutoff - 90), cutoff, "", "pending"])
        result[name] = dict(spans=partition(spans, periods, "unknown" if errors else "absent"), errors=errors, through=through)
    return result


def build_snapshot(root, owner, day):
    facts = build_day(root, owner, day)
    facts["finished_at"] = datetime.now(timezone.utc).isoformat()
    with optional_cache(Path(root), owner) as index:
        save_fact(index, "day/" + day, CACHE_VERSION, facts)
    return facts


def saved_snapshot(root, owner, day):
    root = Path(root)
    try:
        path = safe_path(root / "mnq-coverage-v1" / owner / "segments.sqlite3", root)
        if path.is_file():
            with closing(sqlite_read(path)) as db:
                fact = cached_fact(db, "day/" + day, CACHE_VERSION)
                if fact and fact["day"] == day:
                    return fact
    except ERRORS:
        pass
    return None
