"""Short-lived active futures discovery for chart requests only."""
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone
import re
from threading import Lock
from time import monotonic

from .trading_day import trading_day_date


class Discovery:
    def __init__(self, capacity=128, ttl=60, clock=monotonic):
        self.cache = OrderedDict()
        self.capacity, self.ttl, self.clock = capacity, ttl, clock
        self.lock = Lock()
        self.pending = {}

    def clear(self):
        with self.lock:
            self.pending.clear()
            self.cache.clear()

    def search(self, identity, root, live, fetch, *, chart, now=None):
        # Never guess an active delivery from a partial or free-text search.
        if root not in {"MNQ", "MES", "NQ", "ES"}:
            return fetch()
        day = trading_day_date(now or datetime.now(timezone.utc))
        key = identity, root, live
        with self.lock:
            stamp = self.clock()
            hit = self.cache.get(key)
            if chart and hit and stamp < hit[0] and day == hit[1]:
                self.cache.move_to_end(key)
                return deepcopy(hit[2])
            ticket = self.pending[key] = object()
        # All execution/roll lookups bypass cache. A fresh observation supersedes
        # an outstanding fetch, including an empty or ambiguous active set.
        try:
            rows = fetch()
        except Exception:
            with self.lock:
                if self.pending.get(key) is ticket:
                    del self.pending[key]
                    self.cache.pop(key, None)
            raise
        active = [r for r in rows if r.get("active_contract") is True]
        valid = len(active) == 1 and re.fullmatch(rf"CON\.F\.US\.{root}\.[HMUZ]\d{{2}}", active[0]["id"])
        with self.lock:
            if self.pending.get(key) is not ticket:
                return rows
            del self.pending[key]
            self.cache.pop(key, None)
            if valid and len(rows) <= 64:
                self.cache[key] = stamp+self.ttl, day, deepcopy(rows)
                if len(self.cache) > self.capacity:
                    self.cache.popitem(last=False)
        return rows


discovery = Discovery()
