"""Independent Webull option snapshot rotation and paged contract directory."""
from collections import deque
from itertools import islice
from datetime import date, datetime, timezone
from decimal import Decimal
import time
from uuid import uuid4

import requests

from .public_qqq import retry_delay
from .qqq_chain import STORE, book, save
from .qqq_levels import OSI, TRADING_TZ, Option, greek, optional, session, signed_delta, size
from .webull_qqq import HOST, PATH, headers
from .webull_tape import FeedFailure, load_config, owner_hash, report

LIST = "/trading/instruments/options/contracts/list"


def snapshot(raw, requested, now):
    code = raw["symbol"]
    match = OSI.fullmatch(code)
    if not match or code not in requested or str(raw.get("delay_minutes")) != "0":
        raise ValueError("Unverified contract")
    expiry, side, strike = match.groups()
    day = datetime.strptime(expiry, "%y%m%d").date()
    raw_oi = raw.get("open_interest")
    oi = size(raw_oi)
    if (oi is None and raw_oi not in ("", None)) or Decimal(raw["strike_price"])*1000 != int(strike):
        raise ValueError("Invalid contract fields")
    def clock(key):
        stamp = optional(raw.get(key), 1e14)
        return stamp/1000 if stamp and stamp/1000 <= now+2 else None
    bid, ask = (optional(raw.get(k), 1e4, zero=True) for k in ("bid", "ask"))
    quote = clock("quote_time")
    if not (bid or ask) or (bid and ask and bid > ask):
        quote = None
    return Option(side, day, int(strike)/1000, oi, optional(raw.get("gamma"), 10, zero=True),
                  optional(raw.get("imp_vol"), 6), quote, signed_delta(raw.get("delta"), side),
                  size(raw.get("volume")), optional(raw.get("price"), 1e4), clock("last_trade_time"),
                  bid, ask, quote if bid else None, quote if ask else None, "webull",
                  size(raw.get("bid_size")), size(raw.get("ask_size")),
                  *(greek(raw.get(k)) for k in ("theta", "vega", "rho")))


