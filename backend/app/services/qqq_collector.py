"""One production API lifespan task, independent of bot, accounts and browsers."""
import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import date, datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
import zlib

from cryptography.fernet import Fernet

from ..bot_diagnostics import event as diagnostic
from .nasdaq_gex_import import timestamp
from .probabilistic_shadow import cache_root
from .collection_diagnostics import diagnostics
from .collection_wal import CollectionCheckpoints
from .public_qqq import SPACING, ChainBatch, FeedError, PublicQQQ
from .qqq_health import RELEASE, health, row_health, status_json
from .qqq_intelligence import Intelligence
from .qqq_history import location, prepare, record_availability
from .webull_qqq import Comparison
from . import qqq_chain
from .webull_tape import owner_hash
from .qqq_levels import (
    Basis, CONTRACT, READABLE_MODELS, MODEL, Quote, TRADING_TZ, calculate, expirations,
    number, opening_delay, session, trading, wall_window,
)

INTERVAL = 10
logger = logging.getLogger(__name__)


def pair_schedule(age, count):
    """Meet the five-second recorder near the final paced chain request."""
    # Windows timer rounding and the last chain response add a small tail.
    target = min(5.25, count*SPACING+.25)
    earliest = max(.1, target-2.5)
    delay = earliest + (.55-age-earliest) % 5
    # A fixed 10 s period drifts against the recorder clock. Nudge only the
    # next successful sweep, leaving pacing, backoff and freshness gates intact.
    return delay, max(-.5, min(.5, delay-target))


class PairUnavailable(Exception):
    def __init__(self, phase="unknown"):
        super().__init__()
        self.phase = phase


class CoverageUnavailable(FeedError):
    """A valuation miss does not imply a transport outage."""


def publication_time(state, valued):
    """Check the exact timestamp going into the archive, including single-date sweeps."""
    available = time.time()
    window = wall_window(valued)
    if (not window or not window[0] <= available < window[1]
            or datetime.fromtimestamp(valued, TRADING_TZ).date() != state.day):
        raise PairUnavailable("session_boundary")
    if available < valued:
        raise PairUnavailable("clock")
    return available


def credential(status):
    # Provisioned separately under the protected runtime ACL. The encrypted
    # binding prevents routing one person's market data to another recorder.
    path = status.parent.parent / "public-qqq.fernet"
    cipher = Fernet(os.environ["CREDENTIALS_ENCRYPTION_KEY"].encode("ascii"))
    config = json.loads(cipher.decrypt(path.read_bytes()))
    if (config["purpose"] != "public-qqq-v1" or not re.fullmatch("[a-f0-9]{64}", config["owner"])
            or not isinstance(config["secret"], str) or not config["secret"].strip()):
        raise ValueError("Invalid Public configuration")
    return config["owner"], config["secret"]


def recorder(status, root, owner, at=None, *, include_book=False, observation=None):
    h = status_json(root/"depth-recordings-v1/recording-health.json")
    s = status_json(status)
    if at is None:
        at = time.time()
    contract = s["contract_id"]
    recording = s["recording"]
    sample = recording["contract_totals"]["latest"]
    if (h["owner_hash"] != owner or s["data_live"] is not False
            or not CONTRACT.fullmatch(contract) or ".MNQ." not in contract
            or not s["pid"] or s["pid"] != h["pid"] or s["started_at"] != h["started_at"]
            or not recording["run_id"] or sample["source_capture_id"] != recording["run_id"]):
        raise ValueError("Recorder unavailable")
    # Use only the two already-read, owner-checked files. Optional counters and
    # frame clocks describe the transport, never the validity of a book.
    if observation is not None:
        for name in ("reconnects", "errors"):
            value = s.get(name)
            if type(value) is int and 0 <= value < 2**63:
                observation[name] = value
        for name, value in (("frame_age_ms", s.get("last_frame_at")),
                            ("book_age_ms", sample.get("received_at"))):
            try:
                observation[name] = round(1000*(at-timestamp(value)))
            except (TypeError, ValueError, ArithmeticError, OSError):
                pass
    # A reconnect keeps the recorder PID and capture. The two files are
    # replaced separately and can briefly describe different connections.
    if any(r["state"] in {"reconnecting", "subscribing"} for r in (s, h)):
        raise RecorderDelay("recorder_reconnect")
    published, checked = timestamp(s["at"]), timestamp(h["at"])
    if (s["state"] != "recording" or h["state"] != "recording"
            or not 0 <= at-published <= 8 or not 0 <= at-checked <= 8):
        raise RecorderDelay("recorder_publication")
    try:
        connected = timestamp(s["connection_started_at"])
        verified = timestamp(h["connection_started_at"])
    except (KeyError, ValueError, TypeError):
        raise RecorderDelay("recorder_reconnect") from None
    received = timestamp(sample["received_at"])
    if connected != verified or connected > min(checked, received):
        raise RecorderDelay("recorder_reconnect")
    if sample["quality_flags"]:
        raise RecorderDelay("recorder_quality")
    bid, ask = number(sample["best_bid"], 1e7), number(sample["best_ask"], 1e7)
    try:
        ages = [number(sample["provider_age_ms"][side], 2000, zero=True) for side in ("bid", "ask")]
    except ValueError:
        raise RecorderDelay("recorder_provider_age") from None
    if not 0 < ask-bid <= 2:
        raise RecorderDelay("recorder_spread")
    if received > published or not 0 <= at-received <= 7:
        raise RecorderDelay("recorder_sample")
    quote = Quote((bid+ask)/2, received-max(ages)/1000, received, published)
    if include_book:
        return contract, quote, bid, ask
    return contract, quote


