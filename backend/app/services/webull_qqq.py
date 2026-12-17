"""Optional Webull comparison. Only GET the documented US option snapshot endpoint."""
import asyncio
from base64 import b64encode
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from statistics import median
import threading
import time
from urllib.parse import quote
from uuid import uuid4

from cryptography.fernet import Fernet
import requests

from .public_qqq import retry_delay
from .qqq_health import snapshots
from .qqq_levels import optional, trading

HOST = "api.webull.com"
PATH = "/market-data/options/snapshots/list"


def headers(config, query, stamp, nonce, *, path=PATH, body=None):
    signed = {"host": HOST, "x-app-key": config["app_key"], "x-signature-algorithm": "HMAC-SHA256",
              "x-signature-version": "1.0", "x-timestamp": stamp, "x-signature-nonce": nonce}
    ordered = "&".join(f"{k}={v}" for k, v in sorted({**query, **signed}.items()))
    message = path+"&"+ordered
    if body is not None:
        message += "&"+hashlib.sha256(body).hexdigest().upper()
    digest = hmac.new((config["app_secret"]+"&").encode(), quote(message, safe="").encode(),
                      hashlib.sha256)
    if config.get("access_token"):
        signed["x-access-token"] = config["access_token"]
    return {**signed, "x-version": "v3",
            "x-signature": b64encode(digest.digest()).decode()}


def sample(rows, spot):
    return {f"QQQ{r.day:%y%m%d}{r.side}{round(r.strike*1000):08d}": r
            for r in sorted(rows, key=lambda r: (abs(r.strike-spot), r.strike, r.side))[:20]}


def compare(public, data, now):
    if not isinstance(data, list) or len(data) > len(public):
        raise ValueError("Invalid Webull response")
    seen, mid, gamma, oi, ages, public_ages = set(), [], [], [], [], []
    public_fresh = {name for name, row in public.items()
                    if row.quoted is not None and 0 <= now-row.quoted <= 15}
    fresh = 0
    for item in data:
        symbol = item["symbol"]
        if symbol in seen or symbol not in public:
            raise ValueError("Unmatched Webull contract")
        seen.add(symbol)
        row = public[symbol]
        stamp_ms = optional(item.get("quote_time"), 1e14)
        if stamp_ms is None or not 0 <= now-stamp_ms/1000 <= 15:
            continue
        fresh += 1
        stamp = stamp_ms/1000
        if symbol not in public_fresh or abs(row.quoted-stamp) > 2:
            continue
        # Compare ages on exactly the same contracts, retaining unmatched counts above.
        ages.append(now-stamp)
        public_ages.append(now-row.quoted)
        other = optional(item.get("gamma"), 10, zero=True)
        if other is not None and row.gamma is not None:
            gamma.append(abs(other-row.gamma))
        interest = optional(item.get("open_interest"), 1e9, zero=True)
        if row.oi is not None and interest is not None and interest.is_integer():
            oi.append(interest == row.oi)
        bid, ask = (optional(item.get(k), 1e4) for k in ("bid", "ask"))
        if (bid and ask and ask >= bid and row.bid and row.ask and row.bid_at and row.ask_at
                and all(0 <= now-t <= 15 and abs(stamp-t) <= 2 for t in (row.bid_at, row.ask_at))):
            mid.append(abs((ask+bid-row.bid-row.ask)/2))
    return dict(status="matched" if public_ages else "no synchronized quotes", at=now,
                requested=len(public), returned=len(seen), fresh=fresh, public_fresh=len(public_fresh),
                matched=len(public_ages),
                gamma_pairs=len(gamma), gamma_gap=median(gamma) if gamma else None,
                mid_pairs=len(mid), mid_gap=median(mid) if mid else None,
                oi_pairs=len(oi), oi_match=sum(oi)/len(oi) if oi else None,
                age=median(ages) if ages else None, public_age=median(public_ages) if public_ages else None)


def fetch(path, owner, public):
    cipher = Fernet(os.environ["CREDENTIALS_ENCRYPTION_KEY"].encode("ascii"))
    config = json.loads(cipher.decrypt(path.read_bytes()))
    if (config["purpose"] != "webull-qqq-v1" or config["owner"] != owner
            or not all(isinstance(config[k], str) and config[k].strip()
                       for k in ("app_key", "app_secret", "access_token"))):
        raise ValueError("Invalid Webull configuration")
    query = {"category": "US_OPTION", "symbols": ",".join(public)}
    # Standalone verification also shares the scanner's actual endpoint
    # allowance. Production comparisons use observed() and never request again.
    with requests.Session() as http:
        http.trust_env = False
        snapshots.admit(threading.Event())
        start = snapshots.clock()
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            signed = headers(config, query, stamp, uuid4().hex)
            with http.get("https://"+HOST+PATH, params=query, headers=signed,
                          timeout=(2, 3), allow_redirects=False) as response:
                if response.status_code == 429:
                    retry = max(60, retry_delay(response.headers.get("Retry-After")))
                    snapshots.finish(start, "http_429", retry)
                    return {"status": "rate limited"}, retry
                if response.status_code != 200:
                    raise ValueError("Webull unavailable")
                data = response.json()
        except Exception:
            snapshots.finish(start, "unavailable")
            raise
        snapshots.finish(start)
        elapsed = round((snapshots.clock()-start)*1000)
        return dict(compare(public, data, time.time()), latency_ms=elapsed), 0


class Comparison:
    def __init__(self):
        self.latest = dict(status="disabled")
        self.attempts = self.responses = self.success = 0
        self.pending = None
        self.ready = asyncio.Event()

    def observed(self, at, rows, primary, spot, front_ms):
        """Use the independent OPRA inputs frozen for this valuation. No extra GET."""
        public = sample(rows, spot)
        normalized = [dict(symbol=code, quote_time=row.quoted*1000 if row.quoted else None,
                           bid=row.bid, ask=row.ask, gamma=row.gamma, open_interest=row.oi)
                      for code in public if (row := primary.get(code)) is not None]
        self.attempts += 1
        result = compare(public, normalized, at)
        self.latest = dict(result, public_ms=front_ms, cached=True)
        self.responses += int(bool(normalized))
        self.success += int(result["status"] == "matched")

    def submit(self, at, rows, spot, front_ms):
        self.pending = (at, rows, spot, front_ms)
        self.ready.set()

    async def run(self, status, owner):
        path = status.parent.parent/"webull-qqq.fernet"
        while True:
            await self.ready.wait()
            self.ready.clear()
            delay = 0
            try:
                if not await asyncio.to_thread(path.is_file):
                    self.latest = dict(status="disabled")
                    delay = 60
                elif self.pending and trading(time.time()):
                    at, rows, spot, front_ms = self.pending
                    self.pending = None
                    if 0 <= time.time()-at <= 10 and rows:
                        sample_rows = sample(rows, spot)
                        self.attempts += 1
                        result, retry = await asyncio.to_thread(fetch, path, owner, sample_rows)
                        self.latest = dict(result, public_ms=front_ms)
                        self.responses += int("returned" in result)
                        self.success += int(result["status"] == "matched")
                        delay = max(8, retry, 60 if retry else 0)
            except Exception:
                # Neither auth failures nor untrusted vendor responses leave the task.
                self.latest = dict(status="unavailable")
                delay = 60
            await asyncio.sleep(delay)
