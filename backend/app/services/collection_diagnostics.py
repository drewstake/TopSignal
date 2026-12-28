"""Small numeric receipts drained by the existing owner-bound Context archive."""
from collections import deque
from email.utils import parsedate_to_datetime
import math
import re
import threading
import time

from .qqq_levels import wall_window


class Diagnostics:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = deque(maxlen=512)
        self.sequence = self.dropped = 0
        self.published = {}
        self.pressure_until = 0.
        self.stall_until = 0.

    def stall(self):
        with self.lock:
            self.stall_until = time.monotonic()+10
            self.pressure_until = max(self.pressure_until, self.stall_until)

    def recovering(self):
        return time.monotonic() < self.stall_until

    def event(self, route, reason, **values):
        # Local labels only. Never accept headers, paths, response text, exception
        # strings, or arbitrary dictionaries as values.
        fields = {k: v for k, v in values.items()
                  if type(v) in (int, float) and math.isfinite(v)}
        with self.lock:
            self.sequence += 1
            self.dropped += int(len(self.pending) == self.pending.maxlen)
            self.pending.append(dict(id=self.sequence, at=time.time(), route=route, reason=reason, **fields))

    def pressure(self, seconds=10):
        with self.lock:
            self.pressure_until = max(self.pressure_until, time.monotonic()+seconds)

    def publication(self, route, at):
        with self.lock:
            prior = self.published.get(route)
            self.published[route] = at
        # A scheduled pause between ETF sessions is not a provider outage.
        window = wall_window(at)
        gap = at-prior if window and prior and window[0] <= prior <= at else 0
        self.event(route, "published", gap_ms=round(gap*1000))

    def read(self):
        with self.lock:
            return list(self.pending), self.dropped

    def committed(self, through):
        with self.lock:
            while self.pending and self.pending[0]["id"] <= through:
                self.pending.popleft()


diagnostics = Diagnostics()


def error_fields(response):
    """Classify a denial locally. Even unknown provider codes stay private."""
    fields = {}
    try:
        date = parsedate_to_datetime(response.headers.get("Date"))
        fields["server_offset_ms"] = round(1000*(date.timestamp()-time.time()))
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        pass
    try:
        data = response.json()
        if isinstance(data, dict):
            message = " ".join(str(data.get(k, ""))[:256].lower()
                               for k in ("code", "error_code", "msg", "message", "error"))
            for name in ("timestamp", "signature", "nonce", "expired", "token", "app_key",
                         "not_subscribed", "invalid_symbol", "illegal_parameter"):
                if name in message.replace("-", "_"):
                    fields[name] = 1
                    break
    except (ValueError, TypeError, AttributeError):
        pass
    return fields


def outcome(label):
    if label in {"ok", "timeout", "transport", "invalid_json", "unavailable", "local_clock"}:
        return label
    return label if re.fullmatch(r"http_[1-5][0-9]{2}", label) else "unavailable"
