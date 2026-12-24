"""Read-only Public Individual API client for one personal QQQ collector."""
import asyncio
from dataclasses import replace
from datetime import date
from email.utils import parsedate_to_datetime
import re
import threading
import time

import requests

from .collection_diagnostics import error_fields
from .qqq_health import public, public_account
from .qqq_levels import expirations, parse_chain, spot_quote, trading

INSTRUMENT = {"symbol": "QQQ", "type": "EQUITY"}
API = "https://api.public.com/"
TOKEN = "userapiauthservice/personal/access-tokens"
ACCOUNTS = "userapigateway/trading/account"
SPACING = .15  # at most seven starts in a rolling second


class FeedError(Exception):
    def __init__(self, reason, retry=0, *, status=None, fields=None):
        super().__init__(reason)
        self.retry = retry
        self.status = status
        self.fields = fields or {}


class AccessError(FeedError):
    pass


class TransportError(FeedError):
    pass


class ChainBatch(dict):
    """Receipt clocks are per HTTP response, independent of parsing and publication."""
    def __init__(self):
        super().__init__()
        self.receipts = {}
        self.repairs = 0
        self.interrupted = False


def retry_delay(header):
    try:
        return max(1, int(header))
    except (TypeError, ValueError):
        try:
            return max(1, parsedate_to_datetime(header).timestamp()-time.time())
        except (TypeError, ValueError, OverflowError):
            return 10


_local = threading.local()


def _fetch(path, payload, token):
    # Each pool thread reuses its TLS connection. Never forward a bearer on redirects
    # or expose paths, exceptions, provider messages or response bodies to clients.
    if not hasattr(_local, "http"):
        _local.http = requests.Session()
        _local.http.trust_env = False
    headers = {"Authorization": "Bearer "+token} if token else {}
    try:
        with _local.http.request("GET" if payload is None else "POST", API+path,
                                 headers=headers, json=payload, allow_redirects=False,
                                 timeout=(3, 4)) as response:
            if response.status_code != 200:
                status = response.status_code
                fields = error_fields(response)
                if status == 429:
                    raise FeedError("Public rate limit", retry_delay(response.headers.get("Retry-After")),
                                    status=status, fields=fields)
                if status in (401, 403):
                    raise AccessError("Public access unavailable", status=status, fields=fields)
                error = TransportError if status >= 500 else FeedError
                raise error("Public data unavailable", status=status, fields=fields)
            return response.json()
    except (ValueError, requests.RequestException):
        raise TransportError("Public connection interrupted") from None