def parse(raw, codes, now):
    if not isinstance(raw, list) or len(raw) > len(codes):
        raise ValueError("Invalid batch")
    rows = {}
    for item in raw:
        try:
            row = snapshot(item, codes, now)
        except (KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
            continue
        code = item["symbol"]
        if code in rows:
            raise ValueError("Repeated snapshot")
        rows[code] = row
    return rows


def listed(raw, day):
    code = raw["symbol"]
    match = OSI.fullmatch(code)
    expiry = date.fromisoformat(raw["expiration_date"])
    if (match and raw["root_symbol"] == raw["underlying_symbol"] == "QQQ"
            and expiry >= day and match[1] == expiry.strftime("%y%m%d")
            and Decimal(raw["multiplier"]) == 100 and Decimal(raw["strike_price"])*1000 == int(match[3])
            and raw["option_type"] == {"C": "CALL", "P": "PUT"}[match[2]]):
        return code, expiry


class Rotation:
    """Alternate a fast front expiration with a full fair pass, including quiet contracts."""
    def __init__(self):
        self.fast, self.wide = deque(), deque()
        self.fast_turn = True
        self.passes = 0
        self.turn = 0
        self.fast_weight = 1
        self.started = None

    def next(self, state, backfill):
        if not self.wide:
            codes = state.universe()
            if not codes:
                return []
            self.wide.extend(codes)
            self.passes += 1
        if backfill:
            return list(islice(self.wide, 20))
        if not self.fast:
            codes = state.universe()
            front = [c for c in codes if c[:9] == codes[0][:9]]
            self.fast.extend(dict.fromkeys((*state.core, *front)))
            # Aim for a fresh front expiry within the 15 s valuation limit.
            # Even during slow responses, give the wider chain at least one in four starts.
            now = time.monotonic()
            if self.started is not None:
                elapsed = now-self.started
                if elapsed > 13:
                    self.fast_weight = min(3, self.fast_weight+1)
                elif elapsed < 9:
                    self.fast_weight = max(1, self.fast_weight-1)
            self.started = now
        queue = self.fast if self.fast_turn else self.wide
        return list(islice(queue, 20))

    def advance(self, count, backfill):
        target = self.wide if backfill or not self.fast_turn else self.fast
        for _ in range(count):
            target.popleft()
        self.turn = (self.turn+1) % (self.fast_weight+1)
        self.fast_turn = self.turn < self.fast_weight


def scan(stop, path, root, *, directory=False):
    """Independent endpoint budgets. Keep directory lookup off the quote and print threads."""
    endpoint = LIST if directory else PATH
    bound = day = done = None
    ready = 0
    with requests.Session() as http:
        http.trust_env = False
        while not stop.is_set():
            now = time.time()
            today = datetime.fromtimestamp(now, TRADING_TZ).date()
            hours = session(today)
            if not hours or now < hours[0]-(120 if directory else 0) or done == today:
                stop.wait(5 if hours and 0 < hours[0]-now < 180 else 30)
                continue
            backfill = now >= hours[1]+90
            folder = None
            try:
                owner = owner_hash(root)
                if bound and owner != bound:
                    raise FeedFailure("owner_changed")
                bound = owner
                state = book(owner, today)
                if day != today:
                    day = today
                    rotation = Rotation()
                    receipts = dict(day=day.isoformat(), batches=0, returned=0, missing=0, failures=0)
                    cfg = load_config(path, owner)
                folder = root/STORE/owner/("directory" if directory else "snapshots")
                folder.mkdir(parents=True, exist_ok=True)
                if directory:
                    if backfill and state.directory and state.closed:
                        done = day
                        continue
                    query = dict(category="US_OPTION", underlying_symbols="QQQ")
                    inventory = {}
                else:
                    if backfill and not state.directory:
                        stop.wait(1)
                        continue
                    if backfill and receipts.get("mode") != "backfill":
                        rotation = Rotation()
                    codes = rotation.next(state, backfill)
                    if not codes:
                        stop.wait(1)
                        continue
                    query = dict(category="US_OPTION", symbols=",".join(codes))
                receipts["mode"] = "backfill" if backfill else "session"
                for page in range(150):
                    if stop.wait(max(0., ready-time.monotonic())):
                        return
                    ready = time.monotonic()+(1.25 if directory else .22)
                    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    signed = headers(cfg, query, stamp, uuid4().hex, path=endpoint)
                    with http.get("https://"+HOST+endpoint, params=query, headers=signed,
                                  timeout=(2, 4), allow_redirects=False) as response:
                        if response.status_code == 429:
                            ready = time.monotonic()+max(60, retry_delay(response.headers.get("Retry-After")))
                        if not directory and response.status_code in (400, 404, 417):
                            # A delisted symbol must not hold up the remaining expirations.
                            raw = []
                            receipts["failures"] += 1
                        elif response.status_code != 200:
                            raise FeedFailure("http_"+str(response.status_code))
                        else:
                            raw = response.json()
                    received = time.time_ns()
                    if not directory:
                        rows = parse(raw, codes, received/1e9)
                        state.observe("webull", rows, received/1e9)
                        save(root/STORE/owner, "webull", receipts["mode"], received, codes, rows)
                        rotation.advance(len(codes), backfill)
                        receipts["batches"] += 1
                        receipts["returned"] += len(rows)
                        receipts["missing"] += len(codes)-len(rows)
                        receipts.update(contracts=len(state.webull), pass_number=rotation.passes,
                                        remaining=len(rotation.wide))
                        if backfill and not rotation.wide:
                            done = day
                            state.closed = True
                        if receipts["batches"] % 20 == 1 or done == day:
                            result = "partial" if receipts["missing"] else "closed"
                            report(folder, receipts, result if done == day else "collecting")
                        break
                    for item in raw["data"]:
                        pair = listed(item, day)
                        if pair:
                            inventory[pair[0]] = pair[1]
                    key = raw.get("pagination_key")
                    if not key and inventory:
                        state.directory = inventory
                        receipts.update(contracts=len(inventory), expirations=len(set(inventory.values())),
                                        pages=page+1)
                        report(folder, receipts, "ready")
                        if backfill:
                            done = day
                        else:
                            stop.wait(600)
                        break
                    if not isinstance(key, str) or not key or len(key) > 2048 or key == query.get("pagination_key"):
                        raise FeedFailure("incomplete_chain")
                    query["pagination_key"] = key
                else:
                    raise FeedFailure("incomplete_chain")
            except Exception as exc:
                if folder:
                    receipts["failures"] += 1
                    try:
                        report(folder, receipts, str(exc) if isinstance(exc, FeedFailure) else "unavailable")
                    except OSError:
                        pass
                if not folder:
                    day = None
                stop.wait(30)