class RecorderDelay(ValueError):
    """Controlled labels only. Never pass file or provider errors into diagnostics."""


def build(days, chains, spot, contract, future, ratio, at, intelligence=None, *, partition=None):
    if not trading(at):
        raise ValueError("Session ended")
    scopes = expirations(days, at)
    if intelligence is None:
        intelligence = Intelligence()
    intelligence.begin(contract, at, scopes)
    by_dates, results = {}, {}
    for scope, dates in scopes.items():
        if partition and (scope in ("today", "nearest")) != (partition == "front"):
            continue
        if not dates or any(day not in chains for day in dates):
            continue
        key = tuple(dates)
        if key not in by_dates:
            try:
                by_dates[key] = calculate(chains, dates, spot.price, ratio, at, intelligence)
            except ValueError:
                continue
        results[scope] = by_dates[key]
    if not results:
        raise CoverageUnavailable("No fresh two-sided QQQ coverage")
    premarket = at < session(datetime.fromtimestamp(at, TRADING_TZ).date())[0]
    return dict(model=MODEL, premarket=premarket, contract=contract, qqq=spot.price, qqq_at=spot.at,
                future=future.price, future_at=future.at, ratio=ratio, valued=at,
                qqq_received=spot.received, future_received=future.received, recorder_at=future.published,
                available_expirations=len(scopes["all"]), received_expirations=len(chains),
                has_today=bool(scopes["today"]),
                scopes=results)


def archive(path, snapshot):
    # No contracts, quotes history, identities or API payloads. Compact derived
    # levels include the two input midpoints and clocks for point-in-time research.
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = zlib.compress(json.dumps(snapshot, separators=(",", ":"), allow_nan=False).encode())
    try:
        _insert(path, snapshot, payload)
    except sqlite3.OperationalError as exc:
        # A transient lock can outlive the first busy timeout. Retry only this
        # publication, using the original clock and a new transaction.
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        time.sleep(.05)
        _insert(path, snapshot, payload)


def _insert(path, snapshot, payload):
    with closing(sqlite3.connect(path, timeout=.8)) as db, db:
        prepare(db, path)
        # A late partial sweep must not erase the last successful close for
        # other filters. Only these four pointers change. History stays immutable.
        db.execute("CREATE TABLE IF NOT EXISTS latest(scope TEXT PRIMARY KEY, available REAL NOT NULL)")
        # A later broad calculation is not a new automatic-scope decision.
        # Keep it out of the existing levels index used by historical lookups,
        # event linking and fixed research. Never fall through a failed front.
        if snapshot.get("partition") == "wide":
            db.execute("CREATE TABLE IF NOT EXISTS wide_levels(available REAL PRIMARY KEY, payload BLOB NOT NULL)")
            db.execute("INSERT INTO wide_levels VALUES (?,?)", (snapshot["available"], payload))
        else:
            db.execute("INSERT INTO levels VALUES (?,?)", (snapshot["available"], payload))
        db.executemany("INSERT INTO latest VALUES (?,?) ON CONFLICT(scope) DO UPDATE "
                       "SET available=excluded.available WHERE excluded.available>latest.available",
                       [(key, snapshot["available"]) for key in snapshot["scopes"]])


