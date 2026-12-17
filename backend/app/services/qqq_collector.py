"""One production API lifespan task, independent of bot, accounts and browsers."""
import asyncio
from contextlib import closing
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
from .public_qqq import SPACING, FeedError, PublicQQQ
from .qqq_intelligence import Intelligence
from .qqq_history import location, prepare
from .webull_qqq import Comparison
from . import qqq_chain
from .webull_tape import owner_hash
from .qqq_levels import (
    Basis, CONTRACT, READABLE_MODELS, MODEL, Quote, TRADING_TZ, calculate, expirations,
    number, session, trading,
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


def recorder(status, root, owner, at=None):
    def read(path):
        with path.open("rb") as stream:
            return json.loads(stream.read(256*1024))

    h = read(root/"depth-recordings-v1/recording-health.json")
    s = read(status)
    if at is None:
        at = time.time()
    contract = s["contract_id"]
    recording = s["recording"]
    sample = recording["contract_totals"]["latest"]
    if (h["owner_hash"] != owner or s["data_live"] is not False
            or not CONTRACT.fullmatch(contract) or ".MNQ." not in contract
            or not s["pid"] or s["pid"] != h["pid"] or s["started_at"] != h["started_at"]
            or any(r["state"] != "recording" or not 0 <= at-timestamp(r["at"]) <= 8 for r in (s, h))
            or not recording["run_id"] or sample["source_capture_id"] != recording["run_id"]
            or sample["quality_flags"]):
        raise ValueError("Recorder unavailable")
    bid, ask = number(sample["best_bid"], 1e7), number(sample["best_ask"], 1e7)
    ages = [number(sample["provider_age_ms"][side], 2000, zero=True) for side in ("bid", "ask")]
    received = timestamp(sample["received_at"])
    if not 0 < ask-bid <= 2 or not 0 <= at-received <= 7:
        raise ValueError("Invalid futures midpoint")
    return contract, Quote((bid+ask)/2, received-max(ages)/1000)


def build(days, chains, spot, contract, future, ratio, at, intelligence=None):
    if not trading(at):
        raise ValueError("Session ended")
    scopes = expirations(days, at)
    if intelligence is None:
        intelligence = Intelligence()
    intelligence.begin(contract, at, scopes)
    by_dates, results = {}, {}
    for scope, dates in scopes.items():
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
        raise FeedError("No fresh two-sided QQQ coverage")
    return dict(model=MODEL, contract=contract, qqq=spot.price, qqq_at=spot.at,
                future=future.price, future_at=future.at, ratio=ratio, valued=at,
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
        db.execute("INSERT INTO levels VALUES (?,?)", (snapshot["available"], payload))
        db.executemany("INSERT OR REPLACE INTO latest VALUES (?,?)",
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


def last_observations(path, cutoff):
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("SELECT payload FROM levels WHERE available IN (SELECT available FROM latest) "
                          "AND available<=? ORDER BY available", (cutoff,))
        snapshots = [json.loads(zlib.decompress(row[0])) for row in rows]
    return [s for s in snapshots if s["model"] in READABLE_MODELS]


class Collector:
    def __init__(self):
        self.owner = None
        self.latest = {}
        self.committed = None
        self.archiving = None
        self.problem = "QQQ feeds unavailable"
        self.public_retry = 0.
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

    def publish(self, data, chains=None):
        if self.delivery != data["contract"]:
            self.latest.clear()
        self.delivery = data["contract"]
        self.problem = None
        self.fresh_scopes = set(data["scopes"])
        # The next build replaces entries on a pool thread. Keep the immutable
        # lists for this publication until the next one is ready for display.
        self.published_leaders = self.intelligence.leaders.copy()
        self.display_chain = (data, chains, self.intelligence.prior.copy()) if chains else None
        for key in data["scopes"]:
            self.latest[key] = data
        if not data["has_today"]:
            self.latest.pop("today", None)

    def view(self, owner, contract, scope, now):
        empty = dict(status="unavailable", server_time=now, scope=scope, snapshot=None)
        if owner != self.owner:
            return dict(empty, reason="No QQQ feed for this user")
        if self.delivery and CONTRACT.fullmatch(self.delivery)[1] != CONTRACT.fullmatch(contract)[1]:
            return dict(empty, reason="Recorder is on "+self.delivery.split(".")[-1]+" delivery")
        if scope == "auto":
            scope = "today" if "today" in self.latest else "nearest"
        data = self.latest.get(scope)
        if data is None:
            return dict(empty, reason=self.problem or "No coverage for this expiration filter")
        result = data["scopes"][scope]
        close = session(datetime.fromtimestamp(data["valued"], TRADING_TZ).date())[1]
        expires = min(data["qqq_at"]+20, data["future_at"]+20, result["oldest"]+30, close)
        reason = self.problem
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
            key = tuple(date.fromisoformat(day) for day in result["expirations"])
            clock, leaders = self.published_leaders.get(key, (None, []))
            result = dict(result, flow=dict(result["flow"], leaders=leaders if clock == data["valued"] else []))
        return dict(scope=scope, status=status, reason=reason, server_time=now, expires=expires,
                    archive_failures=self.archive_failures,
                    observation_warning=self.observation_warning, attempts=self.attempts, complete=self.complete,
                    webull=dict(self.comparison.latest, attempts=self.comparison.attempts, responses=self.comparison.responses,
                                matches=self.comparison.success),
                    close=close, storage_warning=self.storage_warning or self.chain_warning, snapshot={**snapshot, **result})

    async def paired(self, status, root, client, count):
        # Schedule near a recorder publication during the sweep. Account for
        # Public's second-resolution clock and a short queue at the pacer.
        def publication():
            return timestamp(json.loads(status.read_bytes())["at"])
        try:
            last = await asyncio.to_thread(publication)
            now = time.time()
            if not 0 <= now-last <= 8:
                raise ValueError("Stalled recorder")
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
            self.delivery = contract
            if abs(spot.at-future.at) > 1.5:
                raise PairUnavailable("synchronization")
            return spot, contract, future
        except (ValueError, KeyError, OSError, TypeError):
            raise PairUnavailable(phase) from None

    async def archive_public(self, root, chains, received_ns):
        started = time.monotonic()
        try:
            await asyncio.to_thread(qqq_chain.public_sweep, root, self.owner, chains, received_ns)
            self.chain_warning = False
        except Exception:
            self.chain_warning = True
            self.archive_failures += 1
        elapsed = time.monotonic()-started
        if elapsed >= 2:
            diagnostic(logger, "qqq_public_archive_slow", duration_ms=round(elapsed*1000))

    async def valuation_pair(self, status, root, pair):
        if isinstance(pair, BaseException):
            raise pair
        spot, contract, future = pair
        at = time.time()
        if at-min(spot.at, future.at) > 7:
            # A slow chain can outlive the scheduled pair. Read both clocks
            # again locally, without another Public request or a delivery change.
            spot, delivery, future = await self.read_pair(status, root, None)
            if contract != delivery:
                raise PairUnavailable("delivery")
            at = time.time()
            if at-min(spot.at, future.at) > 7:
                raise PairUnavailable("expired_during_sweep")
        try:
            # Only the pair used for valuation contributes to the median.
            ratio = self.basis.update(contract, spot, future, at)
        except ValueError:
            raise PairUnavailable("basis") from None
        return spot, contract, future, ratio, at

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
            spot, contract, future, ratio, at = await self.valuation_pair(status, root, pair)
            state.anchor = spot
            dates, chains = await asyncio.to_thread(state.merge, days, public, at)
            data = await asyncio.to_thread(build, dates, chains, spot, contract, future, ratio, at,
                                           self.intelligence)
            front_ms = client.front_ms if days and days[0] in public else None
            data.update(available=time.time(), duration=round(time.monotonic()-start, 3),
                        repairs=client.repairs if public else 0, spot_source=self.spot_source,
                        public_front_ms=front_ms)
            self.complete += int("all" in data["scopes"])
            if days and days[0] in public:
                self.comparison.submit(data["available"], public[days[0]][0], spot.price, front_ms)
            await self.publish_and_archive(path, data, chains)
        finally:
            # Bound work to one batch and retain it even when the pair fails.
            if recording is not None:
                await recording

    async def publish_and_archive(self, path, data, chains):
        # The chart sees the publication immediately. Only bridge an uninterrupted
        # refresh of the current committed scope, never recovery from a failed sweep.
        if (self.problem or "today" not in self.fresh_scopes
                or self.latest.get("today") is not self.committed):
            self.committed = None
        self.archiving = data
        try:
            self.publish(data, chains)
            await asyncio.to_thread(archive, path, data)
            self.committed = data
            self.storage_warning = False
        except (OSError, sqlite3.Error, ValueError):
            self.committed = None
            self.storage_warning = True
            self.archive_failures += 1
        finally:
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
                self.problem = "Waiting for the first QQQ refresh"
        except Exception:
            self.storage_warning = True
        secondary = asyncio.create_task(self.comparison.run(status, owner))
        try:
            await self.collect(PublicQQQ(secret) if secret else None, status, root, path)
        finally:
            secondary.cancel()
            await asyncio.gather(secondary, return_exceptions=True)

    async def collect(self, client, status, root, path):
        failures = 0
        while True:
            if not trading(time.time()):
                await asyncio.sleep(5)
                continue
            start, retry = time.monotonic(), 0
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
                await self.cycle(client, status, root, path)
                adjustment = self.phase_adjustment
                failures = 0
            except PairUnavailable as exc:
                # A missed time match needs another scheduled pair, not a
                # progressively longer API outage backoff.
                self.problem, failures = "Waiting for synchronized QQQ and MNQ quotes", 0
                diagnostic(logger, "qqq_pair_unavailable", level=logging.WARNING,
                           phase=exc.phase, duration_ms=round((time.monotonic()-start)*1000))
            except FeedError as exc:
                self.problem, retry = str(exc), exc.retry
                failures += 1
            except Exception:
                # Keep the optional feed isolated. No request/credential-bearing
                # exceptions are passed to a logger or the task supervisor.
                self.problem = "Invalid or unavailable market data"
                failures += 1
            delay = INTERVAL + adjustment - (time.monotonic()-start)
            if failures:
                delay = max(delay, retry, min(120, 5*2**min(failures-1, 5)))
            await asyncio.sleep(max(.1, delay))


collector = Collector()
