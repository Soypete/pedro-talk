"""A closing think tag with no opening one (qwen3.8-27b with thinking off), synthetic text.

The model answers, emits a stray ``</think>``, then answers again. Agentware's
``implicit_open`` makes everything before it reasoning; only the text after it is spoken
or read as a tool call. Any other unbalanced reply is not spoken: the voice says its
fallback phrase.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pedro_bridge.result_voice import ResultVoice
from pedro_protocol import Outcome
from pedro_protocol.events import MAX_RESULT_TEXT_BYTES
from pedro_voice.loop import TEXT_NO_ACTION
from pedro_worker.worker import TEXT_INVALID, spoken_answer

from .test_tool_loop import WORKFLOWS, LoopModel, calls, text, worker
from .test_voice_loop import rig
from .voice_fakes import FakeClock, FakeSpeaker, ScriptedTts
from .worker_fakes import ScriptedModel, config, per_utterance, utterance

COOKIES = "Mix flour, ginger and molasses, then bake for ten minutes."
UNBALANCED = [
    f"draft one </think> draft two </think> {COOKIES}",
    f"draft </think> more <think>plan</think> {COOKIES}",
    f"{COOKIES} <think>secret plan",
]
LIST = json.dumps({"name": "list_workflows", "arguments": {}})


@pytest.mark.parametrize(
    ("content", "spoken"),
    [
        (f"{COOKIES}\n</think>\n\n{COOKIES}", COOKIES),
        (f"<think>plan</think> draft </think> {COOKIES}", COOKIES),
        (f"draft </THINK> {COOKIES}", COOKIES),
        (f"<think>plan</think> {COOKIES}", COOKIES),  # balanced, as before
        (COOKIES, COOKIES),
        (f"draft one </think> draft two </think> {COOKIES}", ""),  # a second stray close
        # Agentware 0.20.0 returns the draft and the tag as clean text here.
        (f"draft </think> more <think>plan</think> {COOKIES}", ""),
        ("<think>secret plan, never closed", ""),
        (f"{COOKIES} <think>secret plan", ""),
        ("draft </think> half <think>secret plan", ""),
        (f"{COOKIES}</think>", ""),
        ("</think>", ""),
        (f"draft </think> {LIST}", ""),  # call-shaped text is still never spoken
    ],
)
def test_only_text_after_one_stray_close_is_spoken(content: str, spoken: str) -> None:
    assert spoken_answer(content) == spoken


def test_the_length_limit_applies_after_the_stray_close() -> None:
    answer = spoken_answer("a" * 2000 + "</think>" + "b" * 2000)
    assert answer == "b" * (MAX_RESULT_TEXT_BYTES - 3) + "..."


async def test_the_worker_speaks_the_answer_once(root: Path) -> None:
    w, _ = worker(root, LoopModel(text(f"{COOKIES}\n</think>\n\n{COOKIES}")))
    result = await w.handle(utterance("what is a recipe for ginger cookies"))
    assert (result.outcome, result.text) == (Outcome.NO_ACTION, COOKIES)


# Tool calls ------------------------------------------------------------------------------


async def test_a_native_tool_call_beside_a_stray_close_still_runs(root: Path) -> None:
    reply = {**calls(WORKFLOWS), "content": "I will look.</think>"}
    w, _ = worker(root, LoopModel(reply, text("draft </think> You have none.")))
    result = await w.handle(utterance("list my workflows"))
    assert (result.outcome, result.text) == (Outcome.EXECUTED, "You have none.")
    assert w.handlers.calls == ["list_workflows"]


async def test_a_call_written_as_text_after_the_stray_close_runs_once(root: Path) -> None:
    w, _ = worker(root, LoopModel(text(f"{LIST}\n</think>\n{LIST}"), text("None.")))
    result = await w.handle(utterance("list my workflows"))
    assert result.text == "None."
    assert w.handlers.calls == ["list_workflows"]


@pytest.mark.parametrize(
    ("content", "spoken"),
    [(f"{LIST}\n</think>\n{COOKIES}", COOKIES), (f"<think>maybe {LIST}", "")],
)
async def test_a_call_inside_the_reasoning_never_runs(
    root: Path, content: str, spoken: str
) -> None:
    w, _ = worker(root, LoopModel(text(content)))
    result = await w.handle(utterance("what is a recipe for ginger cookies"))
    assert (result.outcome, result.text) == (Outcome.NO_ACTION, spoken)
    assert w.handlers.calls == []


@pytest.mark.parametrize("content", UNBALANCED)
async def test_a_native_tool_call_in_an_unbalanced_reply_is_refused(
    root: Path, content: str
) -> None:
    w, kei = worker(root, LoopModel({**calls(WORKFLOWS), "content": content}))
    result = await w.handle(utterance("list my workflows"))
    assert (result.outcome, result.text) == (Outcome.INVALID_PROPOSAL, TEXT_INVALID)
    assert w.audit.entries[-1].reason_class == "malformed_reasoning"
    assert (w.handlers.calls, kei.calls) == ([], [])


@pytest.mark.parametrize("content", UNBALANCED)
async def test_an_unbalanced_final_answer_leaves_the_read_results(root: Path, content: str) -> None:
    w, _ = worker(root, LoopModel(calls(WORKFLOWS), text(content)))
    result = await w.handle(utterance("list my workflows"))
    assert (result.outcome, result.text) == (
        Outcome.EXECUTED,
        "You have no workflows or reminders.",
    )


async def test_reasoning_before_the_stray_close_is_measured_not_kept(root: Path) -> None:
    w, _ = worker(root, LoopModel(text(f"secret draft</think>{COOKIES}")))
    await w.handle(utterance("what is a recipe for ginger cookies"))
    [entry] = per_utterance(w.audit.entries)
    assert entry.reasoning_chars == len("secret draft")
    assert "secret draft" not in json.dumps(entry.__dict__)


# Never silent ----------------------------------------------------------------------------


@pytest.mark.parametrize("content", ["draft</think>", *UNBALANCED])
async def test_the_lfm_loop_says_the_fallback_when_nothing_is_left(
    root: Path, content: str
) -> None:
    r = rig(root)
    r.worker.model = ScriptedModel(message=text(content))
    await r.ask("what is a recipe for ginger cookies")
    assert r.said == [TEXT_NO_ACTION]


@pytest.mark.parametrize("last", ["draft</think>", "", "<think>secret"])
async def test_an_empty_answer_after_a_nudge_is_not_silent(root: Path, last: str) -> None:
    """Step 1 names an unknown tool and is nudged; step 2 has nothing to say."""
    w, _ = worker(root, LoopModel(calls(("no_such_tool", {})), text(last)))
    request = utterance("hello")
    result = await w.handle(request)
    assert (result.outcome, result.text) == (Outcome.NO_ACTION, "")  # the voice's fallback
    voice = ResultVoice(config(root), ScriptedTts(), FakeSpeaker(FakeClock()), None)
    voice.session_start(request.session_id)
    voice.reserve(request)
    voice.delivered(request, True)
    voice.result(result)
    assert voice._queue.empty()  # Moshi handles chat: its result voice stays silent
