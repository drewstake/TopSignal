"""Observer only. No broker, account selection, new authentication or strategy callbacks."""
import asyncio
from collections import Counter
from concurrent.futures import Future
from contextlib import closing
from datetime import datetime
from queue import Full
import re
import shutil
import sqlite3
import threading
import time

import requests

from . import collection_wal, context_feed
from .collection_diagnostics import diagnostics
from .public_qqq import AccessError, FeedError, TransportError
from .qqq_health import Endpoint, stock_depth
from .qqq_levels import SPY_OSI, TRADING_TZ, number, opening_delay, parse_chain, parse_option, wall_window
from .wall_reaction import MAX_GAP, WINDOW, reaction
from .webull_chain import get
from .webull_http import market_config as load_config
from .webull_tape import PURPOSE, owner_hash, report

STORE = "spy-walls-v1"
DEPTH = "/market-data/stocks/depths/list"
QUERY = dict(symbol="SPY", category="US_STOCK", depth="1", overnight_required="false")
SPY = dict(symbol="SPY", type="EQUITY")
LIMIT = 2 * 1024**3
FLOOR = 10 * 1024**3


def active_day(now):
    if wall_window(now, equity_close=True):
        return datetime.fromtimestamp(now, TRADING_TZ).date()


class Rejection(ValueError):
    def __init__(self, reason, **fields):
        super().__init__(reason)
        self.reason, self.fields = reason, fields


def midpoint(raw, received):
    try:
        at = number(raw["quote_time"], 1e14)/1000
        bid, ask = (number(raw[key][0]["price"], 1e4) for key in ("bids", "asks"))
        if raw["symbol"] != "SPY":
            raise Rejection("wrong_symbol")
    except Rejection:
        raise
    except (KeyError, TypeError, IndexError, ValueError, OverflowError):
        raise Rejection("malformed_book") from None
    if str(raw.get("delay_minutes", 0)) != "0":
        raise Rejection("delayed")
    if not 0 <= received-at <= 2:
        raise Rejection("future_quote" if at > received else "stale_quote", age_ms=round(1000*(received-at)))
    if not 0 <= ask-bid <= .05:
        raise Rejection("crossed_book" if ask < bid else "wide_book", spread=round(ask-bid, 5))
    window = wall_window(received, equity_close=True)
    if not window or at < window[0]:
        raise Rejection("outside_session")
    return at, bid, ask


def parse_rows(raw, received):
    day = active_day(received)
    if not day:
        raise Rejection("outside_session")
    invalid = Counter()
    try:
        rows, counts = parse_chain(raw, day, underlying="SPY", rejections=invalid)
    except (ValueError, TypeError, KeyError) as exc:
        reason = {"Unexpected underlying": "wrong_underlying", "Incomplete chain": "incomplete",
                  "Duplicate contract": "duplicate"}.get(str(exc), "malformed_chain")
        raise Rejection(reason) from None
    if counts["invalid"]:
        raise Rejection("invalid_series", **invalid)
    return rows


def rank(raw, received, spot):
    return rank_rows(parse_rows(raw, received), received, spot)


def eligible(row, start, at):
    return (row.oi is not None and row.gamma is not None and row.quoted is not None
            and start <= row.quoted <= at and at-row.quoted <= 15)


def rank_rows(rows, received, spot):
    """At one spot and expiry all series share the same positive dollar conversion."""
    window = wall_window(received, equity_close=True)
    if not window:
        raise Rejection("outside_session")
    start, close = window
    valid = [r for r in rows if eligible(r, start, received)]
    # Public can omit Greeks on distant series. Require fresh coverage on both
    # sides near spot and never infer a zero from an absent wall.
    walls = []
    for side in "CP":
        near = [r for r in rows if r.side == side and abs(r.strike-spot) <= spot*.01]
        used = [r for r in valid if r.side == side]
        covered = sum(abs(r.strike-spot) <= spot*.01 for r in used)
        if len(near) < 5 or covered < .9*len(near):
            raise Rejection("coverage_"+side, near=len(near), used=covered,
                            missing_gamma=sum(r.gamma is None for r in near),
                            missing_oi=sum(r.oi is None for r in near),
                            no_quote=sum(not r.quoted for r in near),
                            stale=sum(bool(r.quoted and r.quoted < max(start, received-15)) for r in near),
                            future=sum(bool(r.quoted and r.quoted > received) for r in near))
        best = min((r for r in used if r.oi and r.gamma),
                   key=lambda r: (-r.gamma*r.oi, abs(r.strike-spot), r.strike), default=None)
        if not best:
            raise Rejection("no_positive_wall_"+side)
        walls.append(best.strike)
    return (*walls, min(close, min(r.quoted for r in valid)+30), len(valid), len(rows))


