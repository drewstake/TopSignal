"""Bounded, draining Webull archive writer. Preserve each batch as its own row."""
from queue import Empty, Queue
from threading import Thread
import time

from . import qqq_chain
from .qqq_health import health


class SnapshotWriter:
    def __init__(self, folder):
        self.folder = folder
        self.queue = Queue(maxsize=64)
        self.thread = Thread(target=self._run, name="qqq-snapshot-archive")
        self.saved = self.failed = 0

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.queue.put(None)
        self.thread.join()

    def submit(self, received, codes, rows):
        # Apply backpressure on sustained I/O failure instead of dropping data
        # or spawning an unbounded number of write tasks.
        self.queue.put((received, codes, rows))

    def _run(self):
        db = None
        try:
            done = False
            while not done:
                first = self.queue.get()
                if first is None:
                    break
                group = [first]
                until = time.monotonic()+.75
                while len(group) < 8:
                    try:
                        item = self.queue.get(timeout=max(0., until-time.monotonic()))
                    except Empty:
                        break
                    if item is None:
                        done = True
                        break
                    group.append(item)
                start = time.monotonic()
                try:
                    if db is None:
                        db = qqq_chain.connect(self.folder, "webull")
                    payloads = [qqq_chain.encode("session", *item) for item in group]
                    qqq_chain.persist(db, self.folder, payloads)
                except Exception:
                    self.failed += len(group)
                    if db is not None:
                        db.close()
                        db = None
                    health.archive("snapshots", time.monotonic()-start, self.queue.qsize(), True)
                else:
                    self.saved += len(group)
                    health.archive("snapshots", time.monotonic()-start, self.queue.qsize())
        finally:
            if db is not None:
                db.close()
