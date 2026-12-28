"""Opportunistic Public index reads. The ETF collector owns the session and all pacing."""
import asyncio
from datetime import datetime
from queue import Empty, Full, Queue
import time

from . import public_index_data as data, qqq_health
from .collection_diagnostics import diagnostics
from .context_options import INDEXES
from .qqq_levels import EQUITY_CLOSE_LEAD, TRADING_TZ, session

FRONT = {"NDX": 7., "SPX": 9., "VIX": 12.}
RESERVE = .30  # Leave two Public start intervals clear before either ETF is due.


def room(collector, owner, now, clock):
    if (collector.next_public_cycle <= clock+RESERVE
            or (collector.wide_task and not collector.wide_task.done())):
        return False
    # Production sets next_public_cycle only after an ETF cycle. Recheck
    # both durable QQQ publications, including failed and overdue wide work.
    spy = collector.spy_study
    hours = session(datetime.fromtimestamp(now, TRADING_TZ).date())
    if (not hours or not hours[0] <= now < hours[1] or clock < diagnostics.pressure_until
            or collector.problem or collector.wide_problem or collector.storage_warning
            or collector.wide_storage_warning
            or collector.public_writes or collector.public_retry > clock):
        return False
    for key in ("today", "all"):
        if key == "today" and not collector.latest.get("all", {}).get("has_today", True):
            continue
        if (key not in collector.fresh_scopes
                or not 0 <= now-collector.latest.get(key, {}).get("available", 0) <= 15):
            return False
    if now < hours[1]-EQUITY_CLOSE_LEAD:
        stream = qqq_health.health.stream
        if (not spy or spy[0] != owner or stream.get("state") != "subscribed"
                or not 0 <= now-(stream.get("quote") or 0) <= 8):
            return False
        study = spy[1]
        spot = study.spot
        if (study.chain_streak or study.quote_failed or not spot or not 0 <= now-spot[0] <= 2
                or not study.wall or not study.wall[0] <= now < study.wall[5]
                or study.next_chain <= clock+RESERVE):
            return False
    if any(gate.status != "ok" or not 0 <= now-(gate.success or 0) <= 5
           for gate in (qqq_health.snapshots, qqq_health.ticks)):
        return False
    return qqq_health.public_account.snapshot(clock)["rpm"] < 360


def instrument(symbol):
    return dict(symbol=symbol, type="INDEX")


class Rotation:
    """Refresh near dates between passes through *every* remaining listed expiry."""
    def __init__(self, day):
        self.day = day
        self.cash_due = 0.
        self.discover = dict.fromkeys(INDEXES, 0.)
        self.listed = {}
        self.visited = set()
        self.attempts = {}
        self.retry = {}

    def replace(self, symbol, dates):
        self.listed[symbol] = dates
        active = {(s, d) for s, days in self.listed.items() for d in days}
        self.visited.intersection_update(active)
        self.attempts = {k: v for k, v in self.attempts.items() if k in active}
        self.retry = {k: v for k, v in self.retry.items() if k in active}

    def select(self, now):
        if now < session(self.day)[1]-EQUITY_CLOSE_LEAD:
            if self.cash_due <= now:
                return "quotes", None, None
        else:
            for symbol, days in list(self.listed.items()):
                if days and days[0] == self.day:
                    self.replace(symbol, days[1:])
        for symbol, due in self.discover.items():
            if due <= now:
                return "option-expirations", symbol, None
        candidates = []
        for symbol, days in self.listed.items():
            for i, day in enumerate(days):
                key = symbol, day
                if self.retry.get(key, 0) > now:
                    continue
                last = self.attempts.get(key, 0)
                if not i and now-last >= FRONT[symbol]:
                    candidates.append((0, last, i, symbol, day))
                elif i and now-last >= 6:
                    candidates.append((1, last, i, symbol, day))
        if candidates:
            _, _, _, symbol, day = min(candidates)
            return "option-chain", symbol, day

    def complete(self, job, now, success):
        route, symbol, day = job
        if route == "quotes":
            self.cash_due = now+(1.4 if success else 10)
        elif route == "option-expirations":
            self.discover[symbol] = now+(300 if success else 60)
        else:
            key = symbol, day
            self.attempts[key] = now
            if success:
                self.visited.add(key)
            else:
                self.retry[key] = now+30


