"""Observed-depth entries; position management is separate."""
from datetime import date, datetime, timezone
import math
from . import topbot_reclaim as reclaim

REVISION = "dom_contrarian_v1"
CONFIGURED = True
MESSAGE = "TopBot has no strategy configured. Define your strategy before starting a run."
DEFAULTS = {"revision": REVISION, "imbalance_threshold": 0.10, "persistence_seconds": 30,
            "depth_levels": 100, "initial_stop_points": 25, "trail_activation_points": 25,
            "trail_distance_points": 25, "practice_auto_resume": False,
            "daily_entry_limit_enabled": True, "fixed_bracket_session": None,
            "exit_mode": "trailing"}


def selected(params):
    return isinstance(params, dict) and params.get("revision") in (REVISION, reclaim.REVISION)


def daily_entry_limit_enabled(config):
    """Only an explicit DOM account preference disables the entry-count cap."""
    params = config.strategy_params
    return not (config.strategy_type == "topbot_adaptive" and selected(params)
                and params.get("daily_entry_limit_enabled") is False)


def normalize_params(params=None):
    if params and not selected(params):
        return {"revision": "custom_unconfigured"}
    result = dict(DEFAULTS)
    wall = reclaim.selected(params)
    if wall:
        # Keep the saved 10% threshold for the independent imbalance series.
        # Wall entries take their direction from the price reclaim.
        fixed = dict(revision=reclaim.REVISION, imbalance_direction="following", depth_levels=10,
                     persistence_seconds=0, imbalance_threshold=.1, exit_mode="fixed",
                     entry_contracts=1, fixed_bracket_session=None)
        # Accept the old fixed value on saved configurations, but never carry
        # it into new settings. Existing orders retain their own saved plan.
        if "hold_seconds" in params and params["hold_seconds"] != 120:
            raise ValueError("Wall reclaim does not support a holding timer")
        if (any(params.get(k, v) != v for k, v in fixed.items())
                or "entry_imbalance_threshold" in params):
            raise ValueError("Wall reclaim uses one MNQ, ten levels and fixed exits with no entry imbalance setting")
        params = {"initial_stop_points": 24, "take_profit_points": 36, **params, **fixed}
        result.update(fixed)
    direction = (params or {}).get("imbalance_direction", "contrarian")
    if direction not in ("contrarian", "following"):
        raise ValueError("Invalid imbalance_direction")
    if direction == "following":
        result["imbalance_direction"] = direction
    contracts = (params or {}).get("entry_contracts", 1)
    if type(contracts) is not int or contracts not in (1, 2):
        raise ValueError("TopBot supports one or two MNQ contracts")
    if contracts == 2:
        result["entry_contracts"] = contracts
    for key in ("daily_pnl_limit", "daily_loss_limit"):
        if key in (params or {}):
            limit = params[key]
            if type(limit) not in (float, int) or not math.isfinite(limit) or limit <= 0:
                raise ValueError("Invalid daily P&L limit")
            if key == "daily_loss_limit" or limit != 500:
                result[key] = limit
    mode = (params or {}).get("exit_mode", "trailing")
    if mode not in ("trailing", "fixed"):
        raise ValueError("Invalid exit_mode; expected trailing or fixed")
    result["exit_mode"] = mode
    for key in ("initial_stop_points", "take_profit_points"):
        points = (params or {}).get(key, 25)
        if (type(points) not in (int, float) or not 0 < points <= 2147483647 / 4
                or int(points * 4) != points * 4):
            raise ValueError(f"{key} must be a positive distance in MNQ quarter-point ticks")
        if points != 25 or wall:
            if mode != "fixed":
                raise ValueError("Custom bracket distances require fixed exits")
            result[key] = points
    if contracts == 2 and mode != "fixed":
        raise ValueError("Two-contract entries require fixed brackets")
    session = (params or {}).get("fixed_bracket_session")
    if session is not None:
        if not isinstance(session, str) or date.fromisoformat(session).isoformat() != session:
            raise ValueError("Invalid fixed_bracket_session; expected YYYY-MM-DD")
    result["fixed_bracket_session"] = session
    auto_resume = (params or {}).get("practice_auto_resume", False)
    if not isinstance(auto_resume, bool):
        raise ValueError("Invalid practice_auto_resume")
    result["practice_auto_resume"] = auto_resume
    auto_roll = (params or {}).get("auto_roll_mnq", False)
    if type(auto_roll) is not bool:
        raise ValueError("Invalid auto_roll_mnq")
    if auto_roll:
        result["auto_roll_mnq"] = True
    entry_limit = (params or {}).get("daily_entry_limit_enabled", True)
    if not isinstance(entry_limit, bool):
        raise ValueError("Invalid daily_entry_limit_enabled")
    result["daily_entry_limit_enabled"] = entry_limit
    for name, low, high in (("imbalance_threshold", 0, .9), ("persistence_seconds", 0, 300)):
        value = (params or {}).get(name, result[name])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"Invalid {name}")
        result[name] = value
    if "entry_imbalance_threshold" in (params or {}):
        value = params["entry_imbalance_threshold"]
        if type(value) not in (int, float) or not result["imbalance_threshold"] <= value <= .9:
            raise ValueError("Entry imbalance must be between the persistence threshold and 90%")
        if value > result["imbalance_threshold"]:
            result["entry_imbalance_threshold"] = value
    return result


