"""Local rate limits: Kei policy has no rate field, so the worker enforces them in code."""

from __future__ import annotations

from pathlib import Path

from pedro_protocol import Outcome
from pedro_worker.ratelimit import RateLimiter
from pedro_worker.worker import TEXT_RATE_LIMITED

from .test_worker import make
from .worker_fakes import SCHEDULE_3PM, ScriptedKei, ScriptedModel, call, utterance

LIST = call("list_workflows", {})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_a_second_write_within_ten_seconds_is_refused_before_kei(root: Path) -> None:
    clock = Clock()
    kei = ScriptedKei()
    w = make(root, ScriptedModel(SCHEDULE_3PM), kei)
    w.limiter = RateLimiter(clock=clock)
    assert (await w.handle(utterance(seq=1))).outcome is Outcome.NEEDS_CONFIRMATION
    clock.now += 9.9
    second = await w.handle(utterance(seq=2))
    assert (second.outcome, second.text) == (Outcome.DENIED, TEXT_RATE_LIMITED)
    assert len(kei.calls) == 1
    assert w.audit.entries[-1].reason_class == "rate_limited"
    assert w.audit.entries[-1].decision == "not_asked"
    clock.now += 0.2
    assert (await w.handle(utterance(seq=3))).outcome is Outcome.NEEDS_CONFIRMATION


async def test_reads_are_not_held_by_the_write_spacing(root: Path) -> None:
    clock = Clock()
    w = make(root, ScriptedModel(SCHEDULE_3PM), ScriptedKei())
    w.limiter = RateLimiter(clock=clock)
    await w.handle(utterance(seq=1))
    w.model = ScriptedModel(LIST)
    assert (await w.handle(utterance(seq=2))).outcome is Outcome.EXECUTED


async def test_thirty_tool_calls_per_hour(root: Path) -> None:
    clock = Clock()
    w = make(root, ScriptedModel(LIST), ScriptedKei())
    w.limiter = RateLimiter(clock=clock)
    for seq in range(30):
        assert (await w.handle(utterance(seq=seq))).outcome is Outcome.EXECUTED
        clock.now += 60
    assert (await w.handle(utterance(seq=30))).outcome is Outcome.DENIED
    clock.now = 1000.0 + 3600  # the first call (at 1000) is now an hour old
    assert (await w.handle(utterance(seq=31))).outcome is Outcome.EXECUTED


async def test_refused_and_no_action_answers_do_not_spend_the_budget(root: Path) -> None:
    clock = Clock()
    w = make(root, ScriptedModel(call("run_shell", {})), ScriptedKei())
    w.limiter = RateLimiter(clock=clock, calls_per_hour=1)
    await w.handle(utterance(seq=1))
    w.model = ScriptedModel(None)
    await w.handle(utterance(seq=2))
    w.model = ScriptedModel(LIST)
    assert (await w.handle(utterance(seq=3))).outcome is Outcome.EXECUTED
