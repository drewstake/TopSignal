"""Process-local ProjectX attempt accounting. No lock spans provider I/O."""
from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic

_consumer = ContextVar("projectx_consumer", default="required")
_retry = ContextVar("projectx_retry", default=None)
_snapshot_start = ContextVar("projectx_progress_snapshot", default=None)


@contextmanager
def progress_snapshot(wait_for_start):
    """Opt in only the independent account recorder's position read."""
    token = _snapshot_start.set(wait_for_start)
    try:
        yield
    finally:
        _snapshot_start.reset(token)


def wait_for_snapshot(deadline):
    wait = _snapshot_start.get()
    if wait is not None:
        wait(deadline)


@contextmanager
def consumer(name):
    token = _consumer.set(name)
    try:
        yield
    finally:
        _consumer.reset(token)


@contextmanager
def retry(path):
    token = _retry.set(path)
    try:
        yield
    finally:
        _retry.reset(token)


def chart_read():
    return _consumer.get() == "chart"


def caller_for(path):
    if path.startswith(("/api/Position/", "/api/Order/")):
        return "protection"
    return _consumer.get()


def group(path):
    return "bars" if path == "/api/History/retrieveBars" else "general"


class RequestBudget:
    """Shed explicitly optional reads. Required operations always keep their own deadlines."""

    def __init__(self, clock=monotonic):
        self.clock = clock
        self.lock = Lock()
        self.windows = {}
        self.cooldown = {}
        self.totals = Counter()
        # (window seconds, accounting capacity, background ceiling, interactive ceiling)
        self.limits = {"general": (60, 200, 120, 160), "bars": (30, 50, 30, 40)}

    def start(self, identity, path):
        kind = group(path)
        key = identity, kind
        duration, capacity, background, interactive = self.limits[kind]
        caller = caller_for(path)
        ceiling = {"sync": background, "repair": background, "chart": interactive,
                   "accounts": interactive}.get(caller)
        with self.lock:
            now = self.clock()
            if key not in self.windows:
                if len(self.windows) >= 256:
                    for old, starts in tuple(self.windows.items()):
                        if starts[-1] <= now-60 and self.cooldown.get(old, 0) <= now:
                            self.windows.pop(old)
                            self.cooldown.pop(old, None)
                    if len(self.windows) >= 256:
                        self.totals[caller, path, "deferred" if ceiling else "started"] += 1
                        return 1 if ceiling else 0
                self.windows[key] = deque(maxlen=capacity)
            starts = self.windows[key]
            while starts and starts[0] <= now-duration:
                starts.popleft()
            if ceiling is not None:
                delay = self.cooldown.get(key, 0)-now
                if len(starts) >= ceiling:
                    delay = max(delay, starts[-ceiling]+duration-now)
                if delay > 0:
                    self.totals[caller, path, "deferred"] += 1
                    return delay
            starts.append(now)
            self.totals[caller, path, "started"] += 1
            if _retry.get() == path:
                self.totals[caller, path, "retried"] += 1
        return 0

    def limited(self, identity, path, seconds):
        key = identity, group(path)
        with self.lock:
            if key in self.windows:
                self.cooldown[key] = max(self.cooldown.get(key, 0), self.clock()+(seconds or 1))
            self.totals[caller_for(path), path, "limited"] += 1

    def snapshot(self):
        with self.lock:
            return [{"consumer": caller, "route": path, "event": event, "count": count}
                    for (caller, path, event), count in sorted(self.totals.items())]


budget = RequestBudget()