def exit_mode(params, now=None):
    """Resolve new-entry policy; each open trade keeps its saved exit plan."""
    from .trading_day import trading_day_key
    if (params or {}).get("exit_mode") == "fixed":
        return "fixed"
    session = (params or {}).get("fixed_bracket_session")
    return "fixed" if session and session == trading_day_key(now or datetime.now(timezone.utc)) else "trailing"


def require_configured():
    if not CONFIGURED:
        raise ValueError(MESSAGE)


def imbalance_action(imbalance, params):
    if not imbalance:
        return "HOLD"
    buy = imbalance > 0 if params.get("imbalance_direction") == "following" else imbalance < 0
    return "BUY" if buy else "SELL"


def qualifying_action(observation, params):
    """Pure signal rule shared by runtime and offline worker-evidence replay."""
    imbalance = observation.get("imbalance", 0)
    if reclaim.selected(params):
        setup = observation.get("reclaim") or {}
        direction = setup.get("direction")
        if (not observation.get("ready") or not observation.get("episode_at")
                or direction not in (-1, 1)
                or not math.isfinite(imbalance) or abs(imbalance) > 1
                or observation.get("bid_levels") != 10 or observation.get("ask_levels") != 10
                or not 0 < observation["ask"] - observation["bid"] <= 1
                or not 2 <= direction * ((observation["ask"]+observation["bid"])/2 - setup["price"]) <= 5):
            return "HOLD"
        return "BUY" if direction == 1 else "SELL"
    if not (observation.get("ready") and abs(imbalance) > 0
            and abs(imbalance) >= params.get("entry_imbalance_threshold", params["imbalance_threshold"])
            and observation.get("episode_at")
            and observation.get("persistence_seconds", 0) >= params["persistence_seconds"]):
        return "HOLD"
    return imbalance_action(imbalance, params)


def entry_recheck_failures(depth, episode_at, action, params, *, confirm_entry_strength=False):
    if not depth.get("ready"):
        return ["depth_unavailable"]
    if reclaim.selected(params):
        if not episode_at or episode_at != depth.get("episode_at"):
            return ["episode_changed"]
        return [] if qualifying_action(depth, params) == action else ["reclaim_expired"]
    failures = []
    if not depth.get("episode_at"):
        failures.append("no_qualifying_episode")
    elif depth["episode_at"] != episode_at:
        failures.append("episode_changed")
    imbalance = depth.get("imbalance", 0)
    if not math.isfinite(imbalance) or abs(imbalance) < params["imbalance_threshold"]:
        failures.append("imbalance_below_threshold")
    elif confirm_entry_strength and abs(imbalance) < params.get("entry_imbalance_threshold", 0):
        failures.append("imbalance_below_entry_threshold")
    if depth.get("persistence_seconds", 0) < params["persistence_seconds"]:
        failures.append("persistence_too_short")
    if action != imbalance_action(imbalance, params):
        failures.append("direction_changed")
    return failures


