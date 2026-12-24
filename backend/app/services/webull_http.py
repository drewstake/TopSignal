"""Signed market reads. One recovery probe across the existing HTTP workers."""
from datetime import datetime, timezone
from functools import lru_cache
import threading
import time
from uuid import uuid4

import requests

from .collection_diagnostics import diagnostics, error_fields
from .webull_qqq import HOST, headers
from .webull_tape import FeedFailure, http_delay, load_config


class Access:
    """Share a credential generation, never an HTTP session or a streaming client."""
    def __init__(self, path, owner):
        self.path, self.owner = path, owner
        self.lock = threading.Lock()
        self.file_lock = threading.Lock()
        self.generation = self.denials = 0
        self.probing = False
        self.resume = self.check_at = 0.
        self.version = self.config = None

    def claim(self, ticket):
        # Called at admission. No file or network work under an endpoint lock.
        with self.lock:
            remaining = self.resume-time.monotonic()
            if remaining > 1:
                raise FeedFailure("auth_backoff", remaining)
            if remaining > 0 or self.probing:
                return max(.1, remaining)
            self.probing = bool(self.denials)
            ticket.append(self.generation)
            return 0.

    def credentials(self, generation):
        with self.file_lock:
            now = time.monotonic()
            if now >= self.check_at or not self.version or generation != self.version[0]:
                version = generation, self.path.stat().st_mtime_ns
                if version != self.version:
                    self.config = load_config(self.path, self.owner)
                    self.version = version
                self.check_at = now+5
            return self.config

    def complete(self, generation, status, retry):
        with self.lock:
            # A late success cannot clear a newer denial. Concurrent denials
            # for the same generation cause just one reload and one probe.
            if generation != self.generation:
                return max(retry, self.resume-time.monotonic()) if status == "http_401" else retry
            if status == "http_401":
                self.denials = min(7, self.denials+1)
                self.generation += 1
                retry = max(retry, (.5, 2, 5, 15, 30, 60, 120)[self.denials-1])
                self.resume = time.monotonic()+retry
                diagnostics.event("webull_auth", "denied", streak=self.denials, retry=retry)
            elif self.probing:
                if status == "ok":
                    diagnostics.event("webull_auth", "recovered", streak=self.denials)
                    self.denials = 0
                else:
                    self.resume = time.monotonic()+1
            self.probing = False
            return retry


@lru_cache(maxsize=2)
def market_config(path, owner):
    return Access(path, owner)


def get(http, stop, gate, cfg, endpoint, query, *, clock=None):
    access = cfg if isinstance(cfg, Access) else None
    for attempt in range(2):
        ticket = []
        guard = (lambda: access.claim(ticket)) if access else None
        if not gate.admit(stop, guard):
            raise FeedFailure("stopped")
        started = gate.clock()
        status, retry, fields = "unavailable", 0., {}
        try:
            config = access.credentials(ticket[0]) if access else cfg
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            signed = headers(config, query, stamp, uuid4().hex, path=endpoint)
            with http.get("https://"+HOST+endpoint, params=query, headers=signed,
                          timeout=(2, 4), allow_redirects=False) as response:
                if response.status_code != 200:
                    status = "http_"+str(int(response.status_code))
                    retry = http_delay(response.status_code, response.headers)
                    fields = error_fields(response)
                else:
                    try:
                        raw = response.json()
                    except ValueError:
                        status = "invalid_json"
                    else:
                        received = clock() if clock else time.time_ns()
                        status = "ok"
                        return raw, received, started
        except requests.RequestException as exc:
            status = "timeout" if isinstance(exc, requests.Timeout) else "transport"
            retry = .5
        finally:
            if access:
                retry = access.complete(ticket[0], status, retry)
            # Only a provider limit fences both partitions. A denied or slow
            # optional read must not suspend the protected QQQ partition.
            gate.finish(started, status, retry, **fields)
        transient = status in {"http_401", "http_408", "timeout", "transport"} or status.startswith("http_5")
        if attempt or not transient or retry > 1 or 60/gate.target > 1 or stop.wait(retry):
            raise FeedFailure(status, retry)
