"""Immutable, owner-scoped options revisions and receipt-time MNQ marks on the cache drive."""
import asyncio
from collections import OrderedDict
from datetime import datetime, timezone
from threading import Lock
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
from time import time
import zlib

from .nasdaq_gex_import import CHART, timestamp
from .nasdaq_gex_model import ASSUMPTION, MAX_AGE, MODEL, QUOTE_MAX_AGE, UNIT, levels
from .probabilistic_shadow import cache_root
from .trading_day import trading_day_date

MAX_DB = 1024**3
FREE_FLOOR = 10 * 1024**3
MARK_TTL = 90
logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
 id TEXT PRIMARY KEY, trade_date TEXT NOT NULL, source TEXT NOT NULL, stage TEXT NOT NULL,
 kind TEXT NOT NULL, published REAL, received REAL NOT NULL, model TEXT NOT NULL,
 chain BLOB NOT NULL, original BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS by_day ON snapshots(trade_date DESC, received DESC);
CREATE TABLE IF NOT EXISTS proofs (
 id TEXT PRIMARY KEY REFERENCES snapshots(id), available REAL NOT NULL, reference TEXT NOT NULL,
 receipt BLOB NOT NULL, evidence BLOB NOT NULL, recorded REAL NOT NULL);
CREATE TABLE IF NOT EXISTS marks (
 contract TEXT NOT NULL, received REAL NOT NULL, market_at REAL NOT NULL, price REAL NOT NULL,
 capture TEXT NOT NULL, event_index INTEGER NOT NULL,
 PRIMARY KEY(contract,received), UNIQUE(capture,event_index));
