"""Deadline-bound urllib transport; no broker I/O outlives the calling thread."""
from __future__ import annotations

from contextlib import contextmanager
from functools import partial
from http.client import HTTPConnection, HTTPSConnection, IncompleteRead
from io import BytesIO
from select import select
import socket
from threading import BoundedSemaphore, Event, Lock, Thread, Timer
from time import monotonic
from urllib import error, request


# OS name resolution cannot be interrupted portably. Only resolution runs in
# background threads, with no queue and a process-wide bound. An expired caller
# never consumes a late DNS result or connects/sends from the resolver thread.
_DNS_SLOTS = BoundedSemaphore(4)


def _close_socket(sock: socket.socket) -> None:
    try:
        # close() alone does not interrupt a read through HTTPResponse.makefile.
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        sock.close()


class RequestDeadline:
    def __init__(self, seconds: float):
        self.expires_at = monotonic() + seconds
        self.read_connect_fallback = False
        self._lock = Lock()
        self._sockets: list[socket.socket] = []
        self._closed = False
        self._timer: Timer | None = None

    @property
    def expired(self) -> bool:
        # Once the timer has interrupted the sockets the deadline is spent,
        # even if a coarse clock (Windows' 15.6 ms monotonic tick) still reads
        # just short of expires_at. Without this an interrupted read was
        # misreported as a 502 network error instead of a 504 timeout.
        return self._closed or monotonic() >= self.expires_at

    def remaining(self) -> float:
        remaining = self.expires_at - monotonic()
        if remaining <= 0 or self._closed:
            raise TimeoutError("ProjectX total request deadline exceeded")
        return remaining

    def register(self, sock: socket.socket) -> None:
        with self._lock:
            if self._closed or self.expired:
                _close_socket(sock)
                raise TimeoutError("ProjectX total request deadline exceeded")
            self._sockets.append(sock)
            if self._timer is None:
                self._timer = Timer(self.remaining(), self._interrupt)
                self._timer.name = "projectx-request-deadline"
                self._timer.daemon = True
                self._timer.start()

    def _interrupt(self) -> None:
        with self._lock:
            self._closed = True
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            _close_socket(sock)

    def release(self, sock):
        """Transfer a fully consumed connection out of this request's timer."""
        with self._lock:
            self.remaining()
            self._sockets.remove(sock)

    def __enter__(self) -> RequestDeadline:
        return self

    def __exit__(self, *_args) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join()
        self._interrupt()

    def resolve(self, host: str, port: int) -> list:
        slots = _DNS_SLOTS
        if not slots.acquire(timeout=self.remaining()):
            raise TimeoutError("ProjectX DNS deadline exceeded")
        ready = Event()
        result: list = []
        failures: list[Exception] = []

        def resolve_only() -> None:
            try:
                result.extend(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
            except Exception as exc:
                failures.append(exc)
            finally:
                slots.release()
                ready.set()

        resolver = Thread(target=resolve_only, name="projectx-dns", daemon=True)
        try:
            resolver.start()
        except BaseException:
            slots.release()
            raise
        if not ready.wait(self.remaining()):
            raise TimeoutError("ProjectX DNS deadline exceeded")
        self.remaining()  # A late DNS answer must never result in a connection.
        if failures:
            raise failures[0]
        if not result:
            raise OSError("ProjectX DNS returned no addresses")
        return result

    def connect(self, address, timeout=None, source_address=None) -> socket.socket:
        host, port = address
        last_error = None
        addresses = self.resolve(host, port)
        # Only a scoped read can reserve time for a second TCP handshake.
        # The first socket is closed before the next starts. No HTTP bytes
        # have been sent and both attempts share the original deadline.
        reserve = self.read_connect_fallback and self.remaining() >= 2
        if reserve and len(addresses) == 1:
            addresses = [addresses[0], addresses[0]]
        for index, (family, kind, protocol, _, destination) in enumerate(addresses):
            remaining = self.remaining()
            sock = socket.socket(family, kind, protocol)
            try:
                self.register(sock)
                sock.settimeout(min(3., remaining/2) if reserve and index == 0 else self.remaining())
                if source_address:
                    sock.bind(source_address)
                sock.connect(destination)
                sock.settimeout(self.remaining())
                return sock
            except OSError as exc:
                last_error = exc
                _close_socket(sock)
                self.remaining()
        raise last_error or OSError("ProjectX connection failed")


class _DeadlineHTTPConnection(HTTPConnection):
    def __init__(self, *args, deadline: RequestDeadline, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = deadline.connect


class _DeadlineHTTPSConnection(HTTPSConnection):
    def __init__(self, *args, deadline: RequestDeadline, **kwargs):
        super().__init__(*args, **kwargs)
        self._deadline = deadline
        self._create_connection = deadline.connect

    def connect(self):
        # Preserve stdlib proxy CONNECT, certificate/hostname verification and
        # SNI, but register the SSL socket before its first blocking handshake.
        HTTPConnection.connect(self)
        self.sock = self._context.wrap_socket(
            self.sock,
            server_hostname=self._tunnel_host or self.host,
            do_handshake_on_connect=False,
        )
        self._deadline.register(self.sock)
        self.sock.settimeout(self._deadline.remaining())
        self.sock.do_handshake()
        self._deadline.remaining()

    def reuse(self, deadline):
        self._deadline = deadline
        self._create_connection = deadline.connect
        deadline.register(self.sock)
        self.sock.settimeout(deadline.remaining())


class WorkerReadConnection:
    """One idle HTTPS connection per worker. Never cache a response or retry I/O."""

    def __init__(self):
        self._idle = None
        self._lock = Lock()

    def _swap(self, value=None):
        with self._lock:
            old, self._idle = self._idle, value
        return old

    def close(self):
        idle = self._swap()
        if idle:
            idle[0].close()

    @contextmanager
    def open(self, req, scope, deadline, error_limit):
        # Checkout removes the socket before any I/O. Each request still owns
        # its entire deadline, including token acquisition and response reads.
        key = (scope, req.host)
        idle = self._swap()
        conn = None
        try:
            if idle:
                conn, prior, created, used = idle
                now = monotonic()
                # Readability while idle indicates pending data or a closed
                # peer. Discard it before sending anything on this request.
                if (prior != key or now - used >= 12 or now - created >= 60
                        or not conn.sock or conn.sock.pending() or select([conn.sock], [], [], 0)[0]):
                    conn.close()
                    conn = None
                else:
                    conn.reuse(deadline)
            if conn is None:
                created = monotonic()
                conn = _DeadlineHTTPSConnection(req.host, deadline=deadline, timeout=deadline.remaining())
            deadline.remaining()
            headers = dict(req.header_items())
            headers.setdefault("User-Agent", "Python-urllib/" + request.__version__)
            conn.request(req.get_method(), req.selector, req.data, headers)
            with conn.getresponse() as response:
                if response.status != 200:
                    # Same bounded error handling as urllib, no redirects.
                    raise error.HTTPError(req.full_url, response.status, response.reason,
                                          response.headers, BytesIO(response.read(error_limit)))
                yield response
                if response.length:
                    raise IncompleteRead(b"", response.length)
                if (not response.will_close and conn.sock and response.isclosed()
                        and (response.chunked or response.length == 0)):
                    deadline.release(conn.sock)
                    previous = self._swap((conn, key, created, monotonic()))
                    conn = None
                    if previous:
                        previous[0].close()
        finally:
            if conn:
                conn.close()


class DeadlineHTTPHandler(request.HTTPHandler):
    def __init__(self, deadline: RequestDeadline):
        super().__init__()
        self.deadline = deadline

    def http_open(self, req):
        return self.do_open(partial(_DeadlineHTTPConnection, deadline=self.deadline), req)


class DeadlineHTTPSHandler(request.HTTPSHandler):
    def __init__(self, deadline: RequestDeadline):
        super().__init__()
        self.deadline = deadline

    def https_open(self, req):
        return self.do_open(
            partial(_DeadlineHTTPSConnection, deadline=self.deadline), req, context=self._context,
        )
