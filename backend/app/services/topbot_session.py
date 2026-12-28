"""Session boundaries for TopBot runners and the legacy regular-session rule."""
from datetime import datetime, time, timedelta, timezone

from .trading_day import TRADING_TZ, as_utc, futures_holiday_schedule, futures_session_is_open, trading_day_date

HORIZON = timedelta(minutes=15)
CLOSE_BUFFER = timedelta(minutes=2)
TOPSTEP_FLAT_TIME = time(16, 10)  # Topstep terms: 15:10 America/Chicago.
RUNNER_OPEN = time(9, 30)
RUNNER_CLOSE = time(14, 30)


def runner_open_time(trading_hours: tuple[str | None, str | None] | None) -> time:
    # Older configs saved 00:00–23:59 while the runner enforced the daytime window.
    if trading_hours == ("00:00", RUNNER_CLOSE.isoformat(timespec="minutes")):
        return time.min
    return RUNNER_OPEN


def flat_deadline(now: datetime, *, symbol: str = "MNQ") -> datetime:
    day = trading_day_date(now)
    holiday = futures_holiday_schedule(day, symbol=symbol)
    close = holiday.early_close if holiday and holiday.early_close else time(17)
    if holiday and holiday.full_close:
        close = time(0)
    return datetime.combine(day, min(close, TOPSTEP_FLAT_TIME), TRADING_TZ).astimezone(timezone.utc)


def runner_window(now: datetime, *, symbol: str = "MNQ", trading_hours=None) -> tuple[datetime, datetime]:
    """Return today's New York entry window and flatten cutoff in UTC."""
    day = as_utc(now).astimezone(TRADING_TZ).date()
    opens = datetime.combine(day, runner_open_time(trading_hours), TRADING_TZ).astimezone(timezone.utc)
    closes = datetime.combine(day, RUNNER_CLOSE, TRADING_TZ).astimezone(timezone.utc)
    return opens, min(closes, flat_deadline(now, symbol=symbol) - CLOSE_BUFFER)


def runner_entry_boundary_reason(now: datetime, *, symbol: str = "MNQ", trading_hours=None,
                                 reviewed_until: datetime | None = None) -> str | None:
    now = as_utc(now)
    if reviewed_until is not None:
        from .topbot_reclaim import entry_open
        return None if entry_open(now, reviewed_until=reviewed_until) else "outside_session"
    opens, closes = runner_window(now, symbol=symbol, trading_hours=trading_hours)
    if not opens <= now < closes:
        return "outside_session"
    return None


def runner_entry_pause_reason(now: datetime, *, symbol: str = "MNQ", trading_hours=None,
                              reviewed_until: datetime | None = None) -> str | None:
    """Skip signal generation during scheduled downtime, before entry risk checks."""
    if not futures_session_is_open(now, symbol=symbol):
        return "exchange_session_closed"
    return runner_entry_boundary_reason(now, symbol=symbol, trading_hours=trading_hours, reviewed_until=reviewed_until)


def entry_boundary_reason(now: datetime, *, decision_at: datetime | None = None,
                          symbol: str = "MNQ", regular_only: bool = True) -> str | None:
    now = as_utc(now)
    decision = as_utc(decision_at or now)
    if decision > now:
        return "decision_not_closed"
    if decision + HORIZON + CLOSE_BUFFER > flat_deadline(now, symbol=symbol) or now >= flat_deadline(now, symbol=symbol) - CLOSE_BUFFER:
        return "entry_too_close_to_session_close"
    if not futures_session_is_open(now, symbol=symbol):
        return "exchange_session_closed"
    local = decision.astimezone(TRADING_TZ)
    end = (decision + HORIZON).astimezone(TRADING_TZ)
    if regular_only and (not time(9, 35) <= local.time() <= time(15, 30)
                         or end.date() != local.date() or end.time() > time(15, 45)):
        return "outside_research_session"
    return None


def exit_deadline(now: datetime, *, decision_at: datetime | None = None, symbol: str = "MNQ") -> datetime:
    # Align with the researched third-bar close, not delayed submission time.
    return min(as_utc(decision_at or now) + HORIZON, flat_deadline(now, symbol=symbol) - CLOSE_BUFFER)
