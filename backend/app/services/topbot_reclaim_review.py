"""Observations only. Sample hypothetical one-MNQ fills without broker access."""
from datetime import datetime, timezone
from time import time
from uuid import uuid4

from .topbot_reclaim_log import day_key, writer


def identity(run_id, setup):
    return f"{run_id}/{setup['approach']:.6f}"


def sample(path, at, q):
    """Use executable quotes, 250 ms minimum delay and one adverse tick each way."""
    sign = path["direction"]
    if "entry" not in path:
        if at - path["start"] > 2:
            return "entry_delay"
        if at - path["start"] < .25:
            return None
        price = q["ask"] if sign == 1 else q["bid"]
        path.update(entry=price+sign*.25, entry_at=at, mfe=0., mae=0.)
    mark = q["bid"] if sign == 1 else q["ask"]
    move = sign*(mark-path["entry"])
    path.update(mfe=max(move, path["mfe"]), mae=min(move, path["mae"]))
    if "trigger" not in path:
        if move <= -path["stop"]:
            reason = "stop"
        elif move >= path["target"]:
            reason = "target"
        elif at >= path["session_cutoff"]:
            reason = "session_cutoff"
        else:
            return None
        path.update(trigger=at, reason=reason)
    if at-path["trigger"] > 2:
        return "exit_delay"
    if at-path["trigger"] >= .25:
        points = move-.25
        path.update(exit=mark-sign*.25, exit_at=at, points=points, net=round(2*points-1.22, 2))
        return "complete"
    return None


class Review:
    def __init__(self, run, config, now):
        self.scope = str(run.user_id), int(run.account_id), int(config.id)
        self.run_id = run.id
        self.contract = config.contract_id
        self.dry_run = bool(run.dry_run)
        self.params = dict(config.strategy_params)
        self.paths = {}
        self.previous = self.setup = None
        self.coverage = None
        self.in_window = False
        self.reviewed_until = None
        self.last_pulse = 0
        self.event("monitor", now.timestamp(), contract=self.contract, run_id=run.id)

    def event(self, stage, at, source=None, **details):
        key = identity(self.run_id, source) if source else uuid4().hex
        day = day_key(source["approach"] if source else at)
        writer.submit(self.scope, day, key, stage, at, details)

    def recheck(self, signal, depth, marks):
        """First worker snapshot, separate from the later route and order receipts."""
        checked = datetime.fromisoformat(depth["checked_at"])
        confirmed = datetime.fromisoformat(signal["episode_at"])
        stages = {}
        previous = marks["checkpoint"]
        for name, value in marks.items():
            if name != "checkpoint":
                stages[name] = round((value - previous) * 1000, 3)
            previous = value
        self.event("recheck", checked.timestamp(), signal["reclaim"], ready=bool(depth.get("ready")),
                   confirmation_ms=round((checked - confirmed).total_seconds() * 1000, 3),
                   after_checkpoint_ms=stages)

    def record(self, stage, setup, at, quote=None, reason=None, book=None, *, reserved=False, recovered=False):
        if not setup:
            return
        ref = getattr(book, "evidence", None) or {}
        details = dict(setup=setup.copy(), quote=quote, reason=reason, reserved=reserved,
                       capture=ref.get("capture_id"), index=ref.get("event_index"))
        if stage == "approach":
            from .topbot_evidence import binding
            params = self.params.copy()
            params.pop("hold_seconds", None)
            details.update(contract=self.contract, run_id=self.run_id, dry_run=self.dry_run,
                           params=params, implementation=binding())
        if recovered:
            from .topbot_reclaim import session_cutoff
            now = datetime.fromtimestamp(at, timezone.utc)
            cutoff = session_cutoff(now, reviewed_until=self.reviewed_until).timestamp()
            details.update(recovered=True, session_cutoff=cutoff)
            self.paths[identity(self.run_id, setup)] = dict(model="mnq-sampled-v2", start=at, direction=setup["direction"],
                stop=self.params["initial_stop_points"], target=self.params["take_profit_points"],
                approach=setup["approach"], fees=1.22, adverse_ticks_per_fill=1, delay_ms=250, session_cutoff=cutoff)
        self.event(stage, at, setup, **details)

    def tick(self, at, quote, fault=None):
        for key, path in list(self.paths.items()):
            result = fault or ("missing_book" if not quote else sample(path, at, quote))
            if result:
                self.paths.pop(key)
                self.event("simulation", at, path, status=result, **path)

    def sample_book(self, at, now, book, owner_hash, reserved):
        from .topbot_reclaim import primary_walls, top_ten
        quote = top_ten(book, now)
        if self.paths:
            self.tick(at, quote)
        if reserved:
            view = primary_walls(owner_hash, self.contract, now, self.setup)
            self.availability(at, "MNQ depth unavailable" if not quote else "QQQ walls unavailable" if not view else None)
            self.reserved(at, quote, view, book, True)

    def availability(self, at, fault):
        if at-self.last_pulse >= 60:
            self.event("pulse", at, contract=self.contract, dropped=writer.dropped.get(self.scope, 0))
            self.last_pulse = at
        # A reset and its empty book can alternate on every tick of a single
        # outage. Record the first cause and the return of usable inputs.
        if (fault is None) != (self.coverage is None):
            self.coverage = fault
            self.event("coverage", at, reason=fault, contract=self.contract)

    def reserved(self, at, quote, view, book, active):
        # Observe approaches suppressed by the reservation separately. Never
        # touch the strategy's approach, first-attempt set, signal or timer.
        from .topbot_reclaim import approach, advance
        if not quote or not view:
            if self.setup:
                reason = "worker_inactive" if not self.in_window else "inputs_unavailable"
                self.record("decision", self.setup, at, quote, reason, book, reserved=True)
            self.previous = self.setup = None
            return
        mid = (quote["bid"] + quote["ask"])/2
        if active and not self.setup:
            self.setup = approach(self.previous, mid, at)
            self.record("approach", self.setup, at, quote, book=book, reserved=True)
        self.previous = (mid, view) if active and len(view[1]) == 2 else None
        if self.setup:
            result = advance(self.setup, mid, view, at)
            if result == "touch":
                self.record("touch", self.setup, at, quote, book=book, reserved=True)
            elif result:
                recovered = result == "recovered"
                self.record("decision", self.setup, at, quote, "reservation" if recovered else result,
                            book, reserved=True, recovered=recovered)
                self.setup = None


def observe(review, method, *args, **kwargs):
    """Isolate optional research errors from the depth and order paths."""
    if review is not None:
        try:
            getattr(review, method)(*args, **kwargs)
        except Exception as exc:
            writer.loss(review.scope, type(exc).__name__)


def route(ticket, reason, *, codes=(), decision_id=None):
    if ticket and ticket[1]:
        detector, signal = ticket
        observe(detector.review, "event", "routing", time(), signal["reclaim"],
                reason=reason, codes=list(codes), decision_id=decision_id)
