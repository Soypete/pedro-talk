"""The scheduler: every workflow fire asks Kei again; every fire happens at most once."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from haikeilabs.agentware.kei import KeiProxyAuthorizeError

from pedro_worker.audit import AuditLog
from pedro_worker.config import Identity
from pedro_worker.handlers import FixtureHandlers
from pedro_worker.policy import build_evaluator
from pedro_worker.scheduler import Scheduler
from pedro_worker.store import Store

from .worker_fakes import OWNER, ScriptedKei, config

T0 = datetime(2026, 11, 20, 9, 0).astimezone()


@dataclass
class FakeSink:
    delivered: list[tuple[str, str]] = field(default_factory=list)

    def deliver(self, item_id: str, text: str) -> None:
        self.delivered.append((item_id, text))


@dataclass
class Rig:
    store: Store
    kei: ScriptedKei
    sink: FakeSink
    audit: AuditLog
    scheduler: Scheduler
    clock: list[datetime]


def rig(root: Path, kei: ScriptedKei | None = None, store: Store | None = None) -> Rig:
    kei = kei or ScriptedKei()
    store = store or Store.open(config(root).state_db)
    sink, audit, clock = FakeSink(), AuditLog(), [T0]
    scheduler = Scheduler(
        store,
        build_evaluator(config(root).kei, "pedro-realtime", client=kei),
        FixtureHandlers(store=store),
        Identity(user_id=OWNER),
        sink,
        audit,
        now=lambda: clock[0],
    )
    return Rig(store, kei, sink, audit, scheduler, clock)


async def test_a_workflow_fire_asks_kei_for_the_inner_operation(root: Path) -> None:
    r = rig(root)
    r.store.create_workflow("read_email_summary", "15:00", key="k", now=T0)
    r.clock[0] = T0.replace(hour=15, minute=0, second=20)
    assert await r.scheduler.tick() == [("wf-1@2026-11-20", "executed")]
    [asked] = r.kei.calls
    assert (asked["tool"], asked["user_id"]) == ("read_email_summary", OWNER)
    assert r.sink.delivered == [
        ("wf-1", "wf-1: No messages in the last 24 hours.")  # no mailbox configured
    ]
    [entry] = r.audit.entries
    assert (entry.session_id, entry.operation, entry.decision, entry.outcome) == (
        "fire-wf-1@2026-11-20", "read_email_summary", "allow", "executed",
    )  # fmt: skip


async def test_a_fire_is_never_repeated_even_across_a_restart(root: Path) -> None:
    r = rig(root)
    r.store.create_workflow("read_email_summary", "15:00", key="k", now=T0)
    r.clock[0] = T0.replace(hour=15)
    await r.scheduler.tick()
    await r.scheduler.tick()
    r.store.close()
    again = rig(root)  # a restarted worker on the same file
    again.clock[0] = T0.replace(hour=15, minute=5)
    assert await again.scheduler.tick() == []
    assert len(r.sink.delivered) == 1
    assert again.sink.delivered == []
    again.clock[0] = T0.replace(hour=15) + timedelta(days=1)
    assert await again.scheduler.tick() == [("wf-1@2026-11-21", "executed")]


async def test_a_revoked_permit_stops_the_fire_but_keeps_the_workflow(root: Path) -> None:
    r = rig(root, ScriptedKei({"decision": "deny", "reason": "permit removed"}))
    r.store.create_workflow("read_email_summary", "15:00", key="k", now=T0)
    r.clock[0] = T0.replace(hour=15)
    assert await r.scheduler.tick() == [("wf-1@2026-11-20", "denied")]
    assert r.sink.delivered == []
    assert [i.id for i in r.store.active()] == ["wf-1"]
    assert r.audit.entries[0].decision == "deny"
    r.kei.answer = {"decision": "permit"}
    r.clock[0] += timedelta(days=1)
    assert await r.scheduler.tick() == [("wf-1@2026-11-21", "executed")]


async def test_kei_down_at_fire_time_means_no_run(root: Path) -> None:
    r = rig(root, ScriptedKei(error=KeiProxyAuthorizeError("proxy_unavailable", "down")))
    r.store.create_workflow("list_calendar_events", "15:00", key="k", now=T0)
    r.clock[0] = T0.replace(hour=15)
    assert await r.scheduler.tick() == [("wf-1@2026-11-20", "denied")]
    assert r.sink.delivered == []


async def test_a_reminder_is_delivered_once_without_asking_kei(root: Path) -> None:
    r = rig(root)
    r.store.create_reminder(T0 + timedelta(minutes=20), "take the bread out", key="k", now=T0)
    r.clock[0] = T0 + timedelta(minutes=19)
    assert await r.scheduler.tick() == []
    r.clock[0] = T0 + timedelta(minutes=21)
    assert await r.scheduler.tick() == [("wf-1@once", "delivered")]
    assert await r.scheduler.tick() == []
    assert r.sink.delivered == [("wf-1", "Reminder: take the bread out")]
    assert r.kei.calls == []  # TOOLS-PLAN 2a: the fire is a delivery, not a tool call
    assert "bread" not in repr(r.audit.entries)
    assert r.store.active() == []


async def test_a_cancelled_workflow_does_not_fire(root: Path) -> None:
    r = rig(root)
    r.store.create_workflow("read_email_summary", "15:00", key="k", now=T0)
    r.store.cancel("wf-1")
    r.clock[0] = T0.replace(hour=16)
    assert await r.scheduler.tick() == []