class IndexFeed:
    """One async writer. Publish immutable snapshots and a bounded queue to the observer."""
    def __init__(self, owner):
        self.owner = owner
        self.meter = qqq_health.Endpoint(600, 120, label="index_public")
        self.pending = Queue(maxsize=12)
        self.rotation = None
        self.cash = {}
        self.latest = {}
        self.errors = self.yielded = self.dropped = 0
        self.backoff = self.degraded = 0.
        self.last_poll = self.last_data = None
        self.status = dict(state="waiting", chains={}, cash={}, requests=0, errors=0,
                           throttles=0, yielded=0, dropped=0)

    def publish(self, state):
        rotation = self.rotation
        chains = {}
        if rotation:
            for symbol, days in rotation.listed.items():
                at, count = self.latest.get(symbol, (None, 0))
                visited = sum((symbol, day) in rotation.visited for day in days)
                chains[symbol] = dict(visited=visited, listed=len(days), at=at, rows=count)
        stats = self.meter.snapshot(time.monotonic())
        if state == "polling" and (not self.last_data or not 0 <= time.time()-self.last_data <= 30):
            state = "stale" if self.last_data else "waiting"
        self.status = dict(state=state, requests=stats["total"], rpm=stats["rpm"], errors=self.errors,
                           last_poll=self.last_poll, last_data=self.last_data,
                           throttles=stats["throttles"], yielded=self.yielded, dropped=self.dropped,
                           cash={s: q.at for s, q in self.cash.items()}, chains=chains)

    def drain(self):
        for _ in range(self.pending.maxsize):
            try:
                yield self.pending.get_nowait()
            except Empty:
                return

    async def poll(self, collector, pool):
        now, clock = time.time(), time.monotonic()
        today = datetime.fromtimestamp(now, TRADING_TZ).date()
        hours = session(today)
        if not hours or not hours[0] <= now < hours[1]:
            self.publish("closed")
            return 2.
        if not self.rotation or self.rotation.day != today:
            self.rotation = Rotation(today)
            self.cash, self.latest = {}, {}
            self.last_data = None
        client = collector.public_client
        if not client or collector.owner != self.owner or not client.token or not client.path:
            self.publish("waiting")
            return .5
        if (client.paused or not max(client.retry_at, collector.public_retry, self.backoff)
                <= clock < client.renew):
            self.publish("backoff")
            return .5
        state = "degraded" if clock < self.degraded else "polling"
        if not room(collector, self.owner, now, clock) or self.meter.snapshot(clock)["rpm"] >= self.meter.target:
            self.yielded += 1
            self.publish(state)
            return .2
        job = self.rotation.select(now)
        if not job:
            self.publish(state)
            return .15
        route, symbol, day = job
        payload = (dict(instrument=instrument(symbol)) if symbol
                   else dict(instruments=[instrument(s) for s in INDEXES]))
        if day:
            payload["expirationDate"] = day.isoformat()
        path, token = client.path, client.token
        try:
            def available():
                return (collector.owner == self.owner and client is collector.public_client
                        and client.token == token and client.path == path
                        and time.monotonic() < client.renew
                        and room(collector, self.owner, time.time(), time.monotonic()))

            self.last_poll = time.time()
            answer = await client.request(path+route, payload, timed=True, research=self.meter,
                                          available=available)
            if answer is None:
                self.yielded += 1
                self.publish(state)
                return .06
            raw, ns = answer
            received = ns/1e9
            if not session(today)[0] <= received < session(today)[1]:
                return .5
            if day:
                value = await asyncio.get_running_loop().run_in_executor(
                    pool, data.chain, symbol, day, raw, received)
            elif symbol:
                value = data.dates(symbol, raw, received)
            else:
                value = data.quotes(raw, received)
            if (collector.owner != self.owner or client is not collector.public_client
                    or client.token != token or client.path != path or client.paused):
                return .5
            if day:
                self.latest[symbol] = received, len(value)
                if value:
                    self.last_data = received
                try:
                    self.pending.put_nowait((symbol, day, received, value))
                except Full:
                    self.dropped += 1
                    self.degraded = time.monotonic()+30
                    state = "degraded"
            elif symbol:
                self.rotation.replace(symbol, value)
            else:
                self.cash = {**self.cash, **{s: q for s, q in value.items()
                                           if s not in self.cash or q.at > self.cash[s].at}}
                if value:
                    self.last_data = max(self.last_data or 0, max(q.at for q in value.values()))
            self.rotation.complete(job, received, True)
            self.publish(state)
            return .02
        except Exception:
            self.rotation.complete(job, time.time(), False)
            raise

    async def run(self, collector, stop, pool):
        while not stop.is_set():
            try:
                delay = await self.poll(collector, pool)
            except Exception as exc:
                # Never send credential-bearing exceptions to the log or Webull supervisor.
                self.errors += 1
                self.degraded = time.monotonic()+30
                retry = getattr(exc, "retry", 0)
                if retry:
                    self.backoff = time.monotonic()+max(120, retry)
                self.publish("backoff" if retry else "degraded")
                delay = 1.
            await asyncio.sleep(delay)
