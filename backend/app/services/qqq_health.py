"""Bounded, process-local market-data telemetry and shared Webull admission control."""
from collections import Counter, deque
import json
import os
from pathlib import Path
import re
from statistics import median
import threading
import time

from .collection_diagnostics import diagnostics, outcome
from .qqq_levels import trading, wall_window

_release = re.match(r"ship-([a-f0-9]{12})-", Path(__file__).resolve().parents[3].name)
RELEASE = _release[1] if _release else None


def status_json(path):
    """Read one bounded atomic receipt without blocking a Windows replacement."""
    def shared(name, flags):
        if os.name != "nt":
            return os.open(name, flags)
        import _winapi
        import msvcrt
        # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE. The recorder
        # publishes by rename. The handle continues to see the original bytes.
        handle = _winapi.CreateFile(name, _winapi.GENERIC_READ, 7, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise

    with open(path, "rb", opener=shared) as stream:
        payload = stream.read(256*1024+1)
    if len(payload) > 256*1024:
        raise ValueError("Oversized recorder receipt")
    return json.loads(payload)


def distribution(values):
    if not values:
        return None, None
    ordered = sorted(values)
    return round(median(ordered), 3), round(ordered[(len(ordered)*95-1)//100], 3)


def row_health(state, chains, data, primary):
    """Use the same valuation clock and positive-side checks as the level calculation."""
    at = data["valued"]
    rows, counts = chains[state.day]
    coverage = data["scopes"]["today"]["coverage"]
    start = wall_window(at)[0]
    ages = [at-r.quoted for r in rows if r.quoted is not None and start <= r.quoted <= at
            and at-r.quoted <= 15 and r.oi is not None and r.gamma is not None]
    median_age, p95_age = distribution(ages)
    used = coverage["used_C"]+coverage["used_P"]
    expected = max(counts["C"]+counts["P"], len(state.front))
    wb = coverage.get("webull", 0)
    rejected = sum(r.gamma is None or r.oi is None or not r.quoted or r.quoted > at for r in primary.values())
    def elapsed(end, start):
        return round(1000*(end-start)) if end and start else None

    return dict(valued=at, expected=expected, fresh=used, webull=wb, public=used-wb,
                stale=coverage.get("stale", 0), missing=expected-counts["C"]-counts["P"],
                rejected=sum(coverage.get(k, 0) for k in ("invalid", "missing_oi", "missing_gamma")),
                webull_rejected=rejected, webull_stale=max(0, len(primary)-wb-rejected),
                webull_missing=max(0, expected-len(primary)), median_age=median_age, p95_age=p95_age,
                pair_ms=round(abs(data["qqq_at"]-data["future_at"])*1000),
                etf_lag_ms=elapsed(data["qqq_received"], data["qqq_at"]),
                mnq_lag_ms=elapsed(data["future_received"], data["future_at"]),
                recorder_ms=elapsed(data["recorder_at"], data["future_received"]),
                compute_ms=elapsed(data["available"], at),
                spot=data["spot_source"], duration=data["duration"])


class Endpoint:
    """Count starts, including failures and retries. Never bank unused starts."""
    def __init__(self, limit, target=None, *, precise=False, shared=None, label=None):
        self.label = label
        self.limit = limit
        self.target = target or limit
        self.precise = precise
        self.lock = shared.lock if shared else threading.Lock()
        self._cooldown = shared._cooldown if shared else [0.]
        self.starts = deque(maxlen=640)
        self.durations = deque(maxlen=120)
        self.next = 0.
        self.throttles = self.errors = self.total = self.peak_rpm = 0
        self.success = None
        self.status = "idle"

    @property
    def paused_until(self):
        return self._cooldown[0]

    @paused_until.setter
    def paused_until(self, deadline):
        self._cooldown[0] = deadline

    def reserve(self, target, *, confirmed=None):
        """One independent partition of unused starts with the same route's 429 fence."""
        limit = self.limit if confirmed is None else confirmed
        if not self.limit <= limit <= 1500 or not 0 < target <= limit-self.target:
            raise ValueError("Invalid secondary Webull budget")
        return Endpoint(limit, target, precise=self.precise, shared=self,
                        label="context_"+self.label if self.label else None)

    def clock(self):
        # Windows Python 3.12 rounds monotonic() to 15.625 ms. Use one
        # consistent time base for spacing, rolling limits and latency.
        return time.perf_counter() if self.precise else time.monotonic()

    def wait(self, stop, delay):
        # Short Webull waits use the high-resolution Windows sleep timer.
        # Long backoffs stay interruptible. Always check stop before admission.
        if self.precise and 0 < delay <= .25:
            if stop.wait(0):
                return True
            time.sleep(delay)
            return stop.wait(0)
        return stop.wait(delay)

    def _expire(self, now):
        while self.starts and self.starts[0] <= now-60:
            self.starts.popleft()

    def start(self, now=None):
        """Called by Public after its separate, shared account pacer."""
        with self.lock:
            self._record(self.clock() if now is None else now)

    def _record(self, now):
        self._expire(now)
        self.total += 1
        self.starts.append(now)
        self.peak_rpm = max(self.peak_rpm, len(self.starts))

    def admit(self, stop, guard=None):
        """Serialize actual starts across all callers, never across HTTP or disk I/O."""
        while not stop.wait(0):
            with self.lock:
                now = self.clock()
                self._expire(now)
                ready = max(self.next, self.paused_until)
                if len(self.starts) >= self.target:
                    ready = max(ready, self.starts[-self.target]+60)
                if ready <= now and guard:
                    ready = now+guard()
                if ready <= now:
                    self.next = now + 60/self.target
                    self._record(now)
                    return True
            if self.wait(stop, ready-now):
                break
        return False

    def finish(self, started, status="ok", retry=0., **fields):
        with self.lock:
            now = self.clock()
            self.durations.append(round(1000*(now-started)))
            status = outcome(status)
            if self.label and (status != "ok" or self.status not in ("ok", "idle")):
                diagnostics.event(self.label, status if status != "ok" else "recovered",
                                  latency_ms=self.durations[-1], retry=retry, rpm=len(self.starts),
                                  since_ok_ms=round(1000*(time.time()-self.success)) if self.success else None,
                                  **fields)
                if status != "ok" and not self.label.startswith(("context_", "index_")):
                    diagnostics.pressure()
                if self.label in ("snapshots", "trades") and status in ("timeout", "transport"):
                    diagnostics.stall()
            self.status = status
            if status == "ok":
                self.success = time.time()
            else:
                self.errors += 1
                if status == "http_429":
                    self.throttles += 1
                if retry:
                    if status == "http_429":
                        self.paused_until = max(self.paused_until, now+retry)
                    else:
                        self.next = max(self.next, now+retry)

    def snapshot(self, now):
        with self.lock:
            self._expire(now)
            p50, p95 = distribution(self.durations)
            return dict(rpm=len(self.starts), peak_rpm=self.peak_rpm, limit=self.limit, target=self.target,
                        total=self.total, errors=self.errors, throttles=self.throttles,
                        retry=round(max(0., self.paused_until-now, self.next-now if self.status != "ok" else 0.), 2),
                        last_ok=self.success,
                        status=self.status, median_ms=p50, p95_ms=p95)

    def peak_second(self, now):
        with self.lock:
            self._expire(now)
            left = peak = 0
            for i, stamp in enumerate(self.starts):
                while self.starts[left] <= stamp-1:
                    left += 1
                peak = max(peak, i+1-left)
            return peak


# One owner and one production API process. Directory callers share the same
# budget. Public rates below are observations, never per-route permissions.
snapshots = Endpoint(300, 270, precise=True, label="snapshots")
ticks = Endpoint(300, 270, precise=True, label="trades")
directory = Endpoint(60, 48, label="directory")
subscribe = Endpoint(300, 48, label="subscribe")
stock_depth = Endpoint(300, 120, precise=True, label="spy_depth")
stock_snapshots = Endpoint(300, 120, precise=True, label="stocks")
webull = dict(snapshots=snapshots, trades=ticks, directory=directory, subscribe=subscribe)
public = {name: Endpoint(600, 420, label="public_"+name)
          for name in ("chains", "expirations", "quotes", "token", "accounts")}
public_account = Endpoint(600, 420)


class Health:
    def __init__(self):
        self.start = time.time()
        self.failures = Counter()
        self.recoveries = Counter()
        self.rows = {}
        self.publications = Counter()
        self.startup = {}
        self.wide = {}
        self.fault = None
        self.archives = {}
        self.archive_times = {}
        self.public_pending = 0
        self.last_commit = None
        self.commits = deque(maxlen=180)
        self.stream = {}
        self.scanner = {}
        self.trades = {}

    def archive(self, name, elapsed, pending, failed=False):
        prior = self.archives.get(name, {})
        values = self.archive_times.setdefault(name, deque(maxlen=120))
        values.append(round(elapsed*1000))
        typical, p95 = distribution(values.copy())
        self.archives[name] = dict(ms=values[-1], pending=pending, median_ms=typical, p95_ms=p95,
                                   state="degraded" if failed else "ok",
                                   last_commit=prior.get("last_commit") if failed else time.time(),
                                   failures=prior.get("failures", 0)+int(failed))

    def view(self):
        now = time.monotonic()
        return dict(start=self.start, session_open=trading(time.time()),
                    webull={k: v.snapshot(v.clock()) for k, v in webull.items()},
                    public={k: v.snapshot(now) for k, v in public.items()},
                    public_peak=public_account.peak_second(now), startup=self.startup, wide=self.wide,
                    fault=self.fault,
                    stream=self.stream, scanner=self.scanner, trades=self.trades,
                    sync_failures=dict(self.failures), recoveries=dict(self.recoveries),
                    publications=dict(self.publications), last_commit=self.last_commit,
                    archives=self.archives.copy(), public_pending=self.public_pending, rows=self.rows)


health = Health()