def as_of(path, cutoff):
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        row = db.execute("SELECT payload FROM levels WHERE available<=? ORDER BY available DESC LIMIT 1",
                         (cutoff,)).fetchone()
    if row:
        data = json.loads(zlib.decompress(row[0]))
        if data["model"] in READABLE_MODELS:
            return data
    return None


def hold_archives(paths):
    """Avoid a last-handle WAL checkpoint on every sweep. No read transaction."""
    handles = []
    for path in paths:
        try:
            db = sqlite3.connect(path.resolve().as_uri()+"?mode=rw", uri=True, timeout=.25,
                                 check_same_thread=False)
        except (OSError, sqlite3.Error):
            continue
        try:
            if db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                handles.append(db)
                continue
        except sqlite3.Error:
            pass
        db.close()
    return handles


def last_observations(path, cutoff):
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        tables = ["levels"]
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wide_levels'").fetchone():
            tables.append("wide_levels")
        snapshots = []
        for table in tables:
            rows = db.execute(f"SELECT payload FROM {table} WHERE available IN (SELECT available FROM latest) "
                              "AND available<=?", (cutoff,))
            snapshots.extend(json.loads(zlib.decompress(row[0])) for row in rows)
    return sorted((s for s in snapshots if s["model"] in READABLE_MODELS), key=lambda s: s["available"])