def targets(rows, received, spot):
    """Request actual holes first, then nearby quotes likely to age out in flight."""
    start = wall_window(received, equity_close=True)[0]
    wanted = [r for r in rows if abs(r.strike-spot) <= spot*.01 and
              (not eligible(r, start, received) or received-r.quoted >= 11)]
    wanted.sort(key=lambda r: (eligible(r, start, received), abs(r.strike-spot)))
    return {f"SPY{r.day:%y%m%d}{r.side}{round(r.strike*1000):08d}": r for r in wanted[:20]}


def public_quotes(raw, wanted):
    quotes = raw.get("quotes") if isinstance(raw, dict) else None
    if not isinstance(quotes, list) or len(quotes) > len(wanted):
        raise Rejection("invalid_repair")
    result = {}
    for item in quotes:
        try:
            code = item["instrument"]["symbol"]
            if code not in wanted or code in result or str(item.get("delay_minutes", 0)) != "0":
                raise Rejection("invalid_repair")
            old = wanted[code]
            result[code] = parse_option(item, old.day, old.side, pattern=SPY_OSI)
        except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
            raise Rejection("invalid_repair") from None
    return result


def replace_rows(rows, wanted, updates, received, at):
    """Replace whole series only. Keep the original denominator and provider clocks."""
    window = wall_window(received, equity_close=True)
    if not window or not received <= at <= received+8 or at >= window[1]:
        raise Rejection("stale_chain")
    day = datetime.fromtimestamp(received, TRADING_TZ).date()
    start = window[0]
    replacements = {}
    for code, row in updates.items():
        old = wanted.get(code)
        if not old or (day, old.side, old.strike) != (row.day, row.side, row.strike):
            raise Rejection("invalid_repair")
        if eligible(row, start, at) and (not old.quoted or row.quoted >= old.quoted):
            replacements[old.side, old.strike] = row
    if not replacements:
        return rows, 0
    merged = []
    changed = 0
    for old in rows:
        row = replacements.get((old.side, old.strike))
        if row and (not eligible(old, start, at) or row.quoted > old.quoted):
            changed += 1
            merged.append(row)
        else:
            merged.append(old)
    return merged, changed


