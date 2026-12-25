"""Ephemeral chain drill-down. No upstream requests, recording or bot state changes."""
from datetime import date, datetime
from hashlib import sha256

from .qqq_intelligence import Intelligence, series
from .qqq_levels import CONTRACT, MULTIPLIER, TRADING_TZ, calculate, expirations, mapped, trading


def qqq_inputs(collector, owner, contract, scope, now):
    """Capture a consistent publication on the collector's event loop."""
    custom = scope == "next" or scope[:1].isdigit()
    view = collector.view(owner, contract, "nearest" if custom else scope, now)
    broad = collector.display_chain
    front = collector.display_front
    display = front if view["scope"] in ("today", "nearest") and not custom else broad
    if custom and front and scope in [d.isoformat() for d in front[1]]:
        display = front
    if custom and not display:
        display = front
    if owner != collector.owner or not display or CONTRACT.fullmatch(display[0]["contract"])[1] != CONTRACT.fullmatch(contract)[1]:
        if custom:
            return dict(view, snapshot=None, status="unavailable", scope=scope,
                        reason="Individual expirations require an active chain sweep"), None
        return view, None
    data, chains, prior = display
    dates = expirations(chains, data["valued"])["all"]
    view["dates"] = [day.isoformat() for day in expirations(
        set(chains) | (set(broad[1]) if broad and broad[0]["contract"] == data["contract"] else set()),
        data["valued"])["all"]]
    if custom:
        today = datetime.fromtimestamp(data["valued"], TRADING_TZ).date()
        selected = next((d for d in dates if d > today), None) if scope == "next" else next(
            (d for d in dates if d.isoformat() == scope), None)
        if selected is not None:
            for key, result in data["scopes"].items():
                if result["expirations"] == [selected.isoformat()]:
                    view = dict(collector.view(owner, contract, key, now), dates=view["dates"])
                    break
            else:
                # Evaluate only this expiry, in isolation from the collector's running history.
                anchor = collector.view(owner, contract, next(iter(data["scopes"])), now)
                problem = collector.wide_problem if data.get("partition") == "wide" else collector.problem
                return dict(anchor, dates=view["dates"], scope=scope), (data, chains, prior, (selected,), problem)
        else:
            return dict(view, snapshot=None, status="unavailable", scope=scope,
                        reason="No complete sweep for this expiration"), None
    snap = view["snapshot"]
    if not snap or snap["available"] != data["available"]:
        return view, None
    return view, (data, chains, prior, tuple(map(date.fromisoformat, snap["expirations"])), None)


def terminal_qqq(view, inputs, *, contract, scope, detail, known=None):
    """Reuse only the same delivery, filter, projection and freshness state."""
    if not inputs:
        return qqq_detail(view, inputs, detail=detail)
    data, _, _, days, problem = inputs
    now = view["server_time"]
    remaining = expirations(days, now)["all"]
    key = (contract, scope, detail, data["contract"], data["model"], data["available"],
           data["valued"], days, remaining, view["scope"], view.get("dates"), view.get("status"),
           view.get("reason"), view.get("expires"), view.get("close"), problem, trading(now))
    revision = sha256(repr(key).encode()).hexdigest()
    if revision == known:
        return dict(unchanged=True, publication=revision, server_time=now)
    result = qqq_detail(view, inputs, detail=detail)
    if result.get("snapshot") and ("series" in result or "overlay" in result):
        result["publication"] = revision
    return result


def qqq_detail(view, inputs, *, detail=True):
    """Add the series behind a summary and flag expirations that have closed."""
    view = join_series(view, inputs, detail=detail)
    snap = view["snapshot"]
    if snap:
        days = list(map(date.fromisoformat, snap["expirations"]))
        if len(expirations(days, view["server_time"])["all"]) < len(days):
            view.update(expired=True, reason=view["reason"] or
                        "Contracts expired at the close · chart levels hidden · try Next expiration")
    return view


def join_series(view, inputs, *, detail=True):
    if not inputs:
        return view
    data, chains, prior, days, problem = inputs
    at = data["valued"]
    observation = prior.get(days)
    custom = view["scope"] == "next" or view["scope"][:1].isdigit()
    # After the close, reprice the rest of a multi-day filter from the same quotes.
    remaining = () if custom else tuple(expirations(days, view["server_time"])["all"])
    if custom or remaining and remaining != days:
        days = remaining or days
        model = Intelligence()
        try:
            result = calculate(chains, days, data["qqq"], data["ratio"], at, model)
        except ValueError:
            return dict(view, snapshot=None, status="unavailable", reason="Incomplete two-sided gamma for this expiry")
        if "flow" in result:
            result["flow"]["leaders"] = model.leaders[days][1]
        observation = model.prior.get(days)
        view["snapshot"] = {**{k: v for k, v in data.items() if k != "scopes"}, **result}
        if custom:
            expires = min(data["qqq_at"]+20, data["future_at"]+20, result["oldest"]+30, view["close"])
            now = view["server_time"]
            status = "closed" if not trading(now) else (
                "stale" if problem or not data["available"] <= now < expires else "live")
            view.update(status=status, expires=expires, reason=problem if status == "stale" else None)
    # Only the exact validated model inputs may be joined to a summary.
    if not observation or observation[0] != at:
        return view
    # Display diagnostics are derived from the same sweep. Never write them
    # into a collector snapshot, archive, committed wall or registered model.
    near = {side: {"expected": 0, "used": 0} for side in "CP"}
    for day in days:
        for row in chains[day][0]:
            if abs(row.strike-data["qqq"]) <= .02*data["qqq"]:
                near[row.side]["expected"] += 1
                near[row.side]["used"] += int(series(row) in observation[3])
    view["near_spot"] = near
    if not detail:
        # The ladder still needs every neighboring price and contract identity
        # for midpoint zones, active selections and lost-leader checks.
        view["overlay"] = [(r.side, mapped(r.strike, data["ratio"]), r.strike, r.day.isoformat(),
                            r.oi, r.gamma*r.oi*MULTIPLIER*data["qqq"]**2*.01)
                           for r in observation[3].values()]
        return view
    view["series"] = [
        dict(side=r.side, strike=r.strike, price=mapped(r.strike, data["ratio"]), expiry=r.day.isoformat(),
             oi=r.oi, volume=r.volume, iv=r.iv, source=r.source, quoted=r.quoted,
             gamma=r.gamma, delta=r.delta, theta=r.theta, vega=r.vega, rho=r.rho,
             bid=r.bid, ask=r.ask, last=r.last,
             exposure=r.gamma * r.oi * MULTIPLIER * data["qqq"]**2 * .01)
        for r in observation[3].values()
    ]
    return view
