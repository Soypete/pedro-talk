"""What Pedro says and what is stored are the same moment, also across a clock change."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pedro_voice.confirmation import StoreConfirmation

from .test_confirm import Clock, confirmer, worker
from .worker_fakes import ScriptedKei, call, utterance

DENVER = "America/Denver"
"""Clocks go from 2:00 to 3:00 on 2027-03-14, and from 2:00 back to 1:00 on 2026-11-01."""
PHOENIX = "America/Phoenix"
"""No clock change."""
MIDNIGHT_DST = "CST5CDT,M3.2.0/0,M11.1.0/1"
"""A fixed midnight DST rule, independent of the machine's timezone database."""


@pytest.fixture
def zone(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """Set the machine's time zone."""

    def use(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    ("name", "held", "args", "fires", "said"),
    [
        # Spring: the night is an hour shorter.
        (DENVER, "2027-03-13T20:00-07:00", {"in_minutes": 720},
         "2027-03-14T09:00:00-06:00", "tomorrow at 9 am"),
        (DENVER, "2027-03-13T20:00-07:00", {"at": "08:00"},
         "2027-03-14T08:00:00-06:00", "tomorrow at 8 am"),
        (DENVER, "2027-03-13T20:00-07:00", {"at": "01:30"},
         "2027-03-14T01:30:00-07:00", "tomorrow at 1:30 am"),
        # 2:30 does not exist that night: an hour later, and said so.
        (DENVER, "2027-03-13T20:00-07:00", {"at": "02:30"},
         "2027-03-14T03:30:00-06:00", "tomorrow at 3:30 am"),
        (DENVER, "2027-03-14T01:45-07:00", {"in_minutes": 45},
         "2027-03-14T03:30:00-06:00", "at 3:30 am"),
        (DENVER, "2027-03-14T03:45-06:00", {"at": "02:30"},
         "2027-03-15T02:30:00-06:00", "tomorrow at 2:30 am"),
        # Autumn: the night is an hour longer.
        (DENVER, "2026-10-31T20:00-06:00", {"in_minutes": 720},
         "2026-11-01T07:00:00-07:00", "tomorrow at 7 am"),
        (DENVER, "2026-10-31T20:00-06:00", {"at": "08:00"},
         "2026-11-01T08:00:00-07:00", "tomorrow at 8 am"),
        (DENVER, "2026-11-01T00:30-06:00", {"at": "00:15"},
         "2026-11-02T00:15:00-07:00", "tomorrow at 12:15 am"),
        # 1:30 comes twice: the next one.
        (DENVER, "2026-10-31T20:00-06:00", {"at": "01:30"},
         "2026-11-01T01:30:00-06:00", "tomorrow at 1:30 am"),
        (DENVER, "2026-11-01T01:45-06:00", {"at": "01:30"},
         "2026-11-01T01:30:00-07:00", "at 1:30 am"),
        (DENVER, "2026-11-01T01:45-07:00", {"at": "01:30"},
         "2026-11-02T01:30:00-07:00", "tomorrow at 1:30 am"),
        (DENVER, "2026-11-01T01:30-06:00", {"in_minutes": 60},
         "2026-11-01T01:30:00-07:00", "at 1:30 am"),
        # Held just before the change, read back and approved after it.
        (DENVER, "2026-11-01T01:59:50-06:00", {"at": "01:30"},
         "2026-11-01T01:30:00-07:00", "at 1:30 am"),
        # The same nights without a clock change.
        (PHOENIX, "2027-03-13T20:00-07:00", {"in_minutes": 720},
         "2027-03-14T08:00:00-07:00", "tomorrow at 8 am"),
        (PHOENIX, "2027-03-13T20:00-07:00", {"at": "02:30"},
         "2027-03-14T02:30:00-07:00", "tomorrow at 2:30 am"),
        (PHOENIX, "2026-11-01T01:45-07:00", {"at": "01:30"},
         "2026-11-02T01:30:00-07:00", "tomorrow at 1:30 am"),
    ],
)  # fmt: skip
async def test_a_reminder_fires_when_pedro_says(
    root: Path,
    zone: Callable[[str], None],
    name: str,
    held: str,
    args: dict[str, object],
    fires: str,
    said: str,
) -> None:
    zone(name)
    clock, kei = Clock(), ScriptedKei()
    clock.now = datetime.fromisoformat(held).astimezone()
    w = worker(root, call("set_reminder", {**args, "text": "stretch"}), kei, clock)
    w.handlers.now = clock

    offered = await w.handle(utterance())
    assert offered.text.startswith(f"Remind you {said}: stretch. ")
    assert offered.pending_id is not None

    clock.now = (clock.now + timedelta(seconds=30)).astimezone()
    back = StoreConfirmation(w.config, now=clock).read_back(offered.pending_id)
    assert back is not None
    assert back.offer == f"Remind you {said}: stretch."

    done = await confirmer(w, kei, clock).confirm(offered.pending_id)
    assert done.text == f"Saved. I'll remind you {said}."
    [item] = w.store.active()
    assert item.fire_at is not None
    assert item.fire_at.replace(second=0, microsecond=0).isoformat() == fires
    assert w.store.due(item.fire_at - timedelta(seconds=1)) == []
    assert len(w.store.due(item.fire_at)) == 1


async def test_the_day_is_right_when_the_clock_changes_at_midnight(
    root: Path, zone: Callable[[str], None]
) -> None:
    """Held at 23:59, and the approval ends after the change from 0:00 to 1:00."""
    zone(MIDNIGHT_DST)
    clock = Clock()
    clock.now = datetime.fromisoformat("2027-03-13T23:59-05:00").astimezone()
    w = worker(root, call("set_reminder", {"at": "08:00", "text": "stretch"}), ScriptedKei(), clock)
    offered = await w.handle(utterance())
    assert offered.pending_id is not None
    back = StoreConfirmation(w.config, now=clock).read_back(offered.pending_id)
    assert back is not None
    assert back.offer == "Remind you tomorrow at 8 am: stretch."
    assert offered.text.startswith(back.offer)


async def test_pending_hold_time_survives_midnight_clock_change(
    root: Path, zone: Callable[[str], None]
) -> None:
    zone(MIDNIGHT_DST)
    clock = Clock()
    clock.now = datetime.fromisoformat("2027-03-13T23:59:00-05:00").astimezone()
    w = worker(root, call("set_reminder", {"at": "08:00", "text": "stretch"}), ScriptedKei(), clock)
    offered = await w.handle(utterance())
    assert offered.pending_id is not None
    pending = w.store.get_pending(offered.pending_id, now=clock())
    assert pending is not None
    assert pending.held_at.isoformat() == "2027-03-13T23:59:00-05:00"
