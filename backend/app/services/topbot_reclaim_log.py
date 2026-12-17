"""Owner-scoped append-only setup evidence. Never executes an order.

The depth callback only copies small values into a bounded queue. The
background writer commits each event independently of execution transactions.
"""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from queue import Empty, Full, Queue
import shutil
import sqlite3
from threading import Event, Thread
from time import time

from .trading_day import TRADING_TZ

logger = logging.getLogger(__name__)
BUDGET = 2 * 1024**3
FLOOR = 10 * 1024**3


def location(owner):
    from .databento_cache import default_cache_root
    return default_cache_root() / "topbot-reclaims-v1" / sha256(str(owner).encode()).hexdigest() / "setups.sqlite3"


def write(owner, account, config, day, key, stage, at, data):
    file = location(owner)
    file.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(file.parent).free < FLOOR or (file.exists() and file.stat().st_size >= BUDGET):
        raise OSError("Reclaim history storage limit")
    with closing(sqlite3.connect(file, timeout=1)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS events(
            seq INTEGER PRIMARY KEY, account INTEGER, config INTEGER, day TEXT, setup TEXT,
            stage TEXT, at REAL, payload TEXT, UNIQUE(account,config,day,setup,stage))""")
        db.execute("""INSERT INTO events(account,config,day,setup,stage,at,payload) VALUES (?,?,?,?,?,?,?)
                      ON CONFLICT(account,config,day,setup,stage) DO NOTHING""",
                   (account, config, day, key, stage, at, json.dumps(data, separators=(",", ":"), allow_nan=False)))


class Writer:
    def __init__(self):
        self.queue = Queue(maxsize=4096)
        self.stop = Event()
        self.thread = None
        self.errors = {}
        self.dropped = {}
        self.saved = {}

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
            self.queue.put_nowait((*scope, day, key, stage, at, data))
        except Full:
            self.loss(scope, "queue_full")

    def loss(self, scope, reason):
        self.dropped[scope] = self.dropped.get(scope, 0) + 1
        logger.error("reclaim_recording_gap reason=%s count=%d", reason, self.dropped[scope])

    def _run(self):
        while not self.stop.is_set() or not self.queue.empty():
            try:
                event = self.queue.get(timeout=.2)
            except Empty:
                continue
            scope = event[:3]
            try:
                for attempt in range(4):
                    try:
                        write(*event)
                        self.saved[scope] = time()
                        self.errors.pop(scope, None)
                        break
                    except Exception as exc:
                        self.errors[scope] = type(exc).__name__
                        if attempt == 3 or self.stop.wait(.25 * (attempt+1)):
                            self.loss(scope, self.errors[scope])
                            break
            finally:
                self.queue.task_done()

    def status(self, scope):
        return dict(running=self.running(), last_saved=self.saved.get(scope),
                    error=self.errors.get(scope), dropped=self.dropped.get(scope, 0))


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
