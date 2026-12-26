"""Price profiles from sealed provider-time minutes and a disjoint live tail."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
import sqlite3
from threading import BoundedSemaphore
from time import monotonic, time

from tools import depth_heatmap as heat
from .liquidity_heatmap_history import heatmap_cache_root
from .probabilistic_shadow import scope_hash
from .trading_day import TRADING_TZ, futures_holiday_schedule

MINUTE = 60_000
_readers = BoundedSemaphore(1)


def bounds(start, symbol):
    day = datetime.fromtimestamp(start/1000, timezone.utc).astimezone(TRADING_TZ).date()+timedelta(days=1)
    holiday = futures_holiday_schedule(day, symbol=symbol)
    end = start+22*3_600_000  # 16:00 ET
    if holiday and holiday.full_close:
        return start, start
    if holiday and holiday.early_close:
        end = min(end, int(datetime.combine(day, holiday.early_close, TRADING_TZ).timestamp()*1000))
    return min(end, start+930*MINUTE), end


def _load(path, contract, result, now):
    deadline = monotonic()+4
    start = result["start"]
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.4)) as db:
        db.execute("BEGIN")
        db.set_progress_handler(lambda: int(monotonic() > deadline), 1000)
        if db.execute("SELECT value FROM meta WHERE key='derived_version'").fetchone() != (heat.DERIVED_VERSION,):
            raise ValueError("Wrong derivation")
        rows = db.execute("SELECT id,capture_id,start_ms,end_ms,gaps,notes FROM chunks WHERE "
                          "contract_id=? AND data_live=0 ORDER BY start_ms,capture_id,first_index LIMIT 8001",
                          (contract,)).fetchall()
        if len(rows) > 8000:
            raise ValueError("Chunk budget")
        if not rows:
            return result
        # Do not retire a live minute until the recorder has also sealed the
        # late-receipt allowance. A still later print marks its minute partial.
        # Chunk end includes the final 500 ms frame, even when only its
        # leading edge is covered by receipts.
        sealed = max(r[3] for r in rows) - heat.FRAME_MS
        cut = min(min(now, sealed)-heat.PROFILE_SETTLE_MS,
                  heat.session_close_ms(start)) // MINUTE * MINUTE
        if cut <= start:
            return result
        intervals = [(start, result["regular"]), (result["regular"], result["end"]),
                     (result["anchor"], heat.session_close_ms(start))]
        gaps = []
        last, capture = start, None
        bins = [Counter(), Counter(), Counter()]
        budget = 64*1024**2
        tick = float(heat.tick_size_for(contract))
        for chunk, run, lo, hi, holes, notes in rows:
            if monotonic() > deadline or hi < lo:
                raise ValueError("Invalid or slow history")
            if capture and run != capture and lo < last:
                raise ValueError("Overlapping captures")
            if lo-last > 5000:
                gaps.append((last,lo))
            if capture and run != capture:
                gaps.append((last,lo+1))
            last, capture = max(last,hi), run
            gaps.extend((a,b+1) for a,b,*_ in json.loads(holes))
            if json.loads(notes):
                gaps.append((lo,hi+1))
            blob = db.execute("SELECT data FROM tier_data WHERE chunk_id=? AND kind=?",
                              (chunk, heat.PROFILE_KIND)).fetchone()
            if not blob:
                # Older heatmaps can silently mix receipt and provider clocks.
                # Retain the tape from session start instead of joining them.
                return result
            budget -= len(blob[0])
            if budget < 0:
                raise ValueError("Profile budget")
            meta, columns = heat.unpack(blob[0])
            if meta.get("kind") != heat.PROFILE_KIND:
                raise ValueError("Wrong profile clock")
            gaps.extend((bucket*MINUTE, (bucket+1)*MINUTE) for bucket in columns["uncertain"])
            for bucket, price, volume in zip(columns["bucket"], columns["tick"], columns["volume"], strict=True):
                at = bucket*MINUTE
                if not start <= at < cut:
                    continue
                if price <= 0 or not math.isfinite(volume) or volume <= 0:
                    raise ValueError("Invalid trade")
                for i,(a,b) in enumerate(intervals):
                    if a <= at < b:
                        bins[i][price*tick] += volume
        if sum(map(len,bins)) > 24000:
            raise ValueError("Profile size")
        result.update(cut=cut, overnight=sorted(bins[0].items()), day=sorted(bins[1].items()),
                      weighted=sum(px*size for px,size in bins[2].items()), volume=sum(bins[2].values()),
                      partial=[any(lo < min(cut,b) and hi > a for lo,hi in gaps) for a,b in intervals])
        return result


def references(owner, contract, anchor_minute):
    now = int(time()*1000)
    start = heat.session_start_ms(now)
    regular, end = bounds(start, contract)
    result = dict(contract=contract, start=start, cut=start, anchor=start+anchor_minute*MINUTE,
                  regular=regular, end=end, partial=[False]*3, overnight=[], day=[], weighted=0, volume=0)
    cache = heatmap_cache_root()
    path = heat.owner_dir(cache, scope_hash(str(owner))) / "sessions" / f"{heat.session_key(start)}.sqlite3"
    if not heat.CONTRACT_RE.fullmatch(contract) or not path.is_file():
        return result
    if not _readers.acquire(blocking=False):
        raise TimeoutError
    try:
        heat.safe_path(path, cache)
        return _load(path, contract, result, now)
    finally:
        _readers.release()
