"""Session-local, display-only last observations. Never fed back into the live book."""
from bisect import bisect_left
from datetime import datetime
from math import isfinite

from .trading_day import trading_day_bounds_utc, trading_day_date

LIVE_LIMIT = 100
TICK = .25  # MNQ, NQ and MES
SIDE_LIMIT = 16_384


def micros(at: datetime) -> int:
    return round(at.timestamp() * 1_000_000)


def valid_price(price):
    return type(price) in (int, float) and 0 < price < 1e7 and price % TICK == 0


class Side:
    """Signed prices put the touch first on both sides. Only the prefix is live."""

    def __init__(self, sign, changed):
        self.sign = sign
        self.changed = changed
        self.keys = []
        self.levels = {}  # signed price -> immutable (quantity, provider microseconds)
        self.live = 0
        self.best = None
        self.edge_seen = False
        self.incoming = set()

    def remove(self, index):
        key = self.keys.pop(index)
        del self.levels[key]
        self.incoming.discard(key)
        if index < self.live:
            self.live -= 1
        self.changed(key)

    def through(self, price, at):
        # At the trade price a partial fill may leave resting size. Only a
        # strictly worse execution proves that a level was crossed.
        stop = bisect_left(self.keys, price * self.sign)
        for i in range(stop - 1, -1, -1):
            if self.levels[self.keys[i]][1] <= at:
                self.remove(i)

    def reconcile(self):
        # Positive updates may temporarily overfill the provider book before
        # the corresponding deletions. Only still-observed rows can fill
        # vacancies. Evicted and restored rows never participate.
        while self.incoming and self.live < LIVE_LIMIT:
            key = min(self.incoming)
            self.incoming.remove(key)
            i = bisect_left(self.keys, key)
            # The newly covered interval replaces its old tail, including holes.
            while i > self.live:
                i -= 1
                self.remove(i)
            self.live += 1
            self.changed(key)
        # ProjectX starts with deltas. The window can already span all 100
        # ticks before quiet interior prices have sent their first update.
        if not self.edge_seen and self.live > 1:
            self.edge_seen = self.keys[self.live - 1] - self.keys[0] >= (LIVE_LIMIT - 1) * TICK

    def depth(self, price, size, at, *, best=False, prior_missing=False):
        key = self.sign * price
        previous = self.levels.get(key)
        if previous and previous[1] > at:
            return
        if best:
            if prior_missing and self.best in self.levels and self.best != key:
                self.remove(bisect_left(self.keys, self.best))
            self.best = key if size else None
            if size:
                self.through(price, at)

        i = bisect_left(self.keys, key)
        if not size:
            if not previous:
                return
            # ProjectX also sends zero for the outer price displaced by
            # another level. It can arrive just before or after the insertion.
            self.incoming.discard(key)
            if not best and i == self.live - 1 and i > 0 and self.edge_seen:
                self.live -= 1
                self.changed(key)
            elif i < self.live or best:
                self.remove(i)
            self.reconcile()
            return

        if i >= self.live:
            self.incoming.add(key)
        elif not previous:
            if self.live < LIVE_LIMIT:
                self.live += 1
            else:
                self.incoming.add(self.keys[LIVE_LIMIT-1])
                self.changed(self.keys[LIVE_LIMIT-1])
        if not previous:
            self.keys.insert(i, key)
        self.levels[key] = (size, at)
        self.changed(key)
        if len(self.keys) > SIDE_LIMIT:
            self.remove(SIDE_LIMIT)
        self.reconcile()

    def rows(self, keys):
        edge = self.keys[self.live - 1] if self.live else None
        for key in keys:
            size, stamp = self.levels.get(key, (0, 0))
            yield (key * self.sign, size, stamp // 1000, bool(size and edge is not None and key <= edge))


class Profile:
    def __init__(self, contract, now):
        self.contract = contract
        self.readers = set()
        self.revision = 0
        self.start = self.end = 0
        self.roll(now)

    def roll(self, now):
        at = micros(now)
        if at < self.end:
            return
        start, end = trading_day_bounds_utc(trading_day_date(now))
        self.start, self.end = micros(start), micros(end) + 1
        self.bids, self.asks = Side(-1, self.changed), Side(1, self.changed)
        self.timestamp = 0
        self.last_trade = None
        self.reset()

    def reset(self):
        # An intraday reset or connection loss withdraws confirmation only.
        self.bids.live = self.asks.live = self.timestamp = 0
        self.bids.best = self.asks.best = None
        for levels in (self.bids, self.asks):
            levels.incoming.clear()
            levels.edge_seen = False
        self.revision += 1
        for reader in self.readers:
            reader.reset = True

    def changed(self, key):
        self.revision += 1
        for reader in self.readers:
            if not reader.reset:
                reader.pending.add(key)
                if len(reader.pending) > 2 * SIDE_LIMIT:
                    reader.reset = True

    def apply(self, side, price, size, stamp, now, **quote):
        self.roll(now)
        at = micros(stamp)
        if (not self.start <= at < self.end or at > micros(now) + 1_000_000
                or not valid_price(price) or not isfinite(size) or not 0 <= size <= 1e9):
            return
        if side == "trade":
            if size > 0:
                self.bids.through(price, at)
                self.asks.through(price, at)
                self.bids.reconcile()
                self.asks.reconcile()
                if not self.last_trade or at >= self.last_trade[1]:
                    self.last_trade = price, at
            return

        levels = self.bids if side == "bid" else self.asks
        if self.last_trade and size and at < self.last_trade[1] and (price-self.last_trade[0])*levels.sign < 0:
            return
        self.timestamp = max(at, self.timestamp)
        levels.depth(price, size, at, **quote)

    def checkpoint(self):
        # Values are immutable. Serialize and flush these copies off the hub loop.
        return dict(start=self.start, bids=list(self.bids.levels.items()), asks=list(self.asks.levels.items()))

    def restore(self, data, now):
        if data["start"] != self.start:
            return
        for name, side in (("bids", self.bids), ("asks", self.asks)):
            if len(data[name]) > SIDE_LIMIT:
                raise ValueError("Oversized resting side")
            for key, (size, at) in data[name]:
                if (not valid_price(key * side.sign) or type(size) not in (int, float) or not 0 < size <= 1e9
                        or type(at) is not int or not self.start <= at <= micros(now) + 1_000_000):
                    raise ValueError("Invalid resting level")
                side.levels[key] = (size, at)
            side.keys = sorted(side.levels)


class Changes:
    """One bounded set per viewer. A slow client gets the latest value per price."""

    def __init__(self, profile):
        self.profile = profile
        self.pending = set()
        self.reset = True
        profile.readers.add(self)

    def close(self):
        self.profile.readers.discard(self)

    def take(self):
        if not self.reset and not self.pending:
            return None
        profile = self.profile
        data = dict(contract_id=profile.contract, start_ms=profile.start // 1000,
                    timestamp_ms=profile.timestamp // 1000, reset=self.reset)
        for name, side in (("bids", profile.bids), ("asks", profile.asks)):
            keys = side.keys if self.reset else (k for k in self.pending if k * side.sign > 0)
            data[name] = list(side.rows(keys))
        self.pending.clear()
        self.reset = False
        return data
