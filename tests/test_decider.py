"""A decision has little time, less while the model is down, and never runs anything late."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from pedro_protocol import Outcome
from pedro_worker.answers import Exchange
from pedro_worker.decider import Decider
from pedro_worker.model import ModelError
from pedro_worker.send_or_drop import Choice
from pedro_worker.worker import TEXT_MODEL_DOWN

from .test_send_or_drop import SentModel
from .test_tool_loop import text, worker
from .worker_fakes import utterance

BUSY = ModelError("model answered HTTP 500", server_error=True)


class Slow:
    """Each call: how long it takes, and how it ends."""

    def __init__(self, *calls: tuple[float, Choice | ModelError]) -> None:
        self.calls = list(calls)
        self.made = 0

    async def choose(self, _text: str, _last: Exchange | None) -> Choice:
        wait, end = self.calls[self.made]
        self.made += 1
        await asyncio.sleep(wait)
        if isinstance(end, ModelError):
            raise end
        return end


async def choose(decider: Decider, model: Any, most_s: float = 10) -> tuple[Choice | None, float]:
    t0 = time.monotonic()
    got = await decider.choose(model, "hello", None, most_s)
    return got, time.monotonic() - t0


async def test_a_slow_decision_is_given_up_and_the_next_gets_less_time() -> None:
    decider = Decider(0.2, 0.05)
    model = Slow((9, Choice.JOB), (9, Choice.JOB), (0, Choice.DROP), (0.1, Choice.JOB))
    got, took = await choose(decider, model)
    assert (got, decider.down) == (None, True)
    assert 0.2 <= took < 0.4
    got, took = await choose(decider, model)
    assert got is None
    assert took < 0.15
    assert (await choose(decider, model))[0] is Choice.DROP
    assert not decider.down
    assert (await choose(decider, model))[0] is Choice.JOB  # the full time again
    await decider.aclose()


async def test_one_retry_after_a_server_error_if_it_fits() -> None:
    assert (await choose(Decider(1, 1), Slow((0, BUSY), (0, Choice.JOB))))[0] is Choice.JOB
    twice = Slow((0, BUSY), (0, BUSY), (0, Choice.JOB))
    assert (await choose(Decider(1, 1), twice))[0] is None
    assert twice.made == 2
    late = Decider(0.1, 0.1)
    assert (await choose(late, Slow((0.05, BUSY), (1, Choice.JOB))))[0] is None
    await late.aclose()
    other = Slow((0, ModelError("model made no clear choice")), (0, Choice.JOB))
    assert (await choose(Decider(1, 1), other))[0] is None
    assert other.made == 1


async def test_while_it_is_down_there_is_no_retry() -> None:
    decider = Decider(1, 1)
    model = Slow((0, BUSY), (0, BUSY), (0, BUSY), (0, Choice.JOB))
    await choose(decider, model)
    await choose(decider, model)
    assert model.made == 3


async def test_a_late_call_only_shows_that_the_model_is_back() -> None:
    decider = Decider(0.05, 0.02)
    assert (await choose(decider, Slow((0.1, Choice.JOB))))[0] is None
    assert decider.down
    await asyncio.sleep(0.1)
    assert not decider.down


async def test_the_worker_runs_nothing_for_a_phrase_without_a_decision(root: Path) -> None:
    model = SentModel(text("Ten."), choice=Choice.ANSWER)
    decide = model.choose

    async def slow(said: str, last: Exchange | None) -> Choice:
        await asyncio.sleep(0.1)
        return await decide(said, last)

    model.choose = slow  # type: ignore[method-assign, assignment]
    w, _ = worker(root, model, send_or_drop=True)
    w.decider = Decider(0.02, 0.01)
    result = await w.handle(utterance("how many"))
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_MODEL_DOWN)
    await asyncio.sleep(0.2)
    assert w.outbox.empty()  # not taken later either
    await w.decider.aclose()
