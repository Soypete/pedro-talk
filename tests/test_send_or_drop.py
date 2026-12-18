"""Send it or drop it (Moshi mode): a request for Pedro never ends in silence, offline."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from pedro_bridge.moshi import PedroState
from pedro_bridge.result_voice import ResultVoice
from pedro_protocol import AgentResult, Outcome
from pedro_voice.__main__ import main as voice_main
from pedro_worker.answers import Exchange
from pedro_worker.catalog import operations, tool_definitions
from pedro_worker.config import ModelConfig, RoutingConfig, WorkerConfig
from pedro_worker.model import ModelError, OpenAICompatibleModel
from pedro_worker.send_or_drop import (
    ASK_OWNER,
    ASK_RULE,
    CANNOT_DO,
    Choice,
    build_choice_request,
    call_grammar,
    reply_tools,
)
from pedro_worker.worker import (
    TEXT_CANNOT,
    TEXT_FAILED,
    TEXT_INVALID,
    TEXT_MODEL_DOWN,
    TEXT_OUT_OF_TIME,
    TEXT_QUESTION,
)

from .helpers import eventually
from .test_moshi_result_voice import FakeSpeaker, FakeTts
from .test_tool_loop import EMAIL, REMIND, WORKFLOWS, LoopModel, calls, text, worker
from .worker_fakes import ScriptedModel, config, per_utterance, utterance

ROOT = Path(__file__).parent.parent
FALSE_DONE = "I've proposed a reminder to stretch, just say the word."
QUESTION = "Which workflow should I cancel?"
ASK = (ASK_OWNER, {"question": QUESTION})
CANNOT: tuple[str, dict[str, Any]] = (CANNOT_DO, {})


class SentModel(LoopModel):
    """``choice`` (an exception: it fails), then the replies of the work or answer calls."""

    def __init__(
        self, *replies: Any, choice: Choice | Exception = Choice.JOB, delay_s: float = 0.0
    ) -> None:
        super().__init__(*replies, delay_s=delay_s)
        self.choice = choice
        self.asked: list[str] = []
        self.last: list[Exchange | None] = []
        self.recent: list[tuple[Exchange, ...]] = []
        self.notes: list[str] = []

    async def choose(self, utterance: str, last: Exchange | None) -> Choice:
        self.asked.append("choose")
        self.last.append(last)
        if isinstance(self.choice, Exception):
            raise self.choice
        return self.choice

    async def answer(
        self, utterance: str, recent: Sequence[Exchange], now: datetime, note: str = ""
    ) -> dict[str, Any]:
        self.asked.append("answer")
        self.notes.append(note)
        self.recent.append(tuple(recent))
        return await self._next()

    async def propose(self, utterance: str) -> dict[str, Any]:
        self.asked.append("propose")
        return await self._next()

    async def work(self, utterance: str, history: list[dict[str, Any]]) -> dict[str, Any]:
        if history:
            return await self.follow_up(utterance, history)
        self.asked.append("work")
        return await self._next()

    async def insist(self, utterance: str) -> dict[str, Any]:
        self.asked.append("insist")
        return await self._next()

    async def _next(self) -> dict[str, Any]:
        reply = await super()._next()
        if isinstance(reply, Exception):
            raise reply
        return reply


async def ask(root: Path, model: SentModel, **routing: Any) -> tuple[AgentResult, Any]:
    w, _ = worker(root, model, send_or_drop=True, **routing)
    return await w.handle(utterance("remind me to stretch in ten minutes")), w


def log(root: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (root / "dev" / "transcript.jsonl").read_text().splitlines()]


# The choice ---------------------------------------------------------------------------------


async def test_a_dropped_phrase_is_silent_and_never_reaches_the_tools(root: Path) -> None:
    model = SentModel(choice=Choice.DROP)
    result, w = await ask(root, model)
    assert (result.outcome, result.text) == (Outcome.NO_ACTION, "")
    assert model.asked == ["choose"]
    assert [e["choice"] for e in log(root) if e["kind"] == "send_or_drop"] == ["DROP"]
    [entry] = per_utterance(w.audit.entries)
    assert entry.reason_class == "dropped"


@pytest.mark.parametrize("error", [ModelError("scripted"), TimeoutError()])
async def test_a_failed_choice_runs_nothing_and_is_logged(root: Path, error: Exception) -> None:
    model = SentModel(calls(EMAIL), choice=error)
    result, w = await ask(root, model)
    # The text for which Moshi's voice stays silent: it may have been chat.
    assert (result.outcome, result.operation, result.text) == (
        Outcome.FAILED, None, TEXT_MODEL_DOWN,
    )  # fmt: skip
    assert model.asked == ["choose"]
    assert w.handlers.calls == []
    assert [e["choice"] for e in log(root) if e["kind"] == "send_or_drop"] == ["FAILED"]
    [entry] = per_utterance(w.audit.entries)
    assert entry.reason_class == "model_unavailable"  # the evals count it as a failed call


async def test_a_sent_request_works_as_before(root: Path) -> None:
    model = SentModel(calls(EMAIL), text("No new email."))
    result, w = await ask(root, model)
    assert (result.outcome, result.text) == (Outcome.EXECUTED, "No new email.")
    assert model.asked == ["choose", "work"]
    assert w.handlers.calls == ["read_email_summary"]


async def test_off_by_default_and_then_there_is_no_choice(root: Path) -> None:
    assert RoutingConfig().send_or_drop is False
    model = SentModel(text("Doing great!"))
    w, _ = worker(root, model)
    result = await w.handle(utterance("how are you"))
    assert (result.outcome, result.text) == (Outcome.NO_ACTION, "Doing great!")
    assert model.asked == ["propose"]


# A sent request without a tool call -----------------------------------------------------------


@pytest.mark.parametrize(
    "lost",
    [FALSE_DONE, "I", "", f"{QUESTION}\n</think>\n\n{QUESTION}", "half <think>never closed"],
)
async def test_a_reply_without_a_tool_call_is_asked_once_more(root: Path, lost: str) -> None:
    model = SentModel(text(lost), calls(REMIND))
    result, w = await ask(root, model)
    assert model.asked == ["choose", "work", "insist"]
    assert result.outcome is Outcome.NEEDS_CONFIRMATION
    assert w.store.active() == []  # held: it still needs the read-back and the yes


async def test_the_second_call_may_read_and_go_on(root: Path) -> None:
    model = SentModel(text("I"), calls(WORKFLOWS), text("You have none."))
    result, w = await ask(root, model)
    assert (result.outcome, result.text) == (Outcome.EXECUTED, "You have none.")
    assert w.handlers.calls == ["list_workflows"]


async def test_a_question_is_spoken_after_what_is_true(root: Path) -> None:
    result, w = await ask(root, SentModel(text(QUESTION), calls(ASK)))
    assert (result.outcome, result.operation) == (Outcome.EXECUTED, None)
    assert result.text == TEXT_QUESTION.format(question=QUESTION)
    assert w.handlers.calls == []
    assert per_utterance(w.audit.entries)[0].reason_class == "question"


async def test_a_refusal_is_a_fixed_text(root: Path) -> None:
    result, _ = await ask(root, SentModel(text("I sent it."), calls(CANNOT)))
    assert (result.outcome, result.text) == (Outcome.DENIED, TEXT_CANNOT)


@pytest.mark.parametrize("second", [FALSE_DONE, "I", "", "half <think>never closed"])
async def test_twice_without_a_tool_call_is_an_honest_failure(root: Path, second: str) -> None:
    model = SentModel(text(FALSE_DONE), text(second), calls(REMIND))
    result, w = await ask(root, model)
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_FAILED)
    assert model.asked == ["choose", "work", "insist"]  # one retry, not two
    assert w.store.active() == []


async def test_a_guardrail_nudge_is_the_one_retry(root: Path) -> None:
    """The nudge asked again already, so a claim after it is not another reason to ask."""
    model = SentModel(calls(("no_such_tool", {})), text(FALSE_DONE), calls(REMIND))
    result, _ = await ask(root, model)
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_FAILED)
    assert (model.asked, model.steps) == (["choose", "work"], 2)


@pytest.mark.parametrize(
    ("second", "said"),
    [
        (calls((ASK_OWNER, {})), TEXT_INVALID),
        (calls((ASK_OWNER, {"question": "x" * 301})), TEXT_INVALID),
        (calls((CANNOT_DO, {"done": True})), TEXT_INVALID),
        (calls((ASK_OWNER, {"question": "<think>plan"})), TEXT_FAILED),  # nothing to speak
        (calls(CANNOT, REMIND), TEXT_CANNOT),
    ],
)
async def test_a_bad_reply_call_runs_nothing(root: Path, second: Any, said: str) -> None:
    result, w = await ask(root, SentModel(text("I"), second), guardrails=False)
    assert result.text == said
    assert w.handlers.calls == []
    assert w.store.active() == []


async def test_a_refusal_counts_only_in_the_retry(root: Path) -> None:
    """Qwen's first refusal is sometimes wrong, so it never is the last word."""
    assert not {ASK_OWNER, CANNOT_DO} & set(operations(("socials",)))
    result, _ = await ask(root, SentModel(calls(CANNOT)), guardrails=False)
    assert (result.outcome, result.text) == (Outcome.INVALID_PROPOSAL, TEXT_INVALID)