"""


def store_path(owner_hash, root=None):
    if not re.fullmatch("[a-f0-9]{64}", owner_hash):
        raise ValueError("Invalid owner scope")
    return (root or cache_root()) / "nasdaq-gex-v1" / owner_hash / "snapshots.sqlite3"


@contextmanager
def writer(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(path.parent).free < FREE_FLOOR:
        raise ValueError("GEX storage paused at the 10 GiB free-space floor")
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        page = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={MAX_DB//page}")
        db.execute("PRAGMA foreign_keys=ON")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='snapshots'").fetchone():
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("BEGIN IMMEDIATE;\n"+SCHEMA+"\nCOMMIT;")
        db.execute("BEGIN IMMEDIATE")
        yield db


def reader(path):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def preview(path, chain):
    existing, revisions = False, []
    if path.exists():
        with closing(reader(path)) as db:
            existing = bool(db.execute("SELECT 1 FROM snapshots WHERE id=?", (chain["id"],)).fetchone())
            revisions = [dict(r) for r in db.execute(
                "SELECT id,stage,published,received FROM snapshots WHERE source=? AND trade_date=? AND kind=? "
                "ORDER BY received DESC LIMIT 12", (chain["source"], chain["trade_date"], chain["kind"]))]
    return {**{k:v for k,v in chain.items() if k not in {"rows"}}, "rows":len(chain["rows"]),
            "sample":chain["rows"][:3], "existing":existing, "revisions":revisions}


def latest_daily(db):
    return db.execute("SELECT id, trade_date, source FROM snapshots WHERE kind='daily' "
                      "ORDER BY trade_date DESC, CASE stage WHEN 'final' THEN 2 WHEN 'preliminary' THEN 1 "
                      "ELSE 0 END DESC, coalesce(published, received) DESC, received DESC, id DESC LIMIT 1").fetchone()


def save(path, chain, raw, *, clock=time, previous_daily=None):
    blob = zlib.compress(json.dumps(chain, separators=(",", ":"), allow_nan=False).encode(), 3)
    with writer(path) as db:
        old = db.execute("SELECT received FROM snapshots WHERE id=?", (chain["id"],)).fetchone()
        if old:
            return dict(id=chain["id"], duplicate=True, received=old[0])
        if previous_daily is not None:
            # A manual import may have won while the daily export was downloading.
            latest = latest_daily(db)
            if (not latest or latest[0] != previous_daily or chain["kind"] != "daily"
                    or chain["trade_date"] <= latest[1]):
                raise ValueError("Daily revision changed or is not newer")
        count = db.execute("SELECT count(*) FROM snapshots WHERE trade_date=? AND kind=?",
                           (chain["trade_date"], chain["kind"])).fetchone()[0]
        if count >= (1440 if chain["kind"] == "quotes" else 24):
            raise ValueError("Daily revision limit reached")
        stored = clock()
        db.execute("INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (chain["id"], chain["trade_date"], chain["source"], chain["stage"], chain["kind"],
                    chain["published"], stored, chain["model"], blob, zlib.compress(raw, 3)))
    return dict(id=chain["id"], duplicate=False, received=stored)


def attest(path, receipt, evidence, *, clock=time):
    """Host operator imports a reviewed, revision-specific external publication receipt."""
    if not 0 < len(receipt) <= 16384:
        raise ValueError("Availability receipt must be at most 16 KiB")
    p = json.loads(receipt)
    if (not 0 < len(evidence) <= 2 * 1024**2
            or sha256(evidence).hexdigest() != p.get("evidence_sha256")):
        raise ValueError("Attach the reviewed source evidence matching its SHA-256 (up to 2 MiB)")
    available = timestamp(p["available_at"])
    reference = p["reference"].strip()
    if not 1 <= len(reference) <= 500 or p.get("schema") != "nq-publication-receipt-v1":
        raise ValueError("Expected a revision-specific availability receipt with an evidence reference")
    with writer(path) as db:
        row = db.execute("SELECT chain,received FROM snapshots WHERE id=?", (p["id"],)).fetchone()
        if not row:
            raise ValueError("Import this exact options revision first")
        chain = json.loads(zlib.decompress(row[0]))
        inputs = [t for r in chain["rows"] for t in (r["vol_at"], r["oi_at"]) if t]
        earliest = max([chain["published"] or 0, *inputs, *(v[1] for v in chain["forwards"].values()),
                        *(v[1] for v in chain.get("micro_forwards", {}).values())])
        if (p["raw_sha256"] != chain["raw_sha256"] or p["source"] != chain["source"]
                or not earliest <= available <= min(row[1], clock())):
            raise ValueError("Receipt does not match the source bytes, revision, or input chronology")
        prior = db.execute("SELECT receipt FROM proofs WHERE id=?", (p["id"],)).fetchone()
        if prior and prior[0] != receipt:
            raise ValueError("A different availability receipt already exists for this revision")
        db.execute("INSERT OR IGNORE INTO proofs VALUES (?,?,?,?,?,?)",
                   (p["id"], available, reference, receipt, evidence, clock()))


def _revision(db, kind, cutoff, reconstruct=False, *, with_chain=True):
    # Only a reviewed original-availability receipt can admit a late import.
    return db.execute("""
        SELECT s.id,CASE WHEN ? THEN s.chain END AS chain,s.kind,s.received,s.published,p.reference,p.available
        FROM snapshots s LEFT JOIN proofs p USING(id)
        WHERE s.kind=? AND (s.received<=? OR (? AND p.available<=?))
        AND (s.published IS NULL OR s.published<=?)
        ORDER BY s.trade_date DESC,
        CASE WHEN s.kind='daily' THEN CASE s.stage WHEN 'final' THEN 2
            WHEN 'preliminary' THEN 1 ELSE 0 END ELSE 0 END DESC,
        coalesce(s.published,CASE WHEN ? THEN p.available END,s.received) DESC,
        s.received DESC,s.id DESC LIMIT 1""",
        (with_chain, kind, cutoff, reconstruct, cutoff, cutoff, reconstruct)).fetchone()


def _mark(db, contract, cutoff):
    return db.execute("SELECT * FROM marks WHERE contract=? AND received<=? AND market_at>=? "
                      "ORDER BY received DESC LIMIT 1", (contract, cutoff, cutoff-MARK_TTL)).fetchone()


class DailyWalls:
    """One owner, one replay or study. Only the last decoded revision stays in memory."""

    def __init__(self, path):
        self.path = path
        self.chain = None

    def at(self, contract, cutoff):
        match = CHART.fullmatch(contract)
        if not match or not self.path.is_file():
            return None
        with closing(reader(self.path)) as db:
            row = _revision(db, "daily", cutoff, with_chain=False)
            if not row or cutoff-row["received"] > MAX_AGE:
                return None
            mark = _mark(db, contract, cutoff)
            if not mark or not cutoff-MARK_TTL <= mark["market_at"] <= mark["received"] <= cutoff:
                return None
            if not self.chain or self.chain["id"] != row["id"]:
                raw = db.execute("SELECT chain FROM snapshots WHERE id=?", (row["id"],)).fetchone()
                chain = json.loads(zlib.decompress(raw[0]))
                if chain["id"] != row["id"] or chain["kind"] != "daily":
                    raise ValueError("Native daily revision mismatch")
                self.chain = chain
        delivery = "NQ"+match[1]
        reference = self.chain.get("micro_forwards", {}).get(delivery) or self.chain["forwards"].get(delivery)
        if not reference or not cutoff-MAX_AGE <= reference[1] <= mark["market_at"]:
            return None
        result = levels(self.chain, delivery, cutoff, "today", mark, primary_only=True)
        if result:
            return dict(result, trade_date=self.chain["trade_date"], received=row["received"],
                        mark_at=mark["received"], mark_age=round(cutoff-mark["market_at"], 3))

    def optional(self, contract, cutoff):
        # A missing or unreadable optional archive cannot suppress an existing replay.
        try:
            return self.at(contract, cutoff)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, ArithmeticError, zlib.error):
            return None


_validity = OrderedDict()
_validity_lock = Lock()


def _terminal_until(chain, now):
    # A contract may expire or cross an input-age limit without a new revision.
    age = QUOTE_MAX_AGE if chain["kind"] == "quotes" else MAX_AGE
    end = now+120
    for row in chain["rows"]:
        for value, offset in ((row["expiry"],0), (row["oi_at"],MAX_AGE), (row["vol_at"],age)):
            if value is not None and now <= value+offset < end:
                end = value+offset
    for key in ("forwards", "micro_forwards"):
        for _, stamp, *_ in chain.get(key, {}).values():
            if now <= stamp+age < end:
                end = stamp+age
    return end


def snapshot(path, contract, cutoff, scope="all", mode="auto", reconstruct=False, inspect_price=None, *,
             terminal=False, detail=True, known=None):
    match = CHART.fullmatch(contract)
    if not match or (not terminal and scope not in {"all","today"}) or mode not in {"auto","daily","intraday","live"}:
        raise ValueError("Select a dated MNQ delivery, expiry scope and pricing mode")
    empty = dict(as_of=cutoff, contract=contract, mode="unavailable", source=None, major=[], flips=[],
                 model=MODEL, unit=UNIT, assumption=ASSUMPTION)
    row = mark = None
    if path.exists():
        with closing(reader(path)) as db:
            if mode in {"auto","live"}:
                candidate = _revision(db, "quotes", cutoff, reconstruct, with_chain=not terminal)
                if candidate and 0 <= cutoff - (candidate["published"] or
                        (candidate["available"] if reconstruct else None) or candidate["received"]) <= QUOTE_MAX_AGE:
                    row = candidate
            if not row and mode != "live":
                row = _revision(db, "daily", cutoff, reconstruct, with_chain=not terminal)
            if row and mode in {"auto","intraday"} and row["kind"] != "quotes":
                mark = _mark(db, contract, cutoff)
            if terminal and row:
                session = trading_day_date(datetime.fromtimestamp(cutoff, timezone.utc))
                key = (str(path), contract, scope, mode, session, detail, reconstruct,
                       inspect_price, tuple(row), tuple(mark) if mark else None)
                if known:
                    with _validity_lock:
                        prior, start, end = _validity.get(known, (None, 0, 0))
                    if prior == key and start <= cutoff < end:
                        return dict(unchanged=True, publication=known, as_of=cutoff)
                raw = db.execute("SELECT chain FROM snapshots WHERE id=?", (row["id"],)).fetchone()[0]
    if row is None:
        reason = ("No fresh, entitled options quote revision at this time." if mode == "live" else
                  "No NQ option chain with verified availability at this time.")
        return dict(empty, reason=reason)
    chain = json.loads(zlib.decompress(raw if terminal else row["chain"]))
    daily_reference = chain.get("micro_forwards", {}).get("NQ"+match[1]) or chain["forwards"].get("NQ"+match[1])
    if mark and daily_reference and mark["market_at"] < daily_reference[1]:
        mark = None
    if mode == "intraday" and not mark:
        return dict(empty, source=chain["source"], reason="No fresh recorded MNQ mark at this time.")
    result = levels(chain, "NQ"+match[1], cutoff, scope, mark, inspect_price, terminal=terminal, detail=detail)
    pricing_mode = "live" if row["kind"] == "quotes" else "intraday" if mark else "daily"
    if pricing_mode == "live" and mode == "auto" and (not result["coverage"]["included"] or not daily_reference
                                                      or cutoff-daily_reference[1] > QUOTE_MAX_AGE):
        return snapshot(path, contract, cutoff, scope, "daily", reconstruct, inspect_price, terminal=terminal,
                        detail=detail, known=known)
    if terminal:
        end = _terminal_until(chain, cutoff)
        result["publication"] = sha256(repr((key, end)).encode()).hexdigest()
        with _validity_lock:
            _validity[result["publication"]] = key, cutoff, end
            if len(_validity) > 128:
                _validity.popitem(last=False)
    return dict(result, as_of=cutoff, contract=contract, mode=pricing_mode, source=chain["source"],
                id=chain["id"], raw_sha256=chain["raw_sha256"], trade_date=chain["trade_date"],
                stage=chain["stage"], received=row["received"], published=row["published"], proof=row["reference"],
                available=row["available"], reconstructed=row["received"]>cutoff, mark=dict(mark) if mark else None,
                mode_detail=("No fresh recorded MNQ mark. Showing the dated futures reference."
                             if mode=="auto" and pricing_mode=="daily" else None),
                time_precision="session date" if chain["vendor"] else "timestamp",
                valued_at=mark["received"] if mark else daily_reference[1] if daily_reference else None)


def collect_mark(status_path, root, *, clock=time):
    # Pair the protected recorder status with its public owner-scoped health receipt.
    health_path = root / "depth-recordings-v1/recording-health.json"
    if not health_path.exists() or not status_path.exists():
        return
    def receipt(path):
        with path.open("rb") as stream:
            data = stream.read(256*1024+1)
        if len(data)>256*1024:
            raise ValueError("Oversized recorder status")
        return json.loads(data)
    health = receipt(health_path)
    path = store_path(health["owner_hash"], root)
    if not path.exists():
        return
    status = receipt(status_path)
    at = clock()
    if (health.get("state") != "recording" or status.get("state") != "recording"
        or status.get("data_live") is not False or health.get("pid") != status.get("pid")
        or health.get("started_at") != status.get("started_at")
        or any(not 0 <= at-timestamp(r["at"]) <= 20 for r in (health,status))
        or not CHART.fullmatch(status.get("contract_id") or "")):
        return
    recording = status.get("recording") or {}
    sample = (recording.get("contract_totals") or {}).get("latest") or {}
    price = sample.get("last_trade_price")
    age = sample.get("trade_age_ms")
    if not isinstance(price, (int,float)) or not 0 < price < 1e7 or age is None or not 0 <= age <= 2000:
        return
    if sample.get("source_capture_id") != recording.get("run_id") or sample.get("quality_flags"):
        return
    market_at = timestamp(sample["received_at"]) - age / 1000
    if not 0 <= at-market_at <= 20:
        return
    with writer(path) as db:
        db.execute("INSERT OR IGNORE INTO marks VALUES (?,?,?,?,?,?)",
                   (status["contract_id"], at, market_at, price, sample["source_capture_id"], sample["source_index"]))


async def record_marks():
    raw = os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS")
    if not raw:
        return
    while True:
        try:
            await asyncio.to_thread(collect_mark, Path(raw), cache_root())
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            logger.warning("gex_mark_unavailable", extra={"error_type":type(exc).__name__})
        await asyncio.sleep(30)
