"""Entry context from the existing, independently recorded, sealed heatmap."""
from base64 import b64decode
from time import monotonic

import numpy as np
from tools.depth_heatmap import INT32_NONE, read_heatmap

from .probabilistic_shadow import cache_root


def entry_tape(owner_hash, contract, cutoff):
    # Use only complete groups. Trades are grouped in 250 ms and book frames in 500 ms.
    end = int(cutoff * 2) * 500
    start = end - 30000
    raw = read_heatmap(cache_root() / "depth-heatmap-v1",
                       dict(owner_hash=owner_hash, contract_id=contract, data_live=False,
                            start_ms=start, end_ms=end, tier=0), now_ms=end, deadline=monotonic()+5)
    covered = any(left <= start and right >= end for left, right in raw["coverage"])
    gaps = [g for g in raw["gaps"] if g[1] > start and g[0] < end]
    complete = covered and not gaps and not raw.get("gaps_truncated", False) and not raw["trades_truncated"]
    result = dict(start=start/1000, end=end/1000, coverage="complete recorded window" if complete else "partial",
                  bid=None, ask=None, bid_size=None, ask_size=None, volume=None, delta=None,
                  unknown_volume=None, book_at=None, gaps=len(gaps))
    def col(group, key, dtype):
        return np.frombuffer(b64decode(group[key]), dtype=dtype)
    trades = raw["trades"]
    if (trades and int(trades["count"])) or complete:
        volumes = col(trades,"volume","<f4") if trades else np.array([])
        sides = col(trades,"side","u1") if trades else np.array([])
        result.update(volume=float(volumes.sum()), delta=float(volumes[sides==1].sum()-volumes[sides==2].sum()),
                      unknown_volume=float(volumes[sides==0].sum()))
    frames = raw["frames"]
    if frames and int(frames["count"]):
        at = raw["time_origin_ms"] + int(col(frames,"time","<u4")[-1])
        bid, ask = int(col(frames,"best_bid","<i4")[-1]), int(col(frames,"best_ask","<i4")[-1])
        count = int(col(frames,"level_count","<u2")[-1])
        if (0 < end-at <= 2000 and count and bid != INT32_NONE and ask != INT32_NONE and ask > bid
                and not any(g[0] < end and g[1] > at for g in gaps)):
            qty = col(frames,"qty","<f4")[-count:]
            side = col(frames,"side","u1")[-count:]
            result.update(book_at=at/1000, bid=bid*raw["tick_size"], ask=ask*raw["tick_size"],
                          bid_size=float(qty[side==1].sum()), ask_size=float(qty[side==2].sum()))
    return result