# A question at once -----------------------------------------------------------------------------


@pytest.mark.parametrize("together", [(ASK,), (ASK, REMIND), (REMIND, ASK), (EMAIL, ASK)])
async def test_a_question_in_the_first_call_runs_nothing(root: Path, together: Any) -> None:
    """Also beside another call: a detail is missing, so nothing is read, held or done."""
    model = SentModel(calls(*together))
    w, kei = worker(root, model, send_or_drop=True)
    result = await w.handle(utterance("set a reminder to stretch"))
    assert (result.outcome, result.operation) == (Outcome.EXECUTED, None)
    assert result.text == TEXT_QUESTION.format(question=QUESTION)
    assert result.text.startswith("I haven't done that yet.")
    assert result.pending_id is None
    assert model.asked == ["choose", "work"]  # no extra model call
    assert (kei.calls, w.handlers.calls, w.store.active()) == ([], [], [])


async def test_a_question_after_a_read_changes_nothing(root: Path) -> None:
    model = SentModel(calls(WORKFLOWS), calls(ASK))
    result, w = await ask(root, model)
    assert result.text == TEXT_QUESTION.format(question=QUESTION)
    assert w.handlers.calls == ["list_workflows"]
    assert (result.pending_id, w.store.active()) == (None, [])


async def test_with_the_switch_off_a_question_is_not_a_tool(root: Path) -> None:
    w, _ = worker(root, SentModel(calls(ASK)), guardrails=False)
    result = await w.handle(utterance("set a reminder to stretch"))
    assert (result.outcome, result.text) == (Outcome.INVALID_PROPOSAL, TEXT_INVALID)


