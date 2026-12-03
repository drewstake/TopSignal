"""Model-window arithmetic and on-demand, low-priority daily coverage jobs."""
from __future__ import annotations

import atexit
from collections import OrderedDict
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
from time import monotonic

from .mnq_coverage import GOOD, REASONS, build_snapshot, recent_sessions, saved_snapshot
from .trading_day import TRADING_TZ, trading_day_date

LOG = logging.getLogger(__name__)
PAGE_SIZE = 20
_MAX_DAYS = 32
_lock = threading.Lock()
_days = OrderedDict()
_job = None
_failures = {}


def decision_windows(spans, lookback, horizon):
    # All timestamps are whole receipt seconds. Both ends of the feature/label range must exist.
    return [[a + lookback, b - horizon, stream, GOOD] for a, b, stream, reason in spans
            if reason == GOOD and b - a > lookback + horizon]


def session_summary(facts, profile, windows):
    spans = facts[profile]["spans"]
    usable = [b - a for a, b, _, reason in spans if reason == GOOD]
    eligible = sum(b - a for a, b, _, _ in windows)
    if not facts["scheduled"]:
        state = "Market closed"
    elif not facts["elapsed"]:
        state = "Upcoming"
    elif not eligible:
        state = "No eligible windows"
    elif sum(usable) == facts["elapsed"] and len(usable) == len(facts["periods"]):
        state = "Full coverage" if facts["complete"] else "Covered so far"
    else:
        state = "Selected windows"
    return dict(day=facts["day"], elapsed=facts["elapsed"], scheduled=facts["scheduled"],
                complete=facts["complete"], status=state, usable=sum(usable), eligible=eligible,
                longest=max(usable, default=0), window_count=len(windows))


def session_parts(facts, spans, windows):
    day = date.fromisoformat(facts["day"])
    starts = [(day - timedelta(days=1), 18, 0), (day, 0, 0), (day, 4, 0),
              (day, 9, 30), (day, 16, 0), (day, 17, 0)]
    edges = [int(datetime.combine(d, time(h, m), TRADING_TZ).timestamp()) for d, h, m in starts]
    def overlap(a, b, start, end):
        return max(0, min(b, end) - max(a, start))
    rows = []
    for name, a, b in zip(("Evening", "Overnight", "US premarket", "US cash hours", "After cash close"), edges, edges[1:]):
        elapsed = sum(overlap(a, b, start, end) for start, end in facts["periods"])
        usable = sum(overlap(a, b, start, end) for start, end, _, status in spans if status == GOOD)
        eligible = sum(overlap(a, b, start, end) for start, end, _, _ in windows)
        rows.append(dict(name=name, start=a, end=b, elapsed=elapsed, usable=usable, eligible=eligible))
    return rows


def detail(facts, profile, lookback, horizon, section, offset):
    src = facts[profile]
    windows = decision_windows(src["spans"], lookback, horizon)
    excluded = [span for span in src["spans"] if span[3] != GOOD]
    # Partitioned windows are already chronological. Put the longest exclusions first.
    rows = windows if section == "windows" else sorted(excluded, key=lambda row: (row[0] - row[1], row[0]))
    return dict(**session_summary(facts, profile, windows), as_of=facts["as_of"], through=src["through"],
                errors=src["errors"], gap_count=len(excluded), parts=session_parts(facts, src["spans"], windows),
                total=len(rows), offset=offset, page_size=PAGE_SIZE,
                rows=[dict(start=a, end=b, contract=stream.partition("/")[0] or None, reason=REASONS[reason])
                      for a, b, stream, reason in rows[offset:offset + PAGE_SIZE]])


def _stop_child():
    with _lock:
        child = _job[1] if _job else None
    if child and child.poll() is None:
        child.terminate()


atexit.register(_stop_child)


def _collect(key, child):
    global _job
    try:
        try:
            stdout, _ = child.communicate(timeout=900)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise
        if child.returncode:
            raise ValueError("Coverage worker failed")
        facts = json.loads(stdout)
        if facts["day"] != key[2]:
            raise ValueError("Coverage date mismatch")
        with _lock:
            _remember(key, facts, monotonic())
            _failures.pop(key, None)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        LOG.warning("Daily MNQ coverage failed for %s (%s)", key[2], type(exc).__name__)
        with _lock:
            _failures[key] = monotonic() + 60
    finally:
        with _lock:
            _job = None


def _remember(key, facts, checked):
    # Short gaps in one capture share the same stream name.
    for profile in ("market", "worker"):
        for span in facts[profile]["spans"]:
            span[2], span[3] = sys.intern(span[2]), sys.intern(span[3])
    _days[key] = (checked, facts)
    _days.move_to_end(key)
    while len(_days) > _MAX_DAYS:
        _days.popitem(last=False)


def _start(key):
    global _job
    flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
    child = subprocess.Popen([sys.executable, "-B", "-m", "app.services.mnq_coverage_report", *key],
                             cwd=Path(__file__).resolve().parents[2], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=flags)
    _job = key, child
    threading.Thread(target=_collect, args=(key, child), daemon=True, name="MNQ-coverage").start()


def report(root, owner, day, profile, lookback, horizon, section, offset):
    from .probabilistic_shadow import scope_hash
    now = datetime.now(timezone.utc)
    today = trading_day_date(now)
    chosen = day or recent_sessions(today, 1)[0]
    previous = recent_sessions(chosen)
    dates = list(dict.fromkeys([chosen, *previous]))
    owner_hash = scope_hash(owner)
    keys = [(str(root), owner_hash, d.isoformat()) for d in dates]
    with _lock:
        missing = [key for key in keys if key not in _days]
    restored = [(key, saved_snapshot(*key)) for key in missing]
    with _lock:
        tick = monotonic()
        for key, facts in restored:
            if facts is not None and key not in _days:
                age = max(0, (now - datetime.fromisoformat(facts["finished_at"])).total_seconds())
                _remember(key, facts, tick - age)
        for key in list(_failures):
            if _failures[key] <= tick:
                del _failures[key]
        # Serve a prior snapshot during refresh. Finish the selected day first, then fill the comparison.
        due = []
        for key in keys:
            old = _days.get(key)
            unfinished = old and old[1]["elapsed"] and not old[1]["complete"]
            ttl = 120 if key[2] == today.isoformat() or unfinished else 6 * 3600
            if not old or tick - old[0] >= ttl:
                due.append(key)
        if _job is None:
            next_key = next((key for key in due if key not in _failures), None)
            if next_key:
                try:
                    _start(next_key)
                except OSError:
                    _failures[next_key] = tick + 60
        snapshots = {key[2]: _days[key][1] for key in keys if key in _days}
        failed = {key[2] for key in keys if key in _failures}
    selected = snapshots.get(chosen.isoformat())
    recent = []
    for d in previous:
        value = snapshots.get(d.isoformat())
        if value:
            recent.append(session_summary(value, profile, decision_windows(value[profile]["spans"], lookback, horizon)))
        else:
            recent.append(dict(day=d.isoformat(), status="Unavailable" if d.isoformat() in failed else "Preparing"))
    return dict(day=chosen.isoformat(), state="ready" if selected else "unavailable" if chosen.isoformat() in failed else "preparing",
                current=chosen == today, refreshing=bool(due), recent=recent,
                detail=detail(selected, profile, lookback, horizon, section, offset) if selected else None)


if __name__ == "__main__":
    if os.name != "nt":
        os.nice(8)
    print(json.dumps(build_snapshot(*sys.argv[1:4]), separators=(",", ":")))
