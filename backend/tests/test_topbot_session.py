from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services.topbot_runner import runner_plan
from app.services.topbot_session import entry_boundary_reason, exit_deadline

ET = ZoneInfo("America/New_York")


@pytest.mark.parametrize("value", ["2026-09-24T16:50", "2026-09-25T16:50", "2026-11-26T12:50"])
def test_horizon_must_finish_before_close_with_buffer(value):
    assert entry_boundary_reason(datetime.fromisoformat(value).replace(tzinfo=ET)) == "entry_too_close_to_session_close"


@pytest.mark.parametrize("hour,minute", [(2, 0), (20, 0), (15, 35)])
def test_unresearched_hours_abstain(hour, minute):
    assert entry_boundary_reason(datetime(2026, 9, 24, hour, minute, tzinfo=ET)) == "outside_research_session"


def test_deadline_uses_decision_clock_and_early_close():
    decision = datetime(2026, 9, 24, 10, 0, tzinfo=ET)
    assert exit_deadline(decision+timedelta(seconds=100), decision_at=decision) == decision+timedelta(minutes=15)
    late = datetime(2026, 11, 26, 12, 50, tzinfo=ET)
    assert exit_deadline(late).astimezone(ET).strftime("%H:%M") == "12:58"


@pytest.mark.parametrize("value,deadline", [
    ("2026-07-07T09:30", "2026-07-07T14:30"),
    ("2026-11-02T14:29:59", "2026-11-02T14:30"),
    ("2026-11-26T10:00", "2026-11-26T12:58"),
])
@pytest.mark.parametrize("mode", ["fixed", "trailing"])
def test_runner_saves_session_flatten_cutoff(value, deadline, mode):
    now = datetime.fromisoformat(value).replace(tzinfo=ET)
    cutoff = datetime.fromisoformat(deadline).replace(tzinfo=ET)
    assert datetime.fromisoformat(runner_plan(now, exit_mode=mode)["deadline"]) == cutoff


@pytest.mark.parametrize("day,entry_end,position_end", [
    ("2026-07-07", "14:30", "16:07"),
    ("2026-12-28", "14:30", "16:07"),
    ("2026-11-27", "13:00", "13:00"),
    ("2026-12-24", "13:00", "13:00"),
    ("2026-12-25", "10:00", "10:00"),
])
def test_wall_position_window_does_not_extend_entries_or_short_sessions(day, entry_end, position_end):
    from app.services.topbot_reclaim import entry_open, position_cutoff, session_cutoff

    def local(clock):
        return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=ET)

    assert session_cutoff(local("10:00")) == local(entry_end)
    assert position_cutoff(local("10:00")) == local(position_end)
    assert position_cutoff(local("10:00"), policy="equity_close") == min(local("16:00"), local(position_end))
    assert not entry_open(local(entry_end))
    assert not entry_open(local("15:00"))
    assert not entry_open(local("16:06"))


def test_wall_position_close_is_clamped_by_an_earlier_buffered_futures_limit(monkeypatch):
    from app.services.topbot_reclaim import position_cutoff
    prepared = datetime(2026, 12, 29, 11, tzinfo=ET)
    limit = prepared.replace(hour=16, minute=5)
    monkeypatch.setattr("app.services.topbot_session.flat_deadline", lambda now: limit)
    assert position_cutoff(prepared) == limit - timedelta(minutes=2)


@pytest.mark.parametrize("day,end", [("2026-12-28", "14:30"), ("2026-07-07", "14:30"), ("2026-12-24", "13:00")])
def test_reviewed_deadline_reserves_the_full_entry_buffer(day, end):
    from app.services.topbot_reclaim import entry_open
    from app.services.topbot_session import runner_entry_pause_reason
    close = datetime.fromisoformat(f"{day}T{end}").replace(tzinfo=ET)
    last = close - timedelta(seconds=126)
    requested = close.replace(hour=16, minute=0)
    for at, allowed in ((last, True), (last + timedelta(microseconds=1), False),
                        (close.replace(hour=9, minute=29), False), (close, False)):
        assert entry_open(at, reviewed_until=requested) is allowed
        assert (runner_entry_pause_reason(at, reviewed_until=requested) is None) is allowed