@pytest.mark.parametrize("replies", [(ModelError("down"),), (text("I"), ModelError("down"))])
async def test_a_failed_work_call_is_not_mistaken_for_chat(root: Path, replies: Any) -> None:
    result, _ = await ask(root, SentModel(*replies))
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_FAILED)
    assert result.text != TEXT_MODEL_DOWN  # Moshi's voice does not speak that one


async def test_the_retry_stays_inside_the_time_limit(root: Path) -> None:
    model = SentModel(text("I"), calls(REMIND), delay_s=0.15)
    result, _ = await ask(root, model, reply_budget_s=0.2)
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_OUT_OF_TIME)


async def test_with_one_step_there_is_no_retry(root: Path) -> None:
    result, _ = await ask(root, SentModel(text(FALSE_DONE)), max_steps=1)
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_FAILED)


# Spoken in Moshi mode ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("replies", "said"),
    [
        ((text(QUESTION), calls(ASK)), TEXT_QUESTION.format(question=QUESTION)),
        ((text("I"), calls(CANNOT)), TEXT_CANNOT),
        ((text("I"), text("I")), TEXT_FAILED),
        ((ModelError("down"),), TEXT_FAILED),
    ],
)
async def test_moshi_is_muted_after_every_such_answer(root: Path, replies: Any, said: str) -> None:
    result, _ = await ask(root, SentModel(*replies))
    speaker = FakeSpeaker()
    speaker.release.set()
    voice = ResultVoice(config(root), FakeTts(), speaker, None)
    request = utterance()
    voice.session_start(request.session_id)
    voice.start()
    try:
        voice.reserve(request)
        voice.delivered(request, True)
        voice.activity(request.session_id, False)
        voice.result(result)
        await asyncio.wait_for(speaker.started.wait(), 1)
        assert speaker.spoken == [said]
        await eventually(lambda: voice.moshi_state() is PedroState.MUTED)
        voice.phrase_ended(request.session_id)  # the owner answers
        assert voice.moshi_state() is PedroState.NORMAL
    finally:
        await voice.close()