def evaluate(candles, *, strategy_params=None, owner=None, contract_id=None, observation=None, now=None,
             trading_hours=None, reviewed_until=None):
    from .bot_service import SignalResult
    from .topbot_depth import feed
    now = now or datetime.now(timezone.utc)
    params = normalize_params(strategy_params)
    from .topbot_evidence import binding
    payload = {"strategy_type": "topbot_adaptive", "strategy_revision": params["revision"],
               "strategy_configured": selected(params), "live_routing_allowed": False,
               "implementation": binding()}
    payload["daily_entry_limit_enabled"] = params.get("daily_entry_limit_enabled", True)
    payload["exit_mode"] = exit_mode(params, now)
    if not CONFIGURED or not selected(params):
        return SignalResult("HOLD", MESSAGE, None, None, payload)
    from .topbot_session import runner_entry_pause_reason
    pause_reason = runner_entry_pause_reason(now, symbol=contract_id or "MNQ", trading_hours=trading_hours,
                                             reviewed_until=reviewed_until if reclaim.selected(params) else None)
    if pause_reason:
        payload["hold_reason"] = pause_reason
        return SignalResult("HOLD", "Trading session paused; waiting for the next session to open.",
                            None, None, payload)
    if reclaim.selected(params) and observation is None:
        return SignalResult("HOLD", "Waiting for the QQQ reclaim worker", None, None, payload)
    observation = observation if observation is not None else feed.snapshot(owner, contract_id, now=now)
    payload["depth_entry"] = observation
    if not observation.get("ready"):
        return SignalResult("HOLD", observation.get("reason", "Waiting for depth"), None, None, payload)
    action = qualifying_action(observation, params)
    if action == "HOLD":
        if reclaim.selected(params):
            return SignalResult("HOLD", "Waiting for a confirmed QQQ wall reclaim", None, None, payload)
        if ("entry_imbalance_threshold" in params and observation.get("episode_at")
                and observation.get("persistence_seconds", 0) >= params["persistence_seconds"]
                and abs(observation.get("imbalance", 0)) < params["entry_imbalance_threshold"]):
            payload["hold_reason"] = "imbalance_below_entry_threshold"
            return SignalResult("HOLD", f"Imbalance below the {params['entry_imbalance_threshold']:.0%} entry threshold",
                                None, None, payload)
        return SignalResult("HOLD", "Waiting for persistent depth imbalance", None, None, payload)
    price = observation["bid"] if action == "SELL" else observation["ask"]
    at = datetime.fromisoformat(observation["episode_at"])
    contracts = params.get("entry_contracts", 1)
    stop = params["initial_stop_points"]
    sign = 1 if action == "BUY" else -1
    payload.update(live_routing_allowed=True, signal_category="entry", protective_stop_ticks=int(stop * 4),
                   stop_loss=price - sign * stop,
                   current_position_qty=0, target_position_qty=-contracts if action == "SELL" else contracts,
                   effective_order_size=contracts)
    if payload["exit_mode"] == "fixed":
        target = params.get("take_profit_points", 25)
        payload.update(take_profit_ticks=int(target * 4), take_profit=price + sign * target,
                       fixed_bracket_session=params["fixed_bracket_session"])
    if reclaim.selected(params):
        setup = observation["reclaim"]
        return SignalResult(action, f"QQQ {setup['strike']:g}{setup['side']} reclaim at {setup['price']:g} · {action}",
                            at, price, payload)
    direction = params.get("imbalance_direction", "contrarian")
    payload["imbalance_direction"] = direction
    return SignalResult(action, f"{direction.capitalize()} {action}: {observation['bid_total']:g} bid / {observation['ask_total']:g} ask contracts",
                        at, price, payload)
