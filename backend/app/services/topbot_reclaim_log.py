"""Owner-scoped append-only setup evidence. Never executes an order.

The depth callback only enqueues observations. The writer drains ready events
in bounded transactions, independent of execution and browser requests.
"""
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from queue import Empty, Full, Queue
import shutil
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, time

from .trading_day import TRADING_TZ

logger = logging.getLogger(__name__)
BUDGET = 2 * 1024**3
FLOOR = 10 * 1024**3
BATCH_SIZE = 256
MAX_CONNECTIONS = 4
INSERT = """INSERT INTO events(account,config,day,setup,stage,at,payload) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(account,config,day,setup,stage) DO NOTHING"""


def location(owner):
    from .databento_cache import default_cache_root
    return default_cache_root() / "topbot-reclaims-v1" / sha256(str(owner).encode()).hexdigest() / "setups.sqlite3"


def _open(file):
    db = sqlite3.connect(file, timeout=1)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        # The main file can lag the WAL. Limit logical pages even between checkpoints.
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        if db.execute("PRAGMA page_count").fetchone()[0] * page_size >= BUDGET:
            raise OSError("Reclaim history storage limit")
        db.execute(f"PRAGMA max_page_count={BUDGET // page_size}")
        db.execute("""CREATE TABLE IF NOT EXISTS events(
            seq INTEGER PRIMARY KEY, account INTEGER, config INTEGER, day TEXT, setup TEXT,
            stage TEXT, at REAL, payload TEXT, UNIQUE(account,config,day,setup,stage))""")
        return db
    except Exception:
        db.close()
        raise


class Writer:
    def __init__(self):
        self.queue = Queue(maxsize=4096)
        self.stop = Event()
        self.thread = None
        self.errors = {}
        self.dropped = {}
        self.saved = {}
        self.pending = {}
        self.lock = Lock()

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()
        self.thread = Thread(target=self._run, name="topbot-reclaim-history", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=5)
        return not (self.thread and self.thread.is_alive()) and self.queue.empty()

    def running(self):
        return bool(self.thread and self.thread.is_alive() and not self.stop.is_set())

    def submit(self, scope, day, key, stage, at, data):
        try:
            with self.lock:
                self.queue.put_nowait((scope, day, key, stage, at, data))
                self.pending.setdefault(scope, deque()).append(monotonic())
        except Full:
            self.loss(scope, "queue_full")

    def loss(self, scope, reason, count=1):
        with self.lock:
            total = self.dropped[scope] = self.dropped.get(scope, 0) + count
        logger.error("reclaim_recording_gap reason=%s count=%d", reason, total)

    def _save(self, scope, batch, connections):
        owner, account, config = scope
        rows = []
        for day, key, stage, at, data in batch:
            try:
                payload = json.dumps(data, separators=(",", ":"), allow_nan=False)
                rows.append((account, config, day, key, stage, at, payload))
            except (TypeError, ValueError, OverflowError, RecursionError) as exc:
                # One malformed observation must not discard its neighbors.
                self.loss(scope, type(exc).__name__)
        if not rows:
            return
        for attempt in range(4):
            try:
                file = location(owner)
                file.parent.mkdir(parents=True, exist_ok=True)
                if shutil.disk_usage(file.parent).free < FLOOR or (file.exists() and file.stat().st_size >= BUDGET):
                    raise OSError("Reclaim history storage limit")
                if owner not in connections:
                    if len(connections) >= MAX_CONNECTIONS:
                        connections.pop(next(iter(connections))).close()
                    connections[owner] = _open(file)
                db = connections[owner]
                with db:
                    db.executemany(INSERT, rows)
                with self.lock:
                    self.saved[scope] = time()
                    self.errors.pop(scope, None)
                return
            except Exception as exc:
                if owner in connections:
                    connections.pop(owner).close()
                with self.lock:
                    self.errors[scope] = type(exc).__name__
                if attempt == 3 or self.stop.wait(.25 * (attempt+1)):
                    self.loss(scope, self.errors[scope], len(rows))
                    return

    def _run(self):
        # Only this thread owns the connections. Never hold the status lock
        # while encoding, doing disk I/O or waiting for a retry.
        connections = {}
        try:
            while not self.stop.is_set() or not self.queue.empty():
                try:
                    first = self.queue.get(timeout=.2)
                except Empty:
                    continue
                batches = {first[0]: [first[1:]]}
                for _ in range(BATCH_SIZE - 1):
                    try:
                        event = self.queue.get_nowait()
                    except Empty:
                        break
                    batches.setdefault(event[0], []).append(event[1:])
                for scope, batch in batches.items():
                    try:
                        self._save(scope, batch, connections)
                    except Exception as exc:
                        # Keep draining other scopes if a writer unexpectedly fails.
                        self.loss(scope, type(exc).__name__, len(batch))
                    with self.lock:
                        for _ in batch:
                            self.pending[scope].popleft()
                        if not self.pending[scope]:
                            del self.pending[scope]
                    for _ in batch:
                        self.queue.task_done()
        finally:
            for db in connections.values():
                db.close()

    def status(self, scope):
        with self.lock:
            pending = self.pending.get(scope, ())
            return dict(running=self.running(), last_saved=self.saved.get(scope),
                        error=self.errors.get(scope), dropped=self.dropped.get(scope, 0),
                        pending_events=len(pending),
                        oldest_pending_seconds=round(monotonic()-pending[0], 3) if pending else 0)


writer = Writer()


def read(scope, day):
    owner, account, config = scope
    file = location(owner)
    if not file.exists():
        return []
    with closing(sqlite3.connect(file.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        return [(key, stage, at, json.loads(data)) for key, stage, at, data in db.execute(
            """SELECT setup,stage,at,payload FROM events WHERE account=? AND config=? AND day=? ORDER BY seq""",
            (account, config, day))]


def day_key(at):
    return datetime.fromtimestamp(at, timezone.utc).astimezone(TRADING_TZ).date().isoformat()
