"""Coordinate dashboard account discovery within the API process."""
from concurrent.futures import Future
from threading import Lock
from time import monotonic
from typing import Callable

from .projectx_client import ProjectXClientError


class AccountRefreshRequests:
    def __init__(self):
        self._lock = Lock()
        self._pending: dict[str, Future] = {}
        self._retry_at: dict[str, float] = {}

    def run(self, owner: str, refresh: Callable[[], list]) -> list:
        with self._lock:
            remaining = self._retry_at.get(owner, 0) - monotonic()
            if remaining > 0:
                raise ProjectXClientError("ProjectX account search is rate limited.",
                                          status_code=429, retry_after_seconds=remaining)
            self._retry_at.pop(owner, None)
            pending = self._pending.get(owner)
            leader = pending is None
            if leader:
                pending = self._pending[owner] = Future()
        if not leader:
            return pending.result()
        try:
            result = refresh()
            pending.set_result(result)
            return result
        except BaseException as exc:
            if isinstance(exc, ProjectXClientError) and exc.status_code == 429:
                with self._lock:
                    self._retry_at[owner] = monotonic() + max(60, exc.retry_after_seconds or 0)
            pending.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._pending[owner]
