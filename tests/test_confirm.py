"""Two-phase confirmation: an allowed write is held; the owner confirms out of band (D1)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pedro_protocol import Outcome
from pedro_worker.confirm import TEXT_NO_PENDING, Confirmer
from pedro_worker.ratelimit import RateLimiter
from pedro_worker.worker import Worker

from .test_worker import make
from .worker_fakes import SCHEDULE_3PM, ScriptedKei, ScriptedModel, call, per_utterance, utterance

T0 = datetime(2026, 11, 20, 9, 0).astimezone()


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def worker(root: Path, answer: Any, kei: ScriptedKei, clock: Clock) -> Worker:
    w = make(root, ScriptedModel(answer), kei)
    w.now = clock
    return w


def confirmer(w: Worker, kei: ScriptedKei, clock: Clock) -> Confirmer:
    from pedro_worker.policy import build_evaluator

    evaluator = build_evaluator(w.config.kei, "pedro-realtime", client=kei)
    return Confirmer(w.config, w.store, evaluator, w.handlers, w.audit, now=clock)


def pending_id(text: str) -> str:
    match = re.search(r"pedro-worker confirm (p-[0-9a-f]{8})", text)
    assert match is not None, text
    return match.group(1)


async def test_an_allowed_write_is_held_not_executed(root: Path) -> None:
    clock, kei = Clock(), ScriptedKei()
    w = worker(root, SCHEDULE_3PM, kei, clock)
    result = await w.handle(utterance())
    assert result.outcome is Outcome.NEEDS_CONFIRMATION
    assert "every day at 15:00" in result.text
    pending_id(result.text)
    assert w.store.active() == []
    assert w.handlers.calls == []
    [entry] = per_utterance(w.audit.entries)
    assert (entry.decision, entry.outcome) == ("allow", "needs_confirmation")


async def test_confirm_asks_kei_again_then_executes_once(root: Path) -> None:
    clock, kei = Clock(), ScriptedKei()
    w = worker(root, SCHEDULE_3PM, kei, clock)
    pid = pending_id((await w.handle(utterance())).text)
    clock.now += timedelta(seconds=30)
    c = confirmer(w, kei, clock)
    done = await c.confirm(pid)
    assert done.outcome is Outcome.EXECUTED
    assert done.text == "Saved as wf-1: your email summary every day at 15:00."
    assert [k["tool"] for k in kei.calls] == ["schedule_workflow", "schedule_workflow"]
    [item] = w.store.active()
    assert (item.id, item.operation, item.daily_at) == ("wf-1", "read_email_summary", "15:00")
    again = await c.confirm(pid)
    assert (again.outcome, again.text) == (Outcome.DENIED, TEXT_NO_PENDING)
    assert len(w.store.active()) == 1
    assert w.audit.entries[-1].reason_class == "no_pending"


async def test_an_expired_confirmation_creates_nothing(root: Path) -> None:
    clock, kei = Clock(), ScriptedKei()
    w = worker(root, SCHEDULE_3PM, kei, clock)
    pid = pending_id((await w.handle(utterance())).text)
    clock.now += timedelta(seconds=121)
    result = await confirmer(w, kei, clock).confirm(pid)
    assert (result.outcome, result.text) == (Outcome.DENIED, TEXT_NO_PENDING)
    assert len(kei.calls) == 1  # Kei is not asked about an expired proposal
    assert w.store.active() == []


async def test_a_permit_revoked_before_confirm_creates_nothing(root: Path) -> None:
    clock, kei = Clock(), ScriptedKei()
    w = worker(root, SCHEDULE_3PM, kei, clock)
    pid = pending_id((await w.handle(utterance())).text)
    kei.answer = {"decision": "deny", "reason": "permit removed"}
    c = confirmer(w, kei, clock)
    result = await c.confirm(pid)
    assert result.outcome is Outcome.DENIED
    assert w.store.active() == []
    kei.answer = {"decision": "permit"}
    assert (await c.confirm(pid)).text == TEXT_NO_PENDING  # the denied proposal is gone


async def test_a_second_proposal_discards_the_first(root: Path) -> None:
    clock, kei = Clock(), ScriptedKei()
    w = worker(root, SCHEDULE_3PM, kei, clock)
    ticks = iter(range(0, 10_000, 100))  # each admit is 100 s after the last
    w.limiter = RateLimiter(clock=lambda: next(ticks))
    first = pending_id((await w.handle(utterance(seq=1))).text)
    clock.now += timedelta(seconds=11)
    w.model = ScriptedModel(call("set_reminder", {"in_minutes": 20, "text": "bread"}))
    second = pending_id((await w.handle(utterance(seq=2))).text)
    c = confirmer(w, kei, clock)
    assert (await c.confirm(first)).text == TEXT_NO_PENDING
    assert (await c.confirm(second)).outcome is Outcome.EXECUTED
    [item] = w.store.active()
    assert (item.kind, item.fire_at) == ("reminder", T0 + timedelta(seconds=11, minutes=20))


async def test_confirmed_cancel_cancels(root: Path) -> None:
    clock, kei = Clock(), ScriptedKei()
    w = worker(root, call("cancel_workflow", {"workflow_id": "wf-1"}), kei, clock)
    w.store.create_workflow("read_email_summary", "15:00", key="seed", now=T0)
    pid = pending_id((await w.handle(utterance())).text)
    result = await confirmer(w, kei, clock).confirm(pid)
    assert (result.outcome, result.text) == (Outcome.EXECUTED, "Cancelled wf-1.")
    assert w.store.active() == []


@pytest.mark.parametrize(
    ("held", "args", "said"),
    [
        (datetime(2026, 11, 20, 9, 0), {"at": "20:00"}, "at 8 pm"),
        (datetime(2026, 11, 20, 9, 0), {"at": "08:00"}, "tomorrow at 8 am"),
        (datetime(2026, 11, 20, 9, 0), {"in_minutes": 4620}, "on Monday, November 23 at 2 pm"),
        # The yes comes after midnight: "tomorrow" in the read-back is now today.
        (datetime(2026, 11, 20, 23, 59, 30), {"at": "08:00"}, "at 8 am"),
    ],
)
async def test_the_answer_to_the_yes_says_the_day(
    root: Path, held: datetime, args: dict[str, object], said: str
) -> None:
    clock, kei = Clock(), ScriptedKei()
    clock.now = held.astimezone()
    w = worker(root, call("set_reminder", {**args, "text": "stretch"}), kei, clock)
    w.handlers.now = clock
    pid = pending_id((await w.handle(utterance())).text)
    clock.now += timedelta(seconds=60)
    done = await confirmer(w, kei, clock).confirm(pid)
    assert done.text == f"Saved. I'll remind you {said}."


async def test_list_workflows_reads_the_store_immediately(root: Path) -> None:
    clock, kei = Clock(), ScriptedKei()
    w = worker(root, call("list_workflows", {}), kei, clock)
    w.handlers.now = clock
    w.store.create_workflow("read_email_summary", "15:00", key="a", now=T0)
    for hours in (2, 26, 74):
        w.store.create_reminder(T0 + timedelta(hours=hours), "stretch", key=f"b{hours}", now=T0)
    result = await w.handle(utterance())
    assert result.outcome is Outcome.EXECUTED
    assert result.text == (
        "You have 4: wf-1 email summary daily at 15:00; wf-2 a reminder at 11 am; "
        "wf-3 a reminder tomorrow at 11 am; wf-4 a reminder on Monday, November 23 at 11 am."
    )
    assert "stretch" not in result.text


async def test_twenty_active_items_refuse_another_create(root: Path) -> None:
    clock, kei = Clock(), ScriptedKei()
    w = worker(root, SCHEDULE_3PM, kei, clock)
    for n in range(20):
        w.store.create_workflow("read_email_summary", "15:00", key=f"k{n}", now=T0)
    result = await w.handle(utterance())
    assert result.outcome is Outcome.DENIED
    assert w.audit.entries[-1].reason_class == "rate_limited"
    assert kei.calls == []
