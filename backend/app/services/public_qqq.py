"""Read-only Public Individual API client for one personal QQQ collector."""
import asyncio
from datetime import date
from email.utils import parsedate_to_datetime
import re
import threading
import time

import requests

from .qqq_levels import expirations, parse_chain, spot_quote, trading

INSTRUMENT = {"symbol": "QQQ", "type": "EQUITY"}
API = "https://api.public.com/"
TOKEN = "userapiauthservice/personal/access-tokens"
ACCOUNTS = "userapigateway/trading/account"
SPACING = .15  # at most seven starts in a rolling second


class FeedError(Exception):
    def __init__(self, reason, retry=0):
        super().__init__(reason)
        self.retry = retry


class AccessError(FeedError):
    pass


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
            if response.status_code == 429:
                raise FeedError("Public rate limit", retry_delay(response.headers.get("Retry-After")))
            if response.status_code in (401, 403):
                raise AccessError("Public access unavailable")
            if response.status_code != 200:
                raise FeedError("Public data unavailable")
            return response.json()
    except (ValueError, requests.RequestException):
        raise FeedError("Public connection interrupted") from None


class PublicQQQ:
    def __init__(self, secret, fetch=_fetch):
        self.secret = secret
        self.fetch = fetch
        self.token = self.path = None
        self.renew = self.next_request = self.refresh_dates = 0
        self.dates = []
        self.pacer = asyncio.Lock()
        self.paused = None
        self.front_ms = None

    async def request(self, path, payload=None, *, front=False):
        async with self.pacer:
            await asyncio.sleep(max(0., self.next_request-time.monotonic()))
            if self.paused:
                raise self.paused
            if not trading(time.time()):
                raise FeedError("Options session ended")
            # Below Public's account-wide 10 requests/second, including retries.
            self.next_request = time.monotonic()+SPACING
        try:
            # Time through JSON decoding, excluding rate-limit wait and chain analysis.
            started = time.monotonic()
            response = await asyncio.to_thread(self.fetch, path, payload, self.token)
            if front:
                self.front_ms = round(1000*(time.monotonic()-started))
            return response
        except FeedError as exc:
            if isinstance(exc, AccessError):
                self.renew = 0
            if exc.retry or self.renew == 0:
                self.paused = exc
            raise

    async def connect(self):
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

    async def chains(self, days):
        # Leave room for a timed equity quote on the same rate limiter.
        start = time.monotonic()
        self.front_ms = None
        days = sorted(days, reverse=True)
        slots = asyncio.Semaphore(4)
        async def chain(day):
            async with slots:
                data = await self.request(self.path+"option-chain",
                                          dict(instrument=INSTRUMENT, expirationDate=day.isoformat()),
                                          front=day == days[-1])
                return await asyncio.to_thread(parse_chain, data, day)
        results = await asyncio.gather(*(chain(d) for d in days), return_exceptions=True)
        if self.paused:
            raise self.paused
        chains = {day: result for day, result in zip(days, results) if not isinstance(result, BaseException)}
        # Repair at most two isolated holes, nearest first. Don't amplify an
        # outage, retry an access denial or race the next scheduled sweep.
        missing = sorted(set(days)-chains.keys())
        self.repairs = 0
        if chains and 0 < len(missing) <= 2 and time.monotonic()-start < 6:
            for day in missing:
                try:
                    if time.monotonic()-start >= 7:
                        break
                    chains[day] = await chain(day)
                    self.repairs += 1
                except (FeedError, ValueError, TimeoutError, TypeError, KeyError):
                    if self.paused:
                        raise self.paused
                    break
        if not chains:
            raise FeedError("QQQ chains unavailable")
        return chains

    async def spot(self):
        data = await self.request(self.path+"quotes", dict(instruments=[INSTRUMENT]))
        return spot_quote(data["quotes"][0], time.time())
