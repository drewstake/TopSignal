"""Schedule the current QQQ expiration without monopolizing the snapshot endpoint."""
from collections import deque
import math

from .qqq_chain import match_quote, prefix
from .qqq_health import snapshots
from .webull_tape import quotes


class PriorityRotation:
    """One dispatcher, at most three outstanding batches. All times are monotonic."""

    def __init__(self):
        self.pending = set()
        self.wide = deque()
        self.inflight = set()
        self.last = {}
        self.repair = set()
        self.wide_credit = 0.
        self.passes = 0
        self.hot_at = self.started = self.previous = None
        self.nominal_interval = 60/snapshots.target
        self.interval = self.nominal_interval
        self.duration = None
        self.last_center = None
        self.wide_count = 0
        self.universe_at = 0.
        self.unreceived = set()
        self.pass_at = self.receipt_duration = None
        self.front = set()

    def _later(self, state, now, count, exclude=()):
        if not self.wide and now >= self.universe_at:
            today = prefix(state.day)
            self.wide.extend(c for c in state.universe() if not c.startswith(today))
            self.universe_at = now+1
        result = []
        while self.wide and len(result) < count:
            code = self.wide.popleft()
            if code not in self.inflight and code not in exclude:
                result.append(code)
        self.wide_count += len(result)
        return result

    def next(self, state, owner, now, wall_time):
        front, walls, anchor = state.priorities()
        if not front:
            return []
        if self.pass_at is None:
            self.pass_at = now
        self.unreceived.update(front.keys()-self.front)
        self.front = set(front)
        # A newly listed strike joins no later than the next pass. A moving hot
        # set can never remove a quiet strike from this pass without requesting it.
        if not self.pending:
            self.pending = set(front)
            self.passes += 1
            if self.started is not None:
                self.duration = round(now-self.started, 3)
            self.started = now
        if self.previous is not None:
            self.interval = .85*self.interval + .15*min(1., now-self.previous)
        self.previous = now
        try:
            center = match_quote(quotes.recent(owner), wall_time).price
        except ValueError:
            center = anchor.price if anchor and 0 <= wall_time-anchor.at <= 6 else None
        strikes = {code: int(code[-8:])/1000 for code in front}
        if center is None:
            center = self.last_center or (int(state.core[0][-8:])/1000 if state.core else None)
        nearby = sorted(front, key=lambda c: (abs(strikes[c]-center), strikes[c], c))[:14] if center else []
        core = list(dict.fromkeys([*nearby, *(c for c in walls if c in front)]))
        urgent = self.hot_at is None or now-self.hot_at >= 1.65 or (
            center and now-self.hot_at >= .4 and (self.last_center is None or abs(center-self.last_center) >= 1))
        # Give marginally fresh rows a shorter revisit. Re-polling wings that
        # are already stale at receipt cannot make their provider clock newer.
        aging = sum(bool(r and r.quoted and 7 <= wall_time-r.quoted <= 15) for r, _ in front.values())
        target = 7 if aging >= .1*len(front) else 8
        hot_rate = 1/1.8 if core else 0.
        batches = math.ceil((len(front)-len(core))/20)
        needed = (batches/target + hot_rate)*self.interval
        # A large expiry can take over 15 s with a fixed quarter for later
        # dates. Size the reserve against a ten-second pass at nominal capacity.
        # Keep at least one in eight starts for the fair rotation even then.
        spare = 1 - (batches/10 + hot_rate)*self.nominal_interval
        reserve = min(.25, max(.125, spare))
        self.wide_credit = min(2., self.wide_credit+min(.5, max(reserve, 1-needed)))
        codes = []
        if self.wide_credit >= 1 and (not urgent or self.wide_credit >= 1.5):
            codes = self._later(state, now, 20)
            self.wide_credit -= 1
        if len(codes) < 20:
            if urgent and not codes:
                self.hot_at, self.last_center = now, center
                codes.extend(c for c in core if c not in self.inflight)
                codes = codes[:20]

            def priority(code):
                row, activity = front[code]
                gamma = (row.gamma or 0) if row else 0
                interest = (row.oi or 0) if row else 0
                volume = (row.volume or 0) if row else 0
                age = wall_time-row.quoted if row and row.quoted else 15
                # Age breaks ties among comparable risks. A stale far wing
                # cannot keep displacing the next unrequested series.
                return (code not in core, -gamma*interest,
                        -(activity[1] if activity else 0), -gamma, -interest, -volume,
                        -min(age, 15), self.last.get(code, 0), code)

            # A provider returning many holes must not turn the entire budget
            # into retries. Keep giving the first pass most of every batch.
            retry = self.repair-self.inflight-set(codes)-self.pending
            codes.extend(sorted(retry, key=priority)[:min(4, max(0, 18-len(codes)))])
            candidates = self.pending-self.inflight-set(codes)
            codes.extend(sorted(candidates, key=priority)[:20-len(codes)])
            if len(codes) < 20 and codes:
                codes.extend(self._later(state, now, 20-len(codes), codes))
        self.pending.difference_update(codes)
        self.inflight.update(codes)
        for code in codes:
            self.last[code] = now
        return codes

    def complete(self, codes, returned, day, now=None, incomplete=()):
        self.inflight.difference_update(codes)
        self.unreceived.difference_update(returned)
        if not self.unreceived and self.pass_at is not None and now is not None:
            self.receipt_duration = round(now-self.pass_at, 3)
            self.pass_at = now
            self.unreceived = self.front.copy()
        # One prompt repair per hole. Persistent omissions wait for the next
        # ordinary pass instead of starving other contracts.
        for code in codes:
            if code in self.repair:
                self.repair.discard(code)
            elif code.startswith(prefix(day)) and (code not in returned or code in incomplete):
                self.repair.add(code)

    def stats(self):
        return dict(front_seconds=self.receipt_duration, dispatch_seconds=self.duration,
                    awaiting=len(self.unreceived), pass_number=self.passes, remaining=len(self.wide),
                    wide_contracts=self.wide_count, in_flight=len(self.inflight), repairs=len(self.repair))
