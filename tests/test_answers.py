"""Qwen answers questions, how-to and jokes itself, without tools (Moshi mode), offline."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from pedro_protocol import MAX_RESULT_TEXT_BYTES, AgentResult, Outcome, RequestTaken
from pedro_worker.answers import MAX_EXCHANGES, REMEMBER, Exchange, Kind, Talk, build_answer_request
from pedro_worker.config import ModelConfig
from pedro_worker.model import ModelError, OpenAICompatibleModel
from pedro_worker.send_or_drop import Choice, choices
from pedro_worker.worker import TEXT_MODEL_DOWN, TEXT_NO_ANSWER, Worker

from .test_send_or_drop import SentModel, log
from .test_tool_loop import EMAIL, REMIND, calls, text, worker
from .worker_fakes import per_utterance, utterance

NOW = datetime(2026, 5, 4, 9, 5).astimezone()


async def ask(
    root: Path, *replies: Any, choice: Choice = Choice.ANSWER, delay_s: float = 0.0, **routing: Any
) -> tuple[AgentResult, Worker, SentModel]:
    model = SentModel(*replies, choice=choice, delay_s=delay_s)
    w, _ = worker(root, model, send_or_drop=True, **routing)
    return await w.handle(utterance("how do I fold a map")), w, model


async def test_a_question_is_answered_aloud_without_tools(root: Path) -> None:
    result, w, model = await ask(root, text("In half, then in half again."))
    assert (result.outcome, result.operation, result.text) == (
        Outcome.EXECUTED, None, "In half, then in half again.",
    )  # fmt: skip
    assert model.asked == ["choose", "answer"]
    assert w.handlers.calls == []
    assert [e["kind"] for e in log(root)] == ["utterance", "send_or_drop", "model", "answer"]
    [entry] = per_utterance(w.audit.entries)
    assert entry.reason_class == "answer"


async def test_a_tool_call_in_an_answer_runs_nothing(root: Path) -> None:
    for call in (EMAIL, REMIND):
        result, w, _ = await ask(root, calls(call))
        assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_NO_ANSWER)
        assert w.handlers.calls == []
        assert w.store.active() == []


@pytest.mark.parametrize(
    "reply", [text(""), text("   "), text('{"name": "set_reminder", "arguments": {}}')]
)
async def test_nothing_to_say_is_said(root: Path, reply: Any) -> None:
    result, _, _ = await ask(root, reply)
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_NO_ANSWER)


async def test_a_failed_or_slow_answer_is_said(root: Path) -> None:
    result, w, _ = await ask(root, ModelError("scripted"))
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_MODEL_DOWN)
    assert per_utterance(w.audit.entries)[0].reason_class == "model_unavailable"
    result, w, _ = await ask(root, text("Late."), delay_s=1, reply_budget_s=0.1)
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_MODEL_DOWN)
    assert per_utterance(w.audit.entries)[-1].reason_class == "out_of_time"


async def test_a_long_or_cut_answer_ends_on_a_whole_sentence(root: Path) -> None:
    result, _, _ = await ask(root, text("Fold it once more. " * 60))
    assert result.text.endswith("more.")
    assert len(result.text.encode()) <= MAX_RESULT_TEXT_BYTES
    cut = {**text("Fold it. Then turn the"), "finish_reason": "length"}
    result, _, _ = await ask(root, cut)
    assert result.text == "Fold it."


async def test_markdown_is_not_spoken(root: Path) -> None:
    result, _, _ = await ask(root, text("Use **cold** water and `salt`."))
    assert result.text == "Use cold water and salt."


# The bridge is told at once -----------------------------------------------------------------


@pytest.mark.parametrize("choice", choices(one_voice=True))
async def test_the_bridge_is_told_before_the_work(root: Path, choice: Choice) -> None:
    queued: list[int] = []

    class Looks(SentModel):
        async def _next(self) -> dict[str, Any]:
            queued.append(w.outbox.qsize())
            return await super()._next()

    w, _ = worker(root, Looks(text("x"), text("x"), choice=choice), send_or_drop=True)
    request = utterance()
    await w.handle(request)
    if choice is Choice.DROP:
        assert w.outbox.empty()
        return
    own_words = choice is not Choice.JOB  # a job may read the mail
    assert w.outbox.get_nowait() == RequestTaken(request.session_id, request.seq, own_words)
    assert queued[0] == 1


async def test_without_the_switch_or_a_choice_nothing_is_taken(root: Path) -> None:
    w, _ = worker(root, SentModel(text("Hi.")))
    await w.handle(utterance())
    assert w.outbox.empty()
    w, _ = worker(root, SentModel(choice=ModelError("scripted")), send_or_drop=True)
    await w.handle(utterance())
    assert w.outbox.empty()


# What is remembered -------------------------------------------------------------------------


async def test_go_on_knows_what_was_said(root: Path) -> None:
    model = SentModel(text("First half. Go on?"), text("Then half."), choice=Choice.ANSWER)
    w, _ = worker(root, model, send_or_drop=True)
    first = utterance("how do I fold a map")
    await w.handle(first)
    await w.handle(replace(first, seq=2, text="yes"))
    said = Exchange("how do I fold a map", "First half. Go on?")
    assert model.last == [None, said]
    assert model.recent == [(), (said,)]


async def test_a_job_is_not_remembered_and_ends_the_follow_up(root: Path) -> None:
    model = SentModel(
        text("Half."), calls(EMAIL), text("Two emails from Ada."), text("Quarters."),
        choice=Choice.ANSWER,
    )  # fmt: skip
    w, _ = worker(root, model, send_or_drop=True)
    first = utterance("how do I fold a map")
    await w.handle(first)
    model.choice = Choice.JOB
    await w.handle(replace(first, seq=2, text="any mail"))
    model.choice = Choice.ANSWER
    await w.handle(replace(first, seq=3, text="and a big map"))
    assert model.last[2] is None
    assert model.recent[-1] == (Exchange("how do I fold a map", "Half."),)
    assert "Ada" not in str(model.recent)


def test_the_memory_is_short_and_ends_with_the_session() -> None:
    talk = Talk()
    for i in range(MAX_EXCHANGES + 2):
        talk.begin("s-1", i + 1, Kind.QUESTION, f"q{i}", NOW)
        talk.answered("s-1", i + 1, "a")
    assert len(talk.recent("s-1", NOW)) == MAX_EXCHANGES
    assert talk.recent("s-2", NOW) == ()
    assert talk.last("s-1", NOW + REMEMBER - timedelta(seconds=1)) is not None
    assert talk.recent("s-1", NOW + REMEMBER) == ()
    talk.begin("s-2", 1, Kind.QUESTION, "new", NOW)
    talk.answered("s-2", 1, "a")
    assert talk.recent("s-2", NOW) == (Exchange("new", "a"),)
    assert talk.recent("s-1", NOW) == ()


# What the model is sent ---------------------------------------------------------------------


def test_the_answer_request_has_no_tools_and_no_seed() -> None:
    body = build_answer_request(ModelConfig(), "and then", [Exchange("q", "a")], NOW)
    assert not {"tools", "tool_choice", "seed"} & set(body)
    roles = [m["role"] for m in body["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    assert json.loads(body["messages"][-1]["content"]) == {
        "transcript": "and then", "now": "Monday, May 4, 2026, 09:05",
    }  # fmt: skip


async def test_the_real_client_chooses_and_answers() -> None:
    says = iter(["ANSWER", "Half."])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": next(says)}}]})

    model = OpenAICompatibleModel(ModelConfig(), transport=httpx.MockTransport(handler))
    assert await model.choose("how do I fold a map", None) is Choice.ANSWER
    assert (await model.answer("how do I fold a map", (), NOW))["content"] == "Half."
