"""Point-in-time, local-only options context and out-of-band TopBot observation."""
import asyncio
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
import zlib

from .nasdaq_gex_import import timestamp
from .probabilistic_shadow import cache_root, scope_hash
from .qqq_levels import CONTRACT, READABLE_MODELS, TRADING_TZ, trading
from .qqq_health import status_json
from . import collection_wal
from .topbot_storage import journal

MAX_BYTES = 4 * 1024**3


def location(root, owner_hash):
    if not re.fullmatch("[a-f0-9]{64}", owner_hash):
        raise ValueError("Invalid owner")
    return root/"qqq-levels-v1"/owner_hash/"levels.sqlite3"


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.25)


def prepare(db, path):
    if shutil.disk_usage(path.parent).free < 10*1024**3:
        raise OSError("Capacity floor")
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        db.execute("PRAGMA journal_mode=WAL")
    collection_wal.configure(db)
    size = db.execute("PRAGMA page_size").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={MAX_BYTES//size}")
    db.execute("CREATE TABLE IF NOT EXISTS levels(available REAL PRIMARY KEY, payload BLOB NOT NULL)")


def record_availability(path, partition, calculated, published, committed, eligible):
    """Append observed upper bounds separately from the registered levels payload."""
    # A disabled archive has no evidence store. Never recreate a missing archive.
    if path is None:
        return
    path = Path(path)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=rw", uri=True, timeout=.8)) as db, db:
        prepare(db, path)
        db.execute("""CREATE TABLE IF NOT EXISTS availability_v2(
            partition TEXT, calculated REAL, published REAL NOT NULL, committed REAL NOT NULL,
            eligible REAL, PRIMARY KEY(partition, calculated)) WITHOUT ROWID""")
        db.execute("INSERT INTO availability_v2 VALUES(?,?,?,?,?)",
                   (partition, calculated, published, committed, eligible))


def context(db, contract, cutoff, *, consumer="registered"):
    """Automatic scope, newest publication only. Never fall through a roll or a missing filter."""
    wanted = CONTRACT.fullmatch(contract)
    if not wanted or not trading(cutoff):
        return None
    row = db.execute("SELECT available,payload FROM levels WHERE available<=? AND available>? "
                     "ORDER BY available DESC LIMIT 1", (cutoff, cutoff-20)).fetchone()
    if not row:
        return None
    clocks = {}
    if consumer != "registered":
        if consumer not in {"display", "committed"}:
            raise ValueError("Unknown consumer")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='availability_v2'").fetchone():
            return None
        stamp = db.execute("SELECT published,committed,eligible FROM availability_v2 "
                           "WHERE partition='levels' AND calculated=?", (row[0],)).fetchone()
        if not stamp or not row[0] <= stamp[0] <= cutoff:
            return None
        if consumer == "committed" and (stamp[2] is None or not stamp[0] <= stamp[1] <= stamp[2] <= cutoff):
            return None
        clocks = dict(calculated=row[0], published=stamp[0], consumer=consumer,
                      eligible=stamp[0] if consumer == "display" else stamp[2])
        if consumer == "committed":
            clocks["committed"] = stamp[1]
    data = json.loads(zlib.decompress(row[1]))
    source = CONTRACT.fullmatch(data["contract"])
    scope = "today" if data["has_today"] else "nearest"
    result = data["scopes"].get(scope)
    if (not result or not source or source[1] != wanted[1] or data["available"] != row[0]
            or data["model"] not in READABLE_MODELS
            or not data["valued"] <= row[0] <= cutoff
            or not all(data["valued"] >= clock > cutoff-20 for clock in (data["qqq_at"], data["future_at"]))
            or not data["valued"] >= result["oldest"] > cutoff-30):
        return None
    if scope == "today" and result["expirations"] != [datetime.fromtimestamp(cutoff, TRADING_TZ).date().isoformat()]:
        return None
    return dict(**clocks, available=clocks.get("eligible", row[0]), contract=data["contract"], model=data["model"], scope=scope,
                future=data["future"], future_at=data["future_at"], expiration=result["expirations"][0],
                walls=[w for w in result["walls"] if w["rank"] == 1], flip=result["flip"],
                net=result["net"], regime=result.get("regime"), confidence=result.get("confidence"),
                flow_gamma=(result.get("flow") or {}).get("signed_gamma"))


def lookup(owner, contract, at, *, consumer="display"):
    """Optional enrichments can never suppress an existing trade review or replay."""
    try:
        path = location(cache_root(), scope_hash(str(owner)))
        if path.is_file():
            with closing(readonly(path)) as db:
                return context(db, contract, at, consumer=consumer)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, zlib.error):
        pass
    return None


def audit_start(db, earliest):
    # Seek by receipt on initial installation only. Subsequent reads use sequence.
    lo, hi = 1, db.execute("SELECT coalesce(max(seq),0)+1 FROM events").fetchone()[0]
    while lo < hi:
        mid = (lo+hi)//2
        row = db.execute("SELECT at FROM events WHERE seq>=? ORDER BY seq LIMIT 1", (mid,)).fetchone()
        if row and timestamp(row[0]) < earliest:
            lo = mid+1
        else:
            hi = mid
    return max(0, lo-2)


