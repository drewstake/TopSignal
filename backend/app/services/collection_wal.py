"""Keep routine WAL checkpoints off the ETF poll and publication threads."""
from contextlib import closing
from pathlib import Path
import sqlite3
from threading import Event, Thread
import time

from .collection_diagnostics import diagnostics


# Keep SQLite's own automatic checkpoint as a fallback for a stalled helper.
# FULL commits still flush the WAL before the collector exposes any receipt.
def configure(db):
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA wal_autocheckpoint=4096")


class CollectionCheckpoints:
    """One serial, best-effort maintenance loop for this owner's existing files."""

    def __init__(self, root, owner):
        self.files = {
            "trades": root/"webull-qqq-options-v1"/owner/"options.sqlite3",
            "levels": root/"qqq-levels-v1"/owner/"levels.sqlite3",
            "context": root/"webull-context-v1"/owner/"context.sqlite3",
            "spy": root/"spy-walls-v1"/owner/"study.sqlite3",
            "snapshots": root/"qqq-chain-v1"/owner/"webull.sqlite3",
            "public": root/"qqq-chain-v1"/owner/"public.sqlite3",
        }
        self.checked = {}
        self.stop = Event()
        self.thread = Thread(target=self.run, name="collection-checkpoints", daemon=True)

    def start(self):
        try:
            self.thread.start()
        except RuntimeError:
            # SQLite's automatic checkpoints remain enabled even without us.
            diagnostics.event("checkpoint", "unavailable")

    def check(self, name, path):
        try:
            info = Path(str(path)+"-wal").stat()
        except FileNotFoundError:
            return
        started = time.monotonic()
        # Windows can delay the last-write timestamp until the writer closes.
        # Never rely on that timestamp indefinitely for a retained WAL handle.
        modified, checked_at = self.checked.get(name, (None, 0))
        if info.st_size < 512*1024 or (info.st_mtime_ns == modified and started-checked_at < 60):
            return
        with closing(sqlite3.connect(path.as_uri()+"?mode=rw", uri=True, timeout=0)) as db:
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                return
            db.execute("PRAGMA synchronous=FULL")
            busy, frames, copied = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if not busy and frames == copied:
            self.checked[name] = info.st_mtime_ns, started
        elapsed = round(1000*(time.monotonic()-started))
        if elapsed >= 1000 or busy or copied < frames:
            diagnostics.event("checkpoint_"+name, "slow" if elapsed >= 1000 else "incomplete",
                              elapsed_ms=elapsed, frames=frames, copied=copied, busy=busy)

    def run(self):
        while True:
            for name, path in self.files.items():
                if self.stop.wait(4):
                    return
                try:
                    self.check(name, path)
                except (OSError, sqlite3.Error):
                    diagnostics.event("checkpoint_"+name, "unavailable")

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join()