# What the model is sent ---------------------------------------------------------------------------


def test_the_choice_allows_three_words_and_names_the_last_exchange() -> None:
    cfg = ModelConfig(model="qwen3.8-27b")
    body = build_choice_request(cfg, "any mail")
    assert body["grammar"] == 'root ::= "JOB" | "ANSWER" | "DROP"'
    assert (body["temperature"], body["max_tokens"]) == (0, 8)
    assert "tools" not in body
    assert body["messages"][-1]["content"] == "Heard: any mail"
    after = build_choice_request(cfg, "sure", Exchange("how do I fold a map", "In half. More?"))
    assert after["messages"][-1]["content"] == (
        "Owner said before: how do I fold a map\nPedro answered: In half. More?\nHeard now: sure"
    )
    assert after["messages"][:-1] == body["messages"][:-1]  # the server caches this part


def written(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """The retry's reply: the grammar leaves room for one call and nothing else."""
    return text(json.dumps({"name": name, "arguments": args}))


@pytest.mark.parametrize(
    ("reply", "outcome", "said"),
    [
        (written(*ASK), Outcome.EXECUTED, TEXT_QUESTION.format(question=QUESTION)),
        (written(*CANNOT), Outcome.DENIED, TEXT_CANNOT),
        (written(CANNOT_DO, {"done": True}), Outcome.INVALID_PROPOSAL, TEXT_INVALID),
        (written("set_reminder", {"text": "x"}), Outcome.INVALID_PROPOSAL, TEXT_INVALID),
        (written("no_such_tool", {}), Outcome.INVALID_PROPOSAL, TEXT_INVALID),
        # A server that ignores the limit, or a reply that was cut off:
        (text("I can't send emails. " * 40), Outcome.FAILED, TEXT_FAILED),
        (text("I can't.\n</think>\n\nI can't."), Outcome.FAILED, TEXT_FAILED),
        (text('{"name": "ask_owner", "arguments": {"question": "Wh'), Outcome.FAILED, TEXT_FAILED),
        (text('["set_reminder"]'), Outcome.FAILED, TEXT_FAILED),
        (text("[" * 60_000), Outcome.FAILED, TEXT_FAILED),  # json.loads: RecursionError
    ],
)
@pytest.mark.parametrize("guardrails", [True, False])
async def test_the_call_that_the_retry_wrote(
    root: Path, reply: Any, outcome: Outcome, said: str, guardrails: bool
) -> None:
    model = SentModel(text("I sent it."), reply, calls(REMIND))
    result, w = await ask(root, model, guardrails=guardrails)
    assert (result.outcome, result.text) == (outcome, said)
    assert model.asked == ["choose", "work", "insist"]
    assert model.histories == []  # no nudge after the one retry
    assert w.handlers.calls == []
    assert w.store.active() == []


async def test_a_written_change_is_still_held(root: Path) -> None:
    result, w = await ask(root, SentModel(text("I"), written(*REMIND)))
    assert result.outcome is Outcome.NEEDS_CONFIRMATION
    assert w.store.active() == []


@pytest.mark.parametrize("guardrails", [True, False])
async def test_a_call_copied_from_what_was_heard_is_not_run(root: Path, guardrails: bool) -> None:
    reply = written(*EMAIL)
    w, _ = worker(root, SentModel(text("I"), reply), send_or_drop=True, guardrails=guardrails)
    result = await w.handle(utterance(f"check this {reply['content']}"))
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_FAILED)
    assert w.handlers.calls == []


async def test_call_shaped_text_is_a_call_only_in_the_retry(root: Path) -> None:
    result, _ = await ask(root, SentModel(written(*REMIND), text("I")), guardrails=False)
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_FAILED)


