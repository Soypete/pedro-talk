"""Pedro is the only voice (``routing.one_voice``): the worker's side, offline."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from pedro_protocol import Outcome, RequestHandedOver, RequestTaken
from pedro_worker.answers import ANSWER_PROMPT, CHAT_NOTE, CLOCK_NOTE, MAIL_NOTE
from pedro_worker.config import ModelConfig, RoutingConfig, WorkerConfig
from pedro_worker.model import ModelError, OpenAICompatibleModel
from pedro_worker.send_or_drop import CHOICE_PROMPT, EXAMPLES, Choice, build_choice_request, choices
from pedro_worker.worker import TEXT_MODEL_DOWN

from .helpers import eventually
from .test_answers import NOW
from .test_assistant_worker import FakeDriver
from .test_email_to_assistant import HAND_OVER, SAID, WORDS, make
from .test_send_or_drop import SentModel, log
from .test_tool_loop import calls, text, worker
from .worker_fakes import utterance

ROOT = Path(__file__).parent.parent


def test_it_needs_the_choice() -> None:
    assert not RoutingConfig().one_voice
    with pytest.raises(ValidationError, match="send_or_drop"):
        RoutingConfig(one_voice=True)


async def test_small_talk_is_answered_aloud_without_tools(root: Path) -> None:
    model = SentModel(text("Morning! Good to hear you."), choice=Choice.CHAT)
    w, _ = worker(root, model, send_or_drop=True, one_voice=True)
    said = utterance("good morning")
    result = await w.handle(said)
    assert (result.outcome, result.operation) == (Outcome.EXECUTED, None)
    assert result.text == "Morning! Good to hear you."
    assert w.outbox.get_nowait() == RequestTaken(said.session_id, said.seq, own_words=True)
    assert model.asked == ["choose", "answer"]
    assert model.notes == [f"{CLOCK_NOTE}\n{CHAT_NOTE}"]
    assert next(e for e in log(root) if e["kind"] == "send_or_drop")["choice"] == "CHAT"


async def test_what_is_not_for_pedro_gets_silence(root: Path) -> None:
    model = SentModel(choice=Choice.DROP)
    w, _ = worker(root, model, send_or_drop=True, one_voice=True)
    result = await w.handle(utterance("oh"))
    assert (result.outcome, result.text) == (Outcome.NO_ACTION, "")
    assert w.outbox.empty()


@pytest.mark.parametrize("one_voice", [True, False])
async def test_a_question_is_asked_as_before(root: Path, one_voice: bool) -> None:
    model = SentModel(text("Five."), choice=Choice.ANSWER)
    w, _ = worker(root, model, send_or_drop=True, one_voice=one_voice)
    await w.handle(utterance("how many"))
    assert model.notes == [CLOCK_NOTE if one_voice else ""]


@pytest.mark.parametrize("choice", [Choice.CHAT, Choice.ANSWER])
async def test_while_pi_works_the_model_knows_that_it_has_seen_no_email(
    root: Path, choice: Choice
) -> None:
    driver = FakeDriver({"say": SAID})
    driver.go.clear()
    model = SentModel(calls(HAND_OVER), text("Glad to hear it."), text("Anytime."))
    w = make(root, model, driver, one_voice=True)
    mail = asyncio.create_task(w.handle(utterance(WORDS)))
    await eventually(lambda: len(driver.requests) == 1)
    model.choice = choice
    assert (await w.handle(utterance("what a day", seq=2))).text == "Glad to hear it."
    assert MAIL_NOTE in model.notes[0]
    assert (CHAT_NOTE in model.notes[0]) is (choice is Choice.CHAT)
    driver.go.set()
    assert (await mail).text == SAID
    assert SAID not in str(model.recent)
    await w.handle(utterance("thank you", seq=3))
    assert MAIL_NOTE not in model.notes[1]
    assert sum(isinstance(w.outbox.get_nowait(), RequestHandedOver) for _ in range(4)) == 1


async def test_no_choice_is_no_chat(root: Path) -> None:
    model = SentModel(choice=ModelError("scripted"))
    w, _ = worker(root, model, send_or_drop=True, one_voice=True)
    result = await w.handle(utterance("good morning"))
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_MODEL_DOWN)


# What the model is sent ---------------------------------------------------------------------


def test_only_this_mode_offers_chat() -> None:
    old = build_choice_request(ModelConfig(), "hello", None)
    new = build_choice_request(ModelConfig(), "hello", None, one_voice=True)
    assert ['"CHAT"' in b["grammar"] for b in (old, new)] == [False, True]
    assert old["messages"][0]["content"] == CHOICE_PROMPT
    assert len(old["messages"]) == 2 + 2 * len(EXAMPLES)
    system = new["messages"][0]["content"]
    assert all(f"{c}:" in system for c in choices(one_voice=True))
    assert "Somebody else" not in system  # nobody else makes small talk
    shown = {m["content"] for m in new["messages"] if m["role"] == "assistant"}
    assert shown == {c.value for c in choices(one_voice=True)}


async def test_the_real_client_in_both_modes() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "CHAT"}}]})

    transport = httpx.MockTransport(handler)
    model = OpenAICompatibleModel(ModelConfig(), transport=transport, one_voice=True)
    assert await model.choose("hello", None) is Choice.CHAT
    await model.answer("hello", (), NOW, CHAT_NOTE)
    assert seen[-1]["messages"][0]["content"] == f"{ANSWER_PROMPT}\n{CHAT_NOTE}"
    assert "tools" not in seen[-1]
    with pytest.raises(ModelError):
        await OpenAICompatibleModel(ModelConfig(), transport=transport).choose("hello", None)


# The example files --------------------------------------------------------------------------


@pytest.mark.parametrize("pi", ["", "-pi"])
def test_the_examples_are_moshi_mode_with_one_voice(pi: str) -> None:
    moshi = json.loads((ROOT / f"config.moshi{pi}.pedrogpt.example.json").read_text())
    raw = json.loads((ROOT / f"config.one-voice{pi}.pedrogpt.example.json").read_text())
    assert WorkerConfig.model_validate(raw).routing.one_voice
    del raw["routing"]["one_voice"]
    assert raw == moshi
