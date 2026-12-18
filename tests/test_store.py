"""The SQLite store: owner-only, restart-safe, idempotent."""

from __future__ import annotations

import os
import stat
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pedro_worker.store import Store

T0 = datetime(2026, 11, 20, 9, 0).astimezone()  # local, aware


def open_store(root: Path) -> Store:
    return Store.open(root / "state" / "pedro.sqlite3")


def test_the_file_is_owner_only(root: Path) -> None:
    open_store(root).close()
    path = root / "state" / "pedro.sqlite3"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


def test_workflows_survive_a_restart(root: Path) -> None:
    store = open_store(root)
    wf = store.create_workflow("read_email_summary", "15:00", key="p-1", now=T0)
    store.close()
    store = open_store(root)
    [item] = store.active()
    assert (item.id, item.kind, item.operation, item.daily_at) == (
        wf,
        "workflow",
        "read_email_summary",
        "15:00",
    )


def test_create_is_idempotent_on_its_key(root: Path) -> None:
    store = open_store(root)
    first = store.create_workflow("read_email_summary", "15:00", key="p-1", now=T0)
    again = store.create_workflow("read_email_summary", "15:00", key="p-1", now=T0)
    assert first == again
    assert len(store.active()) == 1


def test_ids_are_wf_numbers_shared_by_reminders(root: Path) -> None:
    store = open_store(root)
    wf = store.create_workflow("list_calendar_events", "07:30", key="p-1", now=T0)
    rm = store.create_reminder(T0 + timedelta(minutes=5), "stretch", key="p-2", now=T0)
    assert (wf, rm) == ("wf-1", "wf-2")
    assert store.cancel("wf-2") is True
    assert store.cancel("wf-2") is False
    assert [i.id for i in store.active()] == ["wf-1"]


def test_one_pending_proposal_and_it_expires(root: Path) -> None:
    store = open_store(root)
    first = store.add_pending("set_reminder", {"in_minutes": 5, "text": "a"}, now=T0)
    second = store.add_pending("cancel_workflow", {"workflow_id": "wf-1"}, now=T0)
    assert store.get_pending(first.id, now=T0) is None  # replaced
    got = store.get_pending(second.id, now=T0 + timedelta(seconds=119))
    assert got is not None
    assert (got.operation, got.args) == ("cancel_workflow", {"workflow_id": "wf-1"})
    assert store.get_pending(second.id, now=T0 + timedelta(seconds=120)) is None
    assert store.get_pending(second.id, now=T0) is None  # expired is deleted, not revived


def test_pending_survives_a_restart(root: Path) -> None:
    store = open_store(root)
    pending = store.add_pending("set_reminder", {"in_minutes": 5, "text": "a"}, now=T0)
    store.close()
    assert open_store(root).get_pending(pending.id, now=T0) is not None


def test_a_workflow_is_due_once_per_day_and_not_before_it_existed(root: Path) -> None:
    store = open_store(root)
    store.create_workflow("read_email_summary", "08:00", key="p-1", now=T0)  # 09:00 > 08:00
    assert store.due(T0 + timedelta(hours=2)) == []  # today's 08:00 predates it
    tomorrow_8 = T0 + timedelta(hours=23)
    [fire] = store.due(tomorrow_8)
    assert fire.key == "wf-1@2026-11-21"
    assert store.claim_fire(fire) is True
    assert store.claim_fire(fire) is False  # a duplicate fire is refused
    assert store.due(tomorrow_8 + timedelta(minutes=5)) == []


def test_a_claimed_fire_stays_claimed_after_a_restart(root: Path) -> None:
    store = open_store(root)
    store.create_reminder(T0 + timedelta(minutes=5), "stretch", key="p-1", now=T0)
    [fire] = store.due(T0 + timedelta(minutes=6))
    assert store.claim_fire(fire)
    store.close()
    store = open_store(root)
    assert store.due(T0 + timedelta(minutes=7)) == []
    assert store.active() == []  # a fired reminder is done


def test_the_store_refuses_a_symlink(root: Path) -> None:
    (root / "state").mkdir(mode=0o700)
    (root / "state" / "pedro.sqlite3").symlink_to(root / "elsewhere")
    with pytest.raises(OSError, match="Too many levels of symbolic links"):
        open_store(root)