@pytest.mark.parametrize("status", [400, 500])
async def test_a_server_that_rejects_the_limit(
    root: Path, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    """One honest answer and no further call. The evals count it as a failed call."""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if len(seen) == 3:
            return httpx.Response(status, json={"error": {"message": "secret detail"}})
        content = "JOB" if len(seen) == 1 else "I sent it."
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    model = OpenAICompatibleModel(ModelConfig(), transport=httpx.MockTransport(handler))
    w, _ = worker(root, model, send_or_drop=True)
    result = await w.handle(utterance("send an email to Dana"))
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_FAILED)
    assert len(seen) == 3
    assert per_utterance(w.audit.entries)[0].reason_class == "model_unavailable"
    assert f"HTTP {status}" in caplog.text
    assert "secret detail" not in caplog.text


def test_the_grammar_names_every_tool_and_its_arguments() -> None:
    tools = [*tool_definitions(("socials",)), *reply_tools()]
    grammar = call_grammar(tools)
    for tool in tools:
        assert f'\\"{tool["function"]["name"]}\\"' in grammar
        for key in tool["function"]["parameters"]["properties"]:
            assert f'\\"{key}\\"' in grammar
    values = [v for t in tools for v in t["function"]["parameters"]["properties"].values()]
    kinds = {k.get("type") for v in values for k in v.get("anyOf", [v])}
    assert kinds <= {"string", "integer", "null", None}  # the only values it can write


def client(*contents: Any) -> tuple[OpenAICompatibleModel, list[dict[str, Any]]]:
    replies, seen = list(contents), []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        choice = {"message": {"role": "assistant", **replies.pop(0)}, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice], "usage": {"completion_tokens": 7}})

    return OpenAICompatibleModel(ModelConfig(), transport=httpx.MockTransport(handler)), seen


async def test_only_the_three_words_are_choices() -> None:
    model, _ = client({"content": "JOB"}, {"content": " DROP\n"})
    assert await model.choose("any mail", None) is Choice.JOB
    assert await model.choose("hello", None) is Choice.DROP
    for bad in ("send", "SEND it", "", None):
        model, _ = client({"content": bad})
        with pytest.raises(ModelError):
            await model.choose("any mail", None)


async def test_what_a_sent_request_is_asked_with() -> None:
    model, seen = client(*[{"content": "x"}] * 4)
    history = [{"role": "user", "content": "a nudge"}]
    await model.propose("any mail")
    await model.work("any mail", [])
    await model.work("any mail", history)
    await model.insist("any mail")
    plain, first, later, again = seen
    names = [[t["function"]["name"] for t in body["tools"]] for body in seen]
    catalog = [t["function"]["name"] for t in tool_definitions()]
    assert names == [catalog, [*catalog, ASK_OWNER], [*catalog, ASK_OWNER],
                     [*catalog, ASK_OWNER, CANNOT_DO]]  # fmt: skip
    # One sentence more than without the switch, and the same words heard.
    system, heard = plain["messages"]
    asked = [{**system, "content": f"{system['content']}\n{ASK_RULE}"}, heard]
    assert first == {**plain, "messages": asked, "tools": first["tools"]}
    assert later["messages"] == [*asked, *history]
    assert again["messages"] == asked  # the lost reply is not sent back
    # llama.cpp refuses a grammar beside active tools. With "none" it still shows them.
    assert again["tool_choice"] == "none"
    assert again["grammar"] == call_grammar(again["tools"])
    assert not {"tool_choice", "grammar"} & {*plain, *first, *later}


# The switch ---------------------------------------------------------------------------------------


def test_a_model_that_cannot_choose_is_refused(root: Path) -> None:
    with pytest.raises(ValueError, match="send_or_drop"):
        worker(root, ScriptedModel(), send_or_drop=True)


def test_the_moshi_example_only_adds_the_switch() -> None:
    plain = json.loads((ROOT / "config.pedrogpt.example.json").read_text())
    moshi = json.loads((ROOT / "config.moshi.pedrogpt.example.json").read_text())
    assert moshi == {**plain, "routing": {"send_or_drop": True}}
    assert WorkerConfig.model_validate(moshi).routing.send_or_drop


def test_the_lfm3_voice_refuses_it(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Only Moshi answers chat. Here a dropped phrase would get "I didn't find anything"."""
    voice = json.loads((ROOT / "config.voice.pedrogpt.example.json").read_text())
    voice["worker_config"] = str(ROOT / "config.moshi.pedrogpt.example.json")
    path = root / "voice.json"
    path.write_text(json.dumps(voice))
    assert voice_main(["--config", str(path), "--check"]) == 2
    assert "send_or_drop" in capsys.readouterr().err