class PublicQQQ:
    def __init__(self, secret, fetch=_fetch):
        self.secret = secret
        self.fetch = fetch
        self.token = self.path = None
        self.renew = self.next_request = self.refresh_dates = 0
        self.dates = []
        self.pacer = asyncio.Lock()
        self.paused = None
        self.retry_at = 0.
        self.throttles = 0
        self.front_ms = None
        self.repairs = 0

    async def request(self, path, payload=None, *, front=False, timed=False, batch=None, research=None,
                      available=None):
        route = {TOKEN: "token", ACCOUNTS: "accounts"}.get(path) or {
            "option-expirations": "expirations", "quotes": "quotes", "option-chain": "chains",
        }[path.rsplit("/", 1)[-1]]
        meter = public[route] if research is None else research
        if research is not None and (self.pacer.locked() or time.perf_counter() < self.next_request):
            return None  # Research never queues ahead of the QQQ sweep.
        async with self.pacer:
            while (delay := self.next_request-time.perf_counter()) > 0:
                await asyncio.sleep(delay)
            if self.paused:
                raise self.paused
            if not trading(time.time()):
                raise FeedError("Options session ended")
            started = None
            token = self.token

            def call():
                nonlocal started
                # The pool may have been busy when another route received a
                # 429 or the trading session ended. Do not start a queued call.
                if self.paused:
                    raise self.paused
                if batch is not None and batch.interrupted:
                    raise TransportError("Public sweep interrupted")
                if not trading(time.time()):
                    raise FeedError("Options session ended")
                if available and not available():
                    return None
                stamp = time.monotonic()
                meter.start(stamp)
                public_account.start(stamp)
                # Advance the deadline at the transport handoff. Pool delay,
                # metering and waking another thread must not consume the gap.
                self.next_request = time.perf_counter()+SPACING
                started = stamp
                return self.fetch(path, payload, token), time.time_ns()

            task = asyncio.create_task(asyncio.to_thread(call))
            try:
                # Keep FIFO admission until the worker sets its deadline. A
                # response can finish sooner, and a slow one can stay in flight.
                while started is None and not task.done():
                    await asyncio.wait((task,), timeout=SPACING)
            except asyncio.CancelledError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            if started is None:
                return await task  # Re-raise a pre-dispatch failure without counting a start.
        try:
            response, received = await task
            meter.finish(started)
            if research is None and not self.paused:
                self.throttles = 0
            if front:
                self.front_ms = round(1000*(time.monotonic()-started))
            return (response, received) if timed else response
        except FeedError as exc:
            label = "http_"+str(exc.status) if exc.status else "http_429" if exc.retry else "unavailable"
            if research is not None and not exc.retry:
                meter.finish(started, label, **exc.fields)
                raise
            if exc.retry:
                self.throttles = min(7, self.throttles+1)
                exc.retry = max(exc.retry, 2**self.throttles)
            meter.finish(started, label, exc.retry, **exc.fields)
            self.retry_at = max(self.retry_at, time.monotonic()+exc.retry)
            if isinstance(exc, AccessError):
                self.renew = 0
            if exc.retry or self.renew == 0:
                self.paused = exc
            raise
        except Exception:
            meter.finish(started, "unavailable")
            raise

    async def connect(self):
        if time.monotonic() < self.retry_at:
            raise FeedError("Public rate limit", self.retry_at-time.monotonic())
        self.paused = None
        if time.monotonic() < self.renew:
            return
        self.token = None
        auth = await self.request(TOKEN, {"secret": self.secret, "validityInMinutes": 60})
        self.token = auth["accessToken"]
        if not isinstance(self.token, str) or not self.token:
            raise FeedError("Public access unavailable")
        accounts = (await self.request(ACCOUNTS))["accounts"]
        ids = [a["accountId"] for a in accounts if a.get("accountType") == "BROKERAGE"]
        if len(ids) != 1 or not re.fullmatch(r"[a-zA-Z0-9_-]+", ids[0]):
            raise FeedError("A unique Public brokerage account is required")
        self.path = "userapigateway/marketdata/"+ids[0]+"/"
        self.renew = time.monotonic()+55*60

    async def active(self):
        await self.connect()
        if time.monotonic() >= self.refresh_dates:
            data = await self.request(self.path+"option-expirations", dict(instrument=INSTRUMENT))
            if data["baseSymbol"] != "QQQ" or not 0 < len(data["expirations"]) <= 150:
                raise FeedError("Invalid QQQ expiration list")
            self.dates = [date.fromisoformat(d) for d in data["expirations"]]
            self.refresh_dates = time.monotonic()+300
        days = expirations(self.dates, time.time())["all"]
        if not days:
            self.refresh_dates = 0
            raise FeedError("No active QQQ expirations")
        return days

    async def chain(self, day, batch, *, front=False):
        data, received = await self.request(self.path+"option-chain",
                                            dict(instrument=INSTRUMENT, expirationDate=day.isoformat()),
                                            front=front, timed=True, batch=batch)
        parsed = await asyncio.to_thread(parse_chain, data, day)
        if int(time.time()*1e9) < received:
            # A coarse Windows tick can round the float cutoff below the
            # exact receipt. Wait one tick and keep the strict as-of gate.
            await asyncio.sleep(.02)
        batch[day] = parsed
        batch.receipts[day] = received

    async def chains(self, days, *, separate_front=False):
        # Reserve a slot for the independent same-day request. The shared
        # account pacer also covers the fallback quote and retries.
        start = time.monotonic()
        if not separate_front:
            self.front_ms = None
        days = sorted(days, reverse=True)
        slots = asyncio.Semaphore(3 if separate_front else 4)
        chains = ChainBatch()
        unavailable = 0

        async def chain(day):
            nonlocal unavailable
            async with slots:
                # Do not queue 30 timeouts during an outage. The independently
                # paced 0DTE request is still allowed unless the account paused.
                if chains.interrupted:
                    return
                try:
                    await self.chain(day, chains, front=not separate_front and day == days[-1])
                except TransportError:
                    unavailable += 1
                    if separate_front and not chains and unavailable >= 3:
                        chains.interrupted = True
                    raise

        await asyncio.gather(*(chain(d) for d in days), return_exceptions=True)
        if self.paused and not (separate_front and chains):
            raise self.paused
        # Repair at most two isolated holes, nearest first. Don't amplify an
        # outage, retry an access denial or race the next scheduled sweep.
        missing = sorted(set(days)-chains.keys())
        self.repairs = 0
        if (not self.paused and not chains.interrupted and chains
                and 0 < len(missing) <= (1 if separate_front else 2) and time.monotonic()-start < 6):
            for day in missing:
                try:
                    if time.monotonic()-start >= 7:
                        break
                    await chain(day)
                    self.repairs += 1
                    chains.repairs += 1
                except (FeedError, ValueError, TimeoutError, TypeError, KeyError):
                    if self.paused and not separate_front:
                        raise self.paused
                    break
        if not chains:
            raise FeedError("QQQ chains unavailable")
        return chains

    async def spot(self):
        data, received = await self.request(self.path+"quotes", dict(instruments=[INSTRUMENT]), timed=True)
        return replace(spot_quote(data["quotes"][0], time.time()), received=received/1e9)