def open_store(folder):
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < FLOOR:
        raise OSError("SPY study capacity floor")
    db = sqlite3.connect(folder/"study.sqlite3", timeout=.25)
    try:
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise OSError("SPY study WAL unavailable")
        collection_wal.configure(db)
        db.execute(f"PRAGMA max_page_count={LIMIT//db.execute('PRAGMA page_size').fetchone()[0]}")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS walls(
              available REAL PRIMARY KEY, received REAL, spot REAL, call REAL, put REAL,
              expiry REAL, used INTEGER, total INTEGER);
            CREATE TABLE IF NOT EXISTS quotes(
              received REAL PRIMARY KEY, provider REAL, bid REAL, ask REAL, publication REAL);
        """)
        return db
    except Exception:
        db.close()
        raise


class Study:
    def __init__(self, owner=None):
        self.owner = owner
        self.next_quotes = 0.
        self.stats = dict(quotes=0, chains=0, chain_errors=0, quote_errors=0, storage_errors=0)
        self.stop = threading.Event()
        self.depth = stock_depth
        self.public = Endpoint(600, 8, label="spy_chains")
        self.chain_streak = 0
        self.quote_failed = False
        self.next_chain = 0.
        self.wall = self.spot = None
        self.committed_wall = None
        self.samples = ()

    def chart(self, contract, now):
        window, samples = wall_window(now, equity_close=True), self.samples
        if not window:
            return dict(status="closed", server_time=now)
        unavailable = dict(status="unavailable", server_time=now)
        if not samples or not self.spot:
            return unavailable
        received, at, mid, wall = samples[-1]
        if not wall or wall != self.wall or not wall[0] <= received <= now or not 0 <= received-at <= 2:
            return unavailable
        start, close = window
        expires = min(wall[5], at+MAX_GAP, close)
        if not start <= at <= now < expires or not start <= wall[1] <= wall[0]:
            return unavailable
        result = dict(status="live", server_time=now, contract=contract, expires=expires)
        if ".MES." in contract:
            return dict(result, spot=mid, spot_at=at, available=wall[0], call=wall[3], put=wall[4])

        # Nasdaq receives the most recent SPY reaction, never a projected price.
        rows = [(t, provider, price, [("C", w[3]), ("P", w[4])] if w else [], "SPY")
                for t, provider, price, w in samples if t >= start]
        events = [(reaction(rows, now, sign), sign) for sign in (1, -1)]
        hits = [(hit["seconds_before"], sign, hit) for hit, sign in events if hit]
        if not hits:
            return dict(result, status="waiting" if any(hit is None for hit, _ in events) else "live")
        age, sign, hit = min(hits)
        result["expires"] = min(expires, now+WINDOW-age)
        return dict(result, signal=dict(direction="reclaim" if sign == 1 else "reject",
                                        side="both" if wall[3] == wall[4] else hit["option"],
                                        strike=hit["strike"]))

    def failed_refresh(self, exc):
        self.stats["chain_errors"] += 1
        self.chain_streak += 1
        reason = exc.reason if isinstance(exc, Rejection) else "provider" if isinstance(exc, FeedError) else "processing"
        # Two early repairs per failure run, inside the same account budget.
        # Never renew, extend or clear the last independently validated wall.
        repairable = isinstance(exc, (Rejection, TransportError))
        delay = (1, 3)[self.chain_streak-1] if repairable and self.chain_streak <= 2 else 10
        if isinstance(exc, AccessError):
            delay = 60
        delay = max(delay, getattr(exc, "retry", 0))
        diagnostics.event("spy_chain", reason, retry=delay, streak=self.chain_streak,
                          **(exc.fields if isinstance(exc, Rejection) else {}))
        return delay

    def current_spot(self, day):
        spot = self.spot
        if not spot or not 0 <= time.time()-spot[0] <= 2 or active_day(spot[0]) != day:
            raise Rejection("missing_midpoint")
        return spot

    async def fresh_spot(self, day):
        # A chain can arrive during a rejected quote. Wait for at most one
        # normal quote interval plus jitter. Never fetch a competing quote.
        for _ in range(7):
            try:
                return self.current_spot(day)
            except Rejection:
                if active_day(time.time()) != day or self.stop.is_set():
                    raise
                await asyncio.sleep(.1)
        return self.current_spot(day)

    async def targeted(self, collector, client, day, rows, received, spot, failure, *, chain_ns=None):
        wanted = targets(rows, received, spot[1])
        if diagnostics.recovering() or not wanted or any(r.quoted and r.quoted > received for r in rows):
            raise failure
        diagnostics.event("spy_refresh", failure.reason, requested=len(wanted), **failure.fields)
        inbox = context_feed.active
        token, path = client.token, client.path
        used_webull = False
        for source in ("observed", "webull", "public"):
            if source == "observed":
                if not inbox or inbox.owner != self.owner:
                    continue
                # Only observations already received by the chain clock can
                # contribute. replace_rows checks identity, age and expiry.
                updates = {code: row for code, (seen, row) in inbox.spy_snapshots.items()
                           if code in wanted and row.source == "webull" and row.quoted is not None
                           and row.quoted <= seen/1e9 <= received}
                if not updates:
                    continue
                ns = chain_ns if chain_ns is not None else round(received*1e9)
            elif source == "webull":
                if not inbox or inbox.owner != self.owner:
                    continue
                result = Future()
                try:
                    inbox.spy_requests.put_nowait((day, tuple(wanted), received+3.5, result))
                    answer = await asyncio.wait_for(asyncio.wrap_future(result), timeout=3.5)
                except (Full, TimeoutError):
                    continue
                if not answer or inbox is not context_feed.active:
                    continue
                ns, updates = answer
            else:
                # At most two targeted Public reads per minute. These count
                # toward the same eight starts as full chains and retries.
                def available():
                    clock = time.monotonic()
                    return (client is collector.public_client and token == client.token and path == client.path
                            and not client.paused and not diagnostics.recovering()
                            and client.retry_at <= clock < client.renew
                            and self.public.snapshot(clock)["rpm"] < self.public.target
                            and active_day(time.time()) == day and time.time()-received <= 4)
                if time.monotonic() < self.next_quotes or not available():
                    break
                payload = dict(instruments=[dict(symbol=c, type="OPTION") for c in wanted])
                try:
                    answer = await client.request(path+"quotes", payload, timed=True,
                                                  research=self.public, available=available)
                finally:
                    self.next_quotes = time.monotonic()+30
                if not answer:
                    break
                raw, ns = answer
                try:
                    updates = public_quotes(raw, wanted)
                except Rejection:
                    # Leave slots for complete chains if this route supplies
                    # incomplete or mismatched contracts. Keep the rejection.
                    self.next_quotes = time.monotonic()+300
                    diagnostics.event("spy_refresh", "invalid_public_quotes")
                    raise
            rows, count = replace_rows(rows, wanted, updates, received, ns/1e9)
            diagnostics.event("spy_refresh", source, returned=len(updates), replaced=count)
            if count:
                used_webull |= source != "public"
                spot = await self.fresh_spot(day)
                if used_webull and (inbox is not context_feed.active or inbox.owner != self.owner):
                    raise Rejection("session_changed")
                try:
                    levels = rank_rows(rows, ns/1e9, spot[1])
                except Rejection as exc:
                    failure = exc
                    continue
                diagnostics.event("spy_refresh", "validated", webull=int(source != "public"),
                                  observed=int(source == "observed"))
                return levels, spot, ns
        raise failure

    async def refresh(self, collector):
        while True:
            now, client = time.time(), collector.public_client
            day, spot = active_day(now), self.spot
            if (not day or not spot or not 0 <= now-spot[0] <= 2 or not client
                    or not client.token or not client.path or client.paused
                    or not client.retry_at <= time.monotonic() < client.renew
                    or self.public.snapshot(time.monotonic())["rpm"] >= self.public.target):
                await asyncio.sleep(.5)
                continue
            try:
                token, path = client.token, client.path
                answer = await client.request(client.path+"option-chain",
                                              dict(instrument=SPY, expirationDate=day.isoformat()),
                                              timed=True, research=self.public)
                if answer is None:
                    await asyncio.sleep(.2)
                    continue
                raw, ns = answer
                rows = await asyncio.to_thread(parse_rows, raw, ns/1e9)
                spot = await self.fresh_spot(day)
                try:
                    levels = rank_rows(rows, ns/1e9, spot[1])
                except Rejection as exc:
                    if exc.reason not in ("coverage_C", "coverage_P") or not exc.fields["stale"]:
                        raise
                    if client is not collector.public_client or token != client.token or path != client.path:
                        raise Rejection("session_changed") from None
                    levels, spot, ns = await self.targeted(collector, client, day, rows, ns/1e9, spot, exc,
                                                          chain_ns=ns)
                now = time.time()
                if (client is not collector.public_client or token != client.token or path != client.path
                        or client.paused):
                    raise Rejection("session_changed")
                window = wall_window(now, equity_close=True)
                if not window or not window[0] <= ns/1e9 <= now < levels[2] or active_day(now) != day:
                    raise Rejection("stale_chain")
                if not 0 <= now-spot[0] <= 2 or spot[0] < window[0]:
                    raise Rejection("stale_midpoint")
                self.wall = (now, ns/1e9, spot[1], *levels)
                self.chain_streak = 0
                self.stats.update(chains=self.stats["chains"]+1, last_chain=now)
                # Leave time for the targeted read and both bounded retries
                # before the original expiry. The same rolling gate applies.
                delay = max(1., min(10., levels[2]-now-8))
            except Exception as exc:
                delay = self.failed_refresh(exc)
            self.next_chain = time.monotonic()+delay
            await asyncio.sleep(delay)

    def record(self, root, owner, path):
        folder = root/STORE/owner
        while not self.stop.is_set():
            try:
                if owner_hash(root) != owner:
                    raise ValueError("Recorder owner changed")
                with closing(open_store(folder)) as db, requests.Session() as http:
                    http.trust_env = False
                    self.poll(db, http, folder, owner, path)
            except Exception:
                self.spot = None
                self.stats["storage_errors"] += 1
                try:
                    report(folder, self.stats, "unavailable")
                except OSError:
                    pass
                self.stop.wait(30)

    def poll(self, db, http, folder, owner, path):
        checkpoint = 0
        day = cfg = None
        commit_ms = None
        while not self.stop.is_set():
            now = time.time()
            today = active_day(now)
            if now >= checkpoint:
                if shutil.disk_usage(folder).free < FLOOR or owner_hash(folder.parents[1]) != owner:
                    raise OSError("Study unavailable")
                recent = now-self.stats.get("last_quote", 0) <= 3 and self.wall and now < self.wall[5]
                report(folder, self.stats, ("recording" if recent else "waiting") if today else "closed")
                checkpoint = now+(5 if today else 60)
            if not today:
                self.stop.wait(opening_delay(now, 2) or 2)
                continue
            try:
                if day != today:
                    cfg = load_config(path, owner)
                    day = today
                started = time.perf_counter()
                raw, ns, _ = get(http, self.stop, self.depth, cfg, DEPTH, QUERY)
                elapsed = time.perf_counter()-started
                received = ns/1e9
                at, bid, ask = midpoint(raw, received)
                self.spot = (at, (bid+ask)/2)
                self.quote_failed = False
            except Exception as exc:
                self.spot = None
                self.quote_failed = True
                if isinstance(exc, Rejection):
                    diagnostics.event("spy_quote", exc.reason, **exc.fields)
                else:
                    diagnostics.event("spy_quote", "request_failed")
                self.stats["quote_errors"] += 1
                day = None
                self.stop.wait(max(.5 if isinstance(exc, Rejection) else 1, getattr(exc, "retry", 0)))
                continue
            wall = self.wall
            if not wall or not wall[0] <= received < wall[5]:
                wall = None
            prior = self.stats.get("last_quote")
            if prior and received-prior > 3 and prior >= wall_window(received, equity_close=True)[0]:
                diagnostics.event("spy_quote", "gap_timing", gap_ms=round(1000*(received-prior)),
                                  read_ms=round(1000*elapsed), previous_commit_ms=commit_ms)
            before = time.perf_counter()
            with db:
                if wall:
                    db.execute("INSERT OR IGNORE INTO walls VALUES (?,?,?,?,?,?,?,?)", wall)
                db.execute("INSERT INTO quotes VALUES (?,?,?,?,?)", (received, at, bid, ask, wall and wall[0]))
            commit_ms = round(1000*(time.perf_counter()-before))
            if wall and self.committed_wall != wall[0]:
                self.committed_wall = wall[0]
                diagnostics.publication("spy_walls", wall[0])
            # The API reads one immutable snapshot of committed observations.
            # 96 receipts cover the 30-second lookback at the 2 Hz quote budget.
            self.samples = (*self.samples[-95:], (received, at, (bid+ask)/2, wall))
            self.stats.update(quotes=self.stats["quotes"]+1, last_quote=received)


async def capture(collector, root, owner, status):
    if not re.fullmatch("[a-f0-9]{64}", owner):
        return
    study = Study(owner)
    task = asyncio.create_task(asyncio.to_thread(study.record, root, owner, status.parent.parent/(PURPOSE+".fernet")))
    collector.spy_study = (owner, study)
    try:
        await study.refresh(collector)
    finally:
        collector.spy_study = None
        study.stop.set()
        await task