class Collector:
    def __init__(self):
        self.owner = None
        self.public_client = None
        self.spy_study = None
        self.latest = {}
        self.committed = None
        self.archiving = None
        self.problem = "QQQ feeds unavailable"
        self.public_retry = 0.
        self.next_public_cycle = 0.
        self.spot_source = "public"
        self.chain_warning = False
        self.storage_warning = False
        self.archive_failures = 0
        self.basis = Basis()
        self.intelligence = Intelligence()
        self.published_leaders = {}
        self.phase_adjustment = 0.
        self.comparison = Comparison()
        self.attempts = self.complete = 0
        self.observation_warning = False
        self.delivery = None
        self.fresh_scopes = set()
        # One immutable publication for read-only strike inspection. Never archived.
        self.display_chain = None
        self.display_front = None
        self.wide_intelligence = Intelligence()
        self.wide_task = None
        self.wide_problem = None
        self.wide_storage_warning = False
        self.public_writes = set()

    def publish(self, data, chains=None):
        partition = data.get("partition")
        if self.delivery != data["contract"]:
            self.latest.clear()
            self.fresh_scopes.clear()
            self.display_chain = self.display_front = None
            self.published_leaders.clear()
        self.delivery = data["contract"]
        if partition != "wide":
            self.problem = None
            self.fresh_scopes.difference_update({"today", "nearest"})
        if partition != "front":
            self.wide_problem = None
            self.fresh_scopes.difference_update({"week", "all"})
        self.fresh_scopes.update(data["scopes"])
        # The next build replaces entries on a pool thread. Keep the immutable
        # lists for this publication until the next one is ready for display.
        analysis = self.wide_intelligence if partition == "wide" else self.intelligence
        display = (data, chains, analysis.prior.copy()) if chains else None
        if partition != "front":
            self.display_chain = display
        if partition != "wide":
            self.display_front = display
        for key, result in data["scopes"].items():
            if "flow" in result:
                dates = tuple(date.fromisoformat(day) for day in result["expirations"])
                self.published_leaders[key] = analysis.leaders.get(dates, (None, []))
            self.latest[key] = data
        if not data["has_today"] and partition != "wide":
            self.latest.pop("today", None)

    def view(self, owner, contract, scope, now):
        empty = dict(status="unavailable", server_time=now, scope=scope, snapshot=None)
        if owner != self.owner:
            return dict(empty, reason="No QQQ feed for this user")
        if self.delivery and CONTRACT.fullmatch(self.delivery)[1] != CONTRACT.fullmatch(contract)[1]:
            return dict(empty, reason="Recorder is on "+self.delivery.split(".")[-1]+" delivery")
        empty["health"] = health.view()
        if scope == "auto":
            scope = "today" if "today" in self.latest else "nearest"
        data = self.latest.get(scope)
        broad = scope in ("week", "all") and (not data or data.get("partition") == "wide")
        reason = self.wide_problem if broad else self.problem
        if data is None:
            return dict(empty, reason=reason or "No coverage for this expiration filter")
        result = data["scopes"][scope]
        window = wall_window(data["valued"])
        if not window:
            return dict(empty, reason="Observation outside the QQQ collection window")
        close = window[1]
        expires = min(data["qqq_at"]+20, data["future_at"]+20, result["oldest"]+30, close)
        if not reason and scope not in self.fresh_scopes:
            reason = "Incomplete refresh for this expiration filter"
        if not trading(now):
            status, reason = "closed", None
        elif reason or now >= expires or data["available"] > now:
            status = "stale"
            reason = reason or "Waiting for a fresh, synchronized chain"
        else:
            status = "live"
        snapshot = {k: v for k, v in data.items() if k != "scopes"}
        if "flow" in result:
            clock, leaders = self.published_leaders.get(scope, (None, []))
            result = dict(result, flow=dict(result["flow"], leaders=leaders if clock == data["valued"] else []))
        return dict(scope=scope, status=status, reason=reason, server_time=now, expires=expires,
                    archive_failures=self.archive_failures,
                    observation_warning=self.observation_warning, attempts=self.attempts, complete=self.complete,
                    webull=dict(self.comparison.latest, attempts=self.comparison.attempts, responses=self.comparison.responses,
                                matches=self.comparison.success),
                    close=close, health=empty["health"],
                    storage_warning=self.storage_warning or self.chain_warning or self.wide_storage_warning,
                    snapshot={**snapshot, **result})

    async def paired(self, status, root, client, count):
        # Schedule near a recorder publication during the sweep. Account for
        # Public's second-resolution clock and a short queue at the pacer.
        def publication():
            return timestamp(status_json(status)["at"])
        if count == 0:
            return await self.read_pair(status, root, client)
        try:
            last = await asyncio.to_thread(publication)
            now = time.time()
            if not 0 <= now-last <= 8:
                raise PairUnavailable("recorder_publication")
            delay, self.phase_adjustment = pair_schedule(now-last, count)
            await asyncio.sleep(delay)
        except (ValueError, KeyError, OSError, TypeError):
            raise PairUnavailable("recorder") from None
        return await self.read_pair(status, root, client)

    async def read_pair(self, status, root, client):
        phase = "recorder"
        try:
            contract, future = await asyncio.to_thread(recorder, status, root, self.owner)
            phase = "midpoint"
            try:
                spot = await asyncio.to_thread(qqq_chain.midpoint, root, self.owner, time.time(), future.at)
                self.spot_source = "webull"
            except (sqlite3.Error, OSError, TypeError, ValueError):
                spot = None
            if spot is None or abs(spot.at-future.at) > 1.5:
                if not client or time.monotonic() < self.public_retry:
                    raise PairUnavailable(phase)
                spot = await client.spot()
                self.spot_source = "public"
            if self.delivery and self.delivery != contract:
                self.latest.clear()
                self.fresh_scopes.clear()
                self.display_front = self.display_chain = self.committed = None
            self.delivery = contract
            if abs(spot.at-future.at) > 1.5:
                raise PairUnavailable("synchronization")
            if not trading(spot.at) or not trading(future.at):
                raise PairUnavailable("session_boundary")
            return spot, contract, future
        except RecorderDelay as exc:
            raise PairUnavailable(str(exc)) from None
        except (ValueError, KeyError, OSError, TypeError):
            raise PairUnavailable(phase) from None

    async def archive_public(self, root, chains, received_ns):
        started = time.monotonic()
        try:
            extra = (chains.receipts,) if isinstance(chains, ChainBatch) else ()
            await asyncio.to_thread(qqq_chain.public_sweep, root, self.owner, chains, received_ns, *extra)
            self.chain_warning = False
        except Exception:
            self.chain_warning = True
            self.archive_failures += 1
        elapsed = time.monotonic()-started
        health.archive("public", elapsed, max(0, len(self.public_writes)-1), self.chain_warning)
        if elapsed >= 2:
            diagnostic(logger, "qqq_public_archive_slow", duration_ms=round(elapsed*1000))

    async def valuation_pair(self, status, root, pair):
        if isinstance(pair, BaseException):
            raise pair
        spot, contract, future = pair
        at = time.time()
        if not trading(at):
            raise PairUnavailable("session_boundary")
        if at-min(spot.at, future.at) > 7:
            # A slow chain can outlive the scheduled pair. Read both clocks
            # again locally, without another Public request or a delivery change.
            spot, delivery, future = await self.read_pair(status, root, None)
            if contract != delivery:
                raise PairUnavailable("delivery")
            at = time.time()
            if not trading(at):
                raise PairUnavailable("session_boundary")
            if at-min(spot.at, future.at) > 7:
                raise PairUnavailable("expired_during_sweep")
            health.recoveries["expired_during_sweep"] += 1
        try:
            # Only the pair used for valuation contributes to the median.
            ratio = self.basis.update(contract, spot, future, at)
        except ValueError:
            raise PairUnavailable("basis") from None
        return spot, contract, future, ratio, at

    async def synchronized(self, status, root, pair, client, start):
        """Retry a missed publication within the cycle, with unchanged pair tolerances."""
        try:
            return await self.valuation_pair(status, root, pair)
        except PairUnavailable as exc:
            if not isinstance(pair, BaseException):
                # A pair expiring during the sweep already had its single
                # local-only retry. Do not add another read or a Public call.
                raise
            reason = exc.phase
            # At the open, the most recent independent sample can predate
            # the session. Retry it once, but never retry beyond the close.
            if not trading(time.time()) or reason not in {
                "recorder", "recorder_publication", "recorder_reconnect", "recorder_quality", "recorder_sample",
                "recorder_provider_age", "recorder_spread", "midpoint", "synchronization", "session_boundary",
            }:
                raise
        # A failure around t+5s often needs the publication just after t+10s.
        # Bound this one retry, letting the regular cycle absorb a short overrun.
        remaining = min(5.75, INTERVAL+2.5-(time.monotonic()-start))
        if remaining < .15:
            raise PairUnavailable(reason)
        try:
            last = timestamp((await asyncio.to_thread(status_json, status))["at"])
            wait = max(.15, min(5.45, last+5.45-time.time()))
        except (ValueError, KeyError, OSError, TypeError):
            wait = .35
        delivery = self.delivery
        await asyncio.sleep(min(wait, remaining))
        if not trading(time.time()):
            raise PairUnavailable("session_boundary")
        try:
            retry = await self.read_pair(status, root, client)
        except PairUnavailable as fault:
            # During a shared timeout the tape can resume a few seconds after
            # HTTP. Recheck locally once, only within the original cycle budget.
            left = INTERVAL+2.5-(time.monotonic()-start)
            if (not diagnostics.recovering() or left < .5 or fault.phase not in {
                    "midpoint", "synchronization", "recorder_sample", "recorder_provider_age"}):
                raise
            await asyncio.sleep(min(3., left))
            if not trading(time.time()):
                raise PairUnavailable("session_boundary") from None
            retry = await self.read_pair(status, root, None)
            diagnostics.event("qqq_pair", "local_retry")
        if delivery and delivery != retry[1]:
            raise PairUnavailable("delivery")
        result = await self.valuation_pair(status, root, retry)
        health.recoveries[reason] += 1
        return result

    async def record_batch(self, root, batch):
        if not batch:
            return
        # A single writer, plus one waiting sweep. Retain the actual receipt,
        # even when the recorder is unavailable or a later write is slow.
        while len(self.public_writes) >= 2:
            await asyncio.wait(self.public_writes, return_when=asyncio.FIRST_COMPLETED)
        prior = next(iter(self.public_writes), None)
        received = max(batch.receipts.values())

        async def store():
            if prior:
                await prior
            await self.archive_public(root, batch, received)

        task = asyncio.create_task(store())
        self.public_writes.add(task)
        health.public_pending = len(self.public_writes)

        def finished(write):
            self.public_writes.discard(write)
            health.public_pending = len(self.public_writes)

        task.add_done_callback(finished)

    async def front_rows(self, client, today, delay):
        await asyncio.sleep(delay)
        batch = ChainBatch()
        for attempt in range(2):
            try:
                await client.chain(today, batch, front=True)
                batch.repairs = attempt
                return batch
            except (FeedError, KeyError, TypeError, ValueError):
                if attempt or client.paused:
                    raise
                await asyncio.sleep(.2)

    async def finish_wide(self, job, front, valuation, state, days, root, path, start, source, front_ms, status):
        """Publish broad scopes independently. Never mutate the automatic scope or its basis."""
        batch = ChainBatch()
        try:
            if job is not None:
                try:
                    batch = await job
                except Exception as exc:
                    if getattr(exc, "retry", 0):
                        self.public_retry = max(self.public_retry, time.monotonic()+exc.retry)
            batch.update(front)
            batch.receipts.update(front.receipts)
            batch.repairs += front.repairs
            await self.record_batch(root, batch)
            if not valuation:
                raise FeedError("Waiting for synchronized QQQ and MNQ quotes")
            spot, contract, future, ratio, valued = valuation
            at = time.time()
            if self.delivery != contract or not trading(at) or wall_window(at) != wall_window(valued):
                raise FeedError("Full chain arrived outside the synchronized window")
            if at-min(spot.at, future.at) > 7:
                # One fresh local pair for research only. Never vote twice
                # in the primary delivery basis or reuse an expired pair.
                delivery, future = await asyncio.to_thread(recorder, status, root, self.owner)
                if delivery != contract:
                    raise PairUnavailable("delivery")
                spot = await asyncio.to_thread(qqq_chain.midpoint, root, self.owner, time.time(), future.at)
                at = time.time()
                ratio = deepcopy(self.basis).update(contract, spot, future, at)
                source = "webull"
                health.recoveries["wide_expiry"] += 1
            dates, chains = await asyncio.to_thread(state.merge, days, batch, at)
            data = await asyncio.to_thread(build, dates, chains, spot, contract, future, ratio, at,
                                           self.wide_intelligence, partition="wide")
            if contract != self.delivery:
                raise FeedError("Delivery changed during the full refresh")
            data.update(available=publication_time(state, at), duration=round(time.monotonic()-start, 3),
                        repairs=batch.repairs, spot_source=source, public_front_ms=front_ms, partition="wide")
            health.wide = dict(available=data["available"], duration=data["duration"],
                               received=len(chains), expected=data["available_expirations"],
                               complete="all" in data["scopes"])
            self.complete += int("all" in data["scopes"])
            self.publish(data, chains)
            published = time.time()
            clock = time.monotonic()
            try:
                await asyncio.to_thread(archive, path, data)
                await self.save_clocks(path, data, published, time.time())
                self.wide_storage_warning = False
                health.publications["wide"] += 1
                diagnostics.publication("qqq_wide", data["available"])
            except (OSError, sqlite3.Error, ValueError):
                self.wide_storage_warning = True
                self.archive_failures += 1
            health.archive("wide", time.monotonic()-clock, 0, self.wide_storage_warning)
        except Exception:
            if (not valuation or self.delivery == valuation[1]) and time.time() < state.end:
                self.fresh_scopes.difference_update({"week", "all"})
                self.wide_problem = "Waiting for a complete, synchronized full sweep"
            health.publications["wide_failed"] += 1
            diagnostics.event("qqq_wide", "rejected")

    async def split_cycle(self, client, status, root, path, start, state, days):
        # Reserve the fourth chain slot for 0DTE. No second broad sweep may
        # overtake one already in flight. Start close to the five-second sample.
        busy = self.wide_task is not None and not self.wide_task.done()
        job = None if busy else asyncio.create_task(client.chains(days[1:], separate_front=True))
        count = len(days) if self.committed and wall_window(self.committed["valued"]) == wall_window(time.time()) else 0
        delay = min(4., max(0., (count-4)*SPACING))
        front = ChainBatch()
        valuation = None
        front_ms = None
        launched = False

        def launch():
            self.wide_task = asyncio.create_task(self.finish_wide(
                job, front, valuation, state, days, root, path, start, self.spot_source, front_ms, status))

        try:
            rows, pair = await asyncio.gather(self.front_rows(client, state.day, delay),
                                             self.paired(status, root, client, count), return_exceptions=True)
            if isinstance(rows, BaseException):
                if getattr(rows, "retry", 0):
                    self.public_retry = time.monotonic()+rows.retry
                if not state.directory:
                    raise rows
            else:
                front, front_ms = rows, client.front_ms
            valuation = await self.synchronized(status, root, pair, client, start)
            spot, contract, future, ratio, at = valuation
            state.anchor = spot
            inputs = {}
            dates, chains = await asyncio.to_thread(state.merge, days, front, at, same_day=True, inputs=inputs)
            data = await asyncio.to_thread(build, dates, chains, spot, contract, future, ratio, at,
                                           self.intelligence, partition="front")
            if contract != self.delivery:
                raise PairUnavailable("delivery")
            data.update(available=publication_time(state, at), duration=round(time.monotonic()-start-delay, 3),
                        cycle_seconds=round(time.monotonic()-start, 3),
                        repairs=front.repairs, spot_source=self.spot_source,
                        public_front_ms=front_ms, partition="front")
            self.note_front(data, state, chains, inputs, front)
            if not busy:
                launch()
                launched = True
            await self.publish_and_archive(path, data, chains)
        finally:
            if busy:
                await self.record_batch(root, front)
            elif not launched:
                launch()

    def note_front(self, data, state, chains, inputs, public):
        if "today" not in data["scopes"]:
            return
        state.walls = tuple(f"{qqq_chain.prefix(state.day)}{w['side']}{round(w['strike']*1000):08d}"
                            for w in data["scopes"]["today"]["walls"] if w["rank"] <= 2)
        health.rows = row_health(state, chains, data, inputs)
        data["quote_ages"] = {key: health.rows[key] for key in ("median_age", "p95_age")}
        data["release"] = RELEASE
        if state.day in public:
            try:
                self.comparison.observed(data["valued"], public[state.day][0], inputs,
                                         data["qqq"], data["public_front_ms"])
            except (KeyError, TypeError, ValueError, ArithmeticError):
                self.comparison.latest = dict(status="unavailable")

    async def cycle(self, client, status, root, path):
        start = time.monotonic()
        today = datetime.fromtimestamp(time.time(), TRADING_TZ).date()
        state = qqq_chain.book(self.owner, today)
        days = []
        if client and start >= self.public_retry:
            try:
                days = await client.active()
            except Exception as exc:
                self.public_retry = time.monotonic()+max(10, getattr(exc, "retry", 0))
                if not state.directory:
                    raise
        if len(days) > 1 and today == days[0]:
            return await self.split_cycle(client, status, root, path, start, state, days)
        # The normalized Public batch is independent of the compact wall commit.
        # Start recording at receipt, but only join the write after valuation.
        recording = None

        async def public_rows():
            nonlocal recording
            if not days:
                return {}
            chains = await client.chains(days)
            recording = asyncio.create_task(self.archive_public(root, chains, time.time_ns()))
            return chains

        try:
            public, pair = await asyncio.gather(public_rows(),
                                               self.paired(status, root, client if days else None, len(days)),
                                               return_exceptions=True)
            if isinstance(public, Exception):
                self.public_retry = time.monotonic()+max(10, getattr(public, "retry", 0))
                if not state.directory:
                    raise public
                public = {}
            spot, contract, future, ratio, at = await self.synchronized(status, root, pair, client if days else None, start)
            state.anchor = spot
            inputs = {}
            dates, chains = await asyncio.to_thread(state.merge, days, public, at, inputs=inputs)
            data = await asyncio.to_thread(build, dates, chains, spot, contract, future, ratio, at,
                                           self.intelligence)
            front_ms = client.front_ms if days and days[0] in public else None
            data.update(available=publication_time(state, at), duration=round(time.monotonic()-start, 3),
                        repairs=client.repairs if public else 0, spot_source=self.spot_source,
                        public_front_ms=front_ms)
            self.complete += int("all" in data["scopes"])
            self.note_front(data, state, chains, inputs, public)
            await self.publish_and_archive(path, data, chains)
        finally:
            # Bound work to one batch and retain it even when the pair fails.
            if recording is not None:
                await recording

    async def save_clocks(self, path, data, published, committed, eligible=None):
        partition = "wide" if data.get("partition") == "wide" else "levels"
        try:
            await asyncio.to_thread(record_availability, path, partition, data["available"],
                                    published, committed, eligible)
        except (OSError, sqlite3.Error, ValueError):
            # Failure withholds this publication from measured replays only.
            diagnostics.event("qqq", "availability_write_failed", partition=partition)

    async def publish_and_archive(self, path, data, chains):
        # The chart sees the publication immediately. Only bridge an uninterrupted
        # refresh of the current committed scope, never recovery from a failed sweep.
        if (self.problem or "today" not in self.fresh_scopes
                or self.latest.get("today") is not self.committed):
            self.committed = None
        self.archiving = data
        started = time.monotonic()
        try:
            self.publish(data, chains)
            published = time.time()
            await asyncio.to_thread(archive, path, data)
            committed = time.time()
            self.committed = data
            # Retain real display and commit times for research. A morning
            # observation never gets a TopBot eligibility timestamp.
            eligible = None if data.get("premarket") else time.time()
            self.storage_warning = False
            if "today" in data["scopes"]:
                health.last_commit = committed
                health.commits.append((data["available"], health.last_commit))
                health.fault = None
                if not health.publications["today"]:
                    health.startup["first_commit"] = health.last_commit
                health.publications["today"] += 1
                diagnostics.publication("qqq_today", data["available"])
            await self.save_clocks(path, data, published, committed, eligible)
        except (OSError, sqlite3.Error, ValueError):
            self.committed = None
            self.storage_warning = True
            self.archive_failures += 1
            health.fault = "wall_archive"
        finally:
            health.archive("levels", time.monotonic()-started, 0, self.storage_warning)
            self.archiving = None

    async def run(self):
        raw = os.getenv("TOPSIGNAL_DEPTH_RECORDER_STATUS")
        if not raw or not Path(raw).is_absolute():
            return
        status, root = Path(raw), cache_root()
        while True:
            try:
                owner, secret = await asyncio.to_thread(credential, status)
                self.owner = owner
                break
            except Exception:
                try:
                    owner = await asyncio.to_thread(owner_hash, root)
                    self.owner, secret = owner, None
                    break
                except Exception:
                    self.problem = "QQQ feed unavailable"
                    await asyncio.sleep(60)
        path = location(root, owner)
        try:
            saved = await asyncio.to_thread(last_observations, path, time.time())
            for observation in saved:
                self.publish(observation)
                if "today" in observation["scopes"] and trading(health.start):
                    old = observation.get("release")
                    health.startup = dict(previous=observation["available"],
                                          reason="release" if old and RELEASE and old != RELEASE else "restart")
                self.problem = "Waiting for the first QQQ refresh"
                self.wide_problem = self.problem
        except Exception:
            self.storage_warning = True
        handles = await asyncio.to_thread(hold_archives, (path, root/qqq_chain.STORE/owner/"public.sqlite3"))
        study = maintenance = None
        try:
            if os.getenv("TOPSIGNAL_ENV") == "production":
                from .spy_study import capture
                maintenance = CollectionCheckpoints(root, owner)
                maintenance.start()
                study = asyncio.create_task(capture(self, root, owner, status), name="spy-wall-research")
            await self.collect(PublicQQQ(secret) if secret else None, status, root, path)
        finally:
            self.public_client = None
            if study:
                study.cancel()
                await asyncio.gather(study, return_exceptions=True)
            try:
                if self.wide_task:
                    await self.wide_task
                if self.public_writes:
                    await asyncio.gather(*self.public_writes, return_exceptions=True)
            finally:
                if maintenance:
                    await asyncio.to_thread(maintenance.close)
                for db in handles:
                    await asyncio.to_thread(db.close)

    async def collect(self, client, status, root, path):
        failures = 0
        while True:
            now = time.time()
            if not trading(now):
                await asyncio.sleep(opening_delay(now, 5) or 5)
                continue
            start, retry = time.monotonic(), 0
            self.next_public_cycle = 0.  # Optional index polling yields for the entire sweep.
            adjustment = self.phase_adjustment = 0.
            try:
                self.attempts += 1
                if client is None and status and start >= self.public_retry:
                    try:
                        owner, secret = await asyncio.to_thread(credential, status)
                        if owner == self.owner:
                            client = PublicQQQ(secret)
                    except Exception:
                        self.public_retry = start+60
                self.public_client = client
                await self.cycle(client, status, root, path)
                adjustment = self.phase_adjustment
                failures = 0
            except PairUnavailable as exc:
                # A missed time match needs another scheduled pair, not a
                # progressively longer API outage backoff.
                self.problem, failures = "Waiting for synchronized QQQ and MNQ quotes", 0
                health.failures[exc.phase] += 1
                health.fault = exc.phase
                diagnostic(logger, "qqq_pair_unavailable", level=logging.WARNING,
                           phase=exc.phase, duration_ms=round((time.monotonic()-start)*1000))
            except CoverageUnavailable as exc:
                # Keep looking for a complete Webull rotation even while
                # Public's own admission gate and Retry-After remain in force.
                self.problem, failures = str(exc), 0
                health.fault = "coverage"
            except FeedError as exc:
                self.problem, retry = str(exc), exc.retry
                health.fault = "provider" if "Public" in self.problem else "coverage"
                failures += 1
            except Exception:
                # Keep the optional feed isolated. No request/credential-bearing
                # exceptions are passed to a logger or the task supervisor.
                self.problem = "Invalid or unavailable market data"
                health.fault = "processing"
                failures += 1
            delay = INTERVAL + adjustment - (time.monotonic()-start)
            if health.fault:
                reason = health.fault if health.fault in {
                    "provider", "coverage", "processing", "wall_archive", "delivery", "session_boundary"
                } else "synchronization"
                diagnostics.event("qqq_today", reason)
            if failures:
                delay = max(delay, retry, min(120, 5*2**min(failures-1, 5)))
            self.next_public_cycle = time.monotonic()+max(.1, delay)
            await asyncio.sleep(max(.1, delay))


collector = Collector()