def audit_event(kind, payload):
    event = json.loads(payload)
    if kind == "evaluation_result" and event.get("action") in ("BUY", "SELL"):
        # Prefer the actual check time, never the later audit/commit time.
        clock = (event.get("depth") or {}).get("checked_at") or (event.get("timing") or {}).get("evaluation_started_at")
        return ("signal", event["contract_id"], clock, event["action"], event.get("price"),
                event.get("order_attempt_id"), None)
    if kind == "entry_fill_verified":
        return ("entry", event["contract_id"], event.get("fill_at"), event.get("side"), event.get("price"),
                event.get("entry_id"), None)
    if kind == "exit_fill_verified":
        return ("exit", event["contract_id"], event.get("exit_at"), None, event.get("exit_price"),
                event.get("entry_id"), event.get("net_pnl_usd"))


def batch(path, source, cursor, earliest, owner):
    rows = []
    with closing(readonly(path)) as db:
        if source == "audit":
            if cursor is None:
                cursor = audit_start(db, earliest)
            raw = db.execute("""SELECT seq,account,kind,at,CASE WHEN kind IN
                ('evaluation_result','entry_fill_verified','exit_fill_verified') THEN payload END
                FROM events WHERE seq>? ORDER BY seq LIMIT 512""", (cursor,)).fetchall()
            for seq, account, kind, receipt, payload in raw:
                if payload:
                    event = audit_event(kind, payload)
                    if event:
                        label, contract, clock, side, price, entry, pnl = event
                        try:
                            at = timestamp(clock)
                        except (ValueError, TypeError):
                            at = None
                        if at is not None and at > timestamp(receipt):
                            at = None
                        rows.append((seq, account, label, contract, at, side, price, entry, pnl))
        elif source == "blocked":
            raw = db.execute("""SELECT id,owner,account,contract,at,side FROM signals
                                WHERE id>? ORDER BY id LIMIT 512""", (cursor or 0,)).fetchall()
            for seq, user, account, contract, clock, side in raw:
                if scope_hash(user) == owner and timestamp(clock) >= earliest:
                    rows.append((seq, account, "blocked", contract, timestamp(clock), side, None, None, None))
        else:
            if cursor is None:
                # Interleaved worker/independent capture IDs are not time ordered.
                # Seek once using the compact covering index, then tail by ID.
                db.execute("BEGIN")
                first = db.execute("SELECT min(id) FROM anchors INDEXED BY signals "
                                   "WHERE side!=0 AND at>=?", (earliest,)).fetchone()[0]
                cursor = first-1 if first else db.execute("SELECT coalesce(max(id),0) FROM anchors").fetchone()[0]
            raw = db.execute("""SELECT id,source,contract,at,side FROM anchors
                                WHERE id>? ORDER BY id LIMIT 1024""", (cursor or 0,)).fetchall()
            for seq, label, contract, at, side in raw:
                if side and label in ("Worker", "Independent") and at >= earliest:
                    rows.append((seq, int(path.parent.name), label, contract, at,
                                 "bid-heavy" if side == -1 else "ask-heavy", None, None, None))
    return rows, raw[-1][0] if raw else cursor


def observe(root, owner, now):
    """Link immutable snapshots, keeping a distinct missing value at every unsupported event."""
    path = location(root, owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    sources = {"audit": journal(root, owner)[0], "blocked": root/"blocked-trades-v1/sessions.sqlite3"}
    for file in (root/"imbalance-study-v1"/owner).glob("*/study.sqlite3"):
        if file.parent.name.isdecimal():
            sources["dom-"+file.parent.name] = file
    failed = False
    with closing(sqlite3.connect(path, timeout=.5)) as db:
        prepare(db, path)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS observations(
                source TEXT, seq INTEGER, account INTEGER, kind TEXT, contract TEXT, at REAL,
                side TEXT, price REAL, entry_id INTEGER, pnl REAL, available REAL, recorded REAL NOT NULL,
                PRIMARY KEY(source,seq));
            CREATE INDEX IF NOT EXISTS observation_time ON observations(account,at);
            CREATE TABLE IF NOT EXISTS observation_progress(source TEXT PRIMARY KEY, seq INTEGER);
        """)
        first = db.execute("SELECT min(available) FROM levels").fetchone()[0] or now
        earliest = datetime.fromtimestamp(first, TRADING_TZ).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
        for source, file in sources.items():
            try:
                if not file.is_file():
                    continue
                row = db.execute("SELECT seq FROM observation_progress WHERE source=?", (source,)).fetchone()
                cursor = row[0] if row else None
                events, end = batch(file, source, cursor, earliest, owner)
                if cursor == end:
                    continue
                linked = []
                for event in events:
                    _, _, _, contract, at, *_ = event
                    if at is not None and at > now-2:
                        # A publication can still be committing. Revisit this sequence on the next pass.
                        end = event[0]-1
                        break
                    view = context(db, contract, at) if at is not None else None
                    linked.append((source, *event, view["available"] if view else None, now))
                with db:
                    db.executemany("INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", linked)
                    db.execute("INSERT OR REPLACE INTO observation_progress VALUES (?,?)", (source, end))
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, zlib.error):
                failed = True
    return not failed


async def observer(collector):
    if not Path(os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS", "")).is_absolute():
        return
    root = cache_root()
    while True:
        try:
            def record():
                health = status_json(root/"depth-recordings-v1/recording-health.json")
                return observe(root, health["owner_hash"], time.time())
            collector.observation_warning = not await asyncio.to_thread(record)
        except Exception:
            collector.observation_warning = True
        await asyncio.sleep(10)
