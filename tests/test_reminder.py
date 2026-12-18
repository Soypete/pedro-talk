"""set_reminder: validated, and timed from the moment it was held."""

from __future__ import annotations

from datetime import datetime

import pytest

from pedro_worker.catalog import ProposalError, SetReminderArgs, parse_tool_calls
from pedro_worker.handlers import reminder_time

from .worker_fakes import call


@pytest.mark.parametrize(
    ("now", "at", "expected"),
    [
        (datetime(2026, 11, 20, 9, 0), "17:45", datetime(2026, 11, 20, 17, 45)),
        (datetime(2026, 11, 20, 18, 0), "17:45", datetime(2026, 11, 21, 17, 45)),
        (datetime(2026, 11, 20, 17, 45), "17:45", datetime(2026, 11, 21, 17, 45)),
    ],
)
def test_at_is_the_next_occurrence_within_a_day(now: datetime, at: str, expected: datetime) -> None:
    args = SetReminderArgs(at=at, text="x")
    assert reminder_time(args, now.astimezone()) == expected.astimezone()


@pytest.mark.parametrize(
    "args",
    [
        {"text": "no trigger"},
        {"in_minutes": 5, "at": "10:00", "text": "both triggers"},
        {"in_minutes": 5, "text": "see https://evil.example"},
        {"in_minutes": 5, "text": "line\nbreak"},
        {"in_minutes": 5, "text": ""},
        {"in_minutes": 0, "text": "zero"},
        {"in_minutes": 5, "text": "x" * 121},
    ],
)
def test_set_reminder_arguments_are_refused(args: dict[str, object]) -> None:
    with pytest.raises(ProposalError, match="invalid_arguments"):
        parse_tool_calls(call("set_reminder", args))
