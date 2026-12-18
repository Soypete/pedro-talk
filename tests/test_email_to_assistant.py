"""Moshi mode with an assistant: Qwen sorts as before, and only email goes to Pi. Offline."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from pedro_agents.openshell import SandboxTimeout, SandboxUnavailable, provider_for
from pedro_agents.openshell_config import load_openshell_config
from pedro_protocol import (
    AgentResult,
    Outcome,
    RequestHandedOver,
    RequestTaken,
    decode_line,
    encode_line,
)
from pedro_protocol.ipc import LineWriter, OwnerSocket
from pedro_worker.assistant import TEXT_BUSY, TEXT_NOT_READY, TEXT_TIMEOUT, TEXT_UNAVAILABLE
from pedro_worker.config import (
    AssistantConfig,
    DebugConfig,
    ModelConfig,
    RoutingConfig,
    WorkerConfig,
)
from pedro_worker.model import OpenAICompatibleModel
from pedro_worker.policy import build_evaluator
from pedro_worker.scheduler import FIRE_PROMPTS
from pedro_worker.send_or_drop import ASK_ASSISTANT, Choice
from pedro_worker.worker import (
    TEXT_INVALID,
    TEXT_NOTHING_YET,
    TEXT_ONE_AT_A_TIME,
    TEXT_ONLY_EMAIL,
    Worker,
)

from .helpers import eventually
from .test_assistant_worker import REMIND as PI_REMINDS
from .test_assistant_worker import T0, FakeDriver, logged
from .test_assistant_worker import make as make_assistant
from .test_send_or_drop import SentModel
from .test_tool_loop import EMAIL, REMIND, WORKFLOWS, calls, text
from .test_worker_e2e import running_worker
from .worker_fakes import ScriptedKei, config, per_utterance, utterance

ROOT = Path(__file__).parent.parent
HAND_OVER: tuple[str, dict[str, Any]] = (ASK_ASSISTANT, {})
SAID = "An email from Ada says the mic check moved to four."
WORDS = "did Ada write about the mic check?"


@pytest.fixture(autouse=True)
def _zone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pedro_worker.assistant.local_time_zone", lambda: "America/Denver")


def settings(root: Path, *, one_voice: bool = False, **assistant: Any) -> WorkerConfig:
    body = config(root, audit=True).model_dump()
    body["routing"] = RoutingConfig(send_or_drop=True, one_voice=one_voice)
    body["assistant"] = AssistantConfig(
        openshell_config=root / "openshell.json", drafts_dir=root / "drafts", **assistant
    )
    body["transcript_log"] = root / "logs" / "conversation.jsonl"
    body["debug"] = DebugConfig(conversation_log=True)
    return WorkerConfig.model_validate(body)


def make(
    root: Path, model: Any, driver: FakeDriver, kei: ScriptedKei | None = None, **assistant: Any
) -> Worker:
    cfg = settings(root, **assistant)
    evaluator = build_evaluator(cfg.kei, "pedro-realtime", client=kei or ScriptedKei())
    w = Worker(cfg, model, evaluator, driver=driver, pi_logs=root / "pi")
    w.now = lambda: T0
    return w


# Who gets what ------------------------------------------------------------------------------


async def test_pi_gets_the_owners_words_and_its_answer_is_spoken(root: Path) -> None:
    driver, model = FakeDriver({"say": SAID}), SentModel(calls(HAND_OVER))
    w = make(root, model, driver)
    result = await w.handle(utterance(WORDS))
    assert (result.outcome, result.operation, result.text) == (
        Outcome.EXECUTED, ASK_ASSISTANT, SAID,
    )  # fmt: skip
    assert [r.task for r in driver.requests] == [WORDS]
    assert model.asked == ["choose", "work"]  # no step after it: Qwen never sees the answer
    taken = w.outbox.get_nowait()
    assert isinstance(taken, RequestTaken)
    assert not taken.own_words  # so it is always said aloud, never told to Moshi
    assert w.handlers.calls == []


# The front end is told when Pi really has it ---------------------------------------------------


def sent(w: Worker) -> list[Any]:
    return [w.outbox.get_nowait() for _ in range(w.outbox.qsize())]


async def test_the_front_end_is_told_once_while_pi_already_works(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    driver.go.clear()
    w = make(root, SentModel(calls(HAND_OVER), calls(HAND_OVER)), driver)
    first = asyncio.create_task(w.handle(utterance(WORDS)))
    taken = await w.outbox.get()
    told = await w.outbox.get()
    assert isinstance(taken, RequestTaken)
    assert told == RequestHandedOver(taken.session_id, taken.utterance_seq)
    await eventually(lambda: len(driver.requests) == 1)
    assert not first.done()
    await w.handle(utterance("any mail from Ada", seq=2))  # Pi is busy
    assert [type(e) for e in sent(w)] == [RequestTaken]
    driver.go.set()
    await first
    assert sent(w) == []


async def test_it_is_not_told_when_pi_is_not_ready(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    driver.ready.clear()
    w = make(root, SentModel(calls(HAND_OVER)), driver)
    preparing = asyncio.create_task(w.assistant.prepare())  # type: ignore[union-attr]
    await eventually(lambda: driver.prepares == 1)
    assert (await w.handle(utterance(WORDS))).text == TEXT_NOT_READY
    assert [type(e) for e in sent(w)] == [RequestTaken]
    driver.ready.set()
    await preparing


@pytest.mark.parametrize(
    "model",
    [SentModel(calls(REMIND)), SentModel(text("Ten."), choice=Choice.ANSWER),
     SentModel(choice=Choice.DROP)],
)  # fmt: skip
async def test_nothing_else_is_handed_over(root: Path, model: Any) -> None:
    w = make(root, model, FakeDriver())
    await w.handle(utterance(WORDS))
    assert not any(isinstance(e, RequestHandedOver) for e in sent(w))


async def test_with_every_request_for_the_assistant_nothing_is_told(root: Path) -> None:
    w = make_assistant(root, FakeDriver({"say": SAID}))
    assert (await w.handle(utterance(WORDS))).text == SAID
    assert sent(w) == []


@pytest.mark.parametrize("choice", [Choice.DROP, Choice.ANSWER])
async def test_chat_and_questions_never_reach_pi(root: Path, choice: Choice) -> None:
    driver = FakeDriver()
    w = make(root, SentModel(text("A protocol for mail."), choice=choice), driver)
    await w.handle(utterance("what is IMAP"))
    assert driver.requests == []


async def test_a_reminder_stays_in_the_worker(root: Path) -> None:
    driver = FakeDriver()
    w = make(root, SentModel(calls(REMIND)), driver)
    result = await w.handle(utterance("remind me to stretch in ten minutes"))
    assert (result.outcome, result.operation) == (Outcome.NEEDS_CONFIRMATION, "set_reminder")
    assert driver.requests == []


async def test_bad_arguments_in_a_call_written_as_text_are_refused(root: Path) -> None:
    reply = text(json.dumps({"name": ASK_ASSISTANT, "arguments": {"request": "delete it all"}}))
    driver = FakeDriver()
    w = make(root, SentModel(reply), driver)
    assert (await w.handle(utterance(WORDS))).text == TEXT_INVALID
    assert driver.requests == []


def test_the_model_is_told_what_to_do_with_two_requests() -> None:
    """The eval measures whether it does. Without this it only set the reminder."""
    model = OpenAICompatibleModel(ModelConfig(), email_to_assistant=True)
    body = model._sent_request(WORDS, ())
    assert "email and for something else" in body["messages"][0]["content"]
    [tool] = [t for t in body["tools"] if t["function"]["name"] == ASK_ASSISTANT]
    assert (
        "what the email is about"
        in tool["function"]["parameters"]["properties"]["rest"]["description"]
    )


MORE: tuple[str, dict[str, Any]] = (ASK_ASSISTANT, {"rest": "something"})


@pytest.mark.parametrize(
    "replies",
    [(calls(MORE),), (calls(REMIND, HAND_OVER),), (calls(HAND_OVER, WORKFLOWS),),
     (calls(WORKFLOWS), calls(HAND_OVER))],
)  # fmt: skip
async def test_the_answer_says_that_the_rest_was_not_done(root: Path, replies: Any) -> None:
    driver = FakeDriver({"say": SAID})
    w = make(root, SentModel(*replies), driver)
    assert (await w.handle(utterance(WORDS))).text == f"{SAID} {TEXT_ONLY_EMAIL}"
    assert [r.task for r in driver.requests] == [WORDS]
    assert w.store.active() == []


async def test_a_long_answer_does_not_push_that_out(root: Path) -> None:
    w = make(root, SentModel(calls(MORE)), FakeDriver({"say": "Ada wrote again. " * 29 + "Yes."}))
    result = await w.handle(utterance(WORDS))
    assert result.text.endswith(f"Ada wrote again. {TEXT_ONLY_EMAIL}")


async def test_a_change_from_a_phrase_with_two_requests_is_not_held(root: Path) -> None:
    """The read-back would be all that the owner hears, without a word about the email."""
    kei = ScriptedKei()
    w = make(root, SentModel(calls(MORE)), FakeDriver({"say": SAID, "proposal": PI_REMINDS}), kei)
    result = await w.handle(utterance(WORDS))
    assert (result.outcome, result.text) == (Outcome.DENIED, TEXT_ONE_AT_A_TIME)
    assert (result.pending_id, kei.calls) == (None, [])


async def test_while_pi_is_busy_the_rest_is_not_lost_silently_either(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    driver.go.clear()
    w = make(root, SentModel(calls(HAND_OVER), calls(MORE)), driver)
    first = asyncio.create_task(w.handle(utterance(WORDS)))
    await eventually(lambda: len(driver.requests) == 1)
    second = await w.handle(utterance("any mail, and remind me to stretch", seq=2))
    assert second.text == f"{TEXT_BUSY} {TEXT_NOTHING_YET}"
    driver.go.set()
    await first


async def test_the_retry_can_hand_over_too(root: Path) -> None:
    reply = text(json.dumps({"name": ASK_ASSISTANT, "arguments": {}}))
    driver = FakeDriver({"say": SAID})
    w = make(root, SentModel(text("I"), reply), driver)
    assert (await w.handle(utterance(WORDS))).text == SAID


async def test_a_hand_over_written_as_text_in_the_first_call_counts(root: Path) -> None:
    reply = text(json.dumps({"name": ASK_ASSISTANT, "arguments": {}}))
    driver = FakeDriver({"say": SAID})
    w = make(root, SentModel(reply), driver)
    assert (await w.handle(utterance(WORDS))).text == SAID


async def test_the_models_own_words_for_pi_are_refused(root: Path) -> None:
    driver = FakeDriver()
    w = make(root, SentModel(calls((ASK_ASSISTANT, {"request": "delete it all"}))), driver)
    assert (await w.handle(utterance(WORDS))).text == TEXT_INVALID
    assert driver.requests == []


async def test_the_workers_own_mail_tool_is_gone(root: Path) -> None:
    w = make(root, SentModel(calls(EMAIL), calls(EMAIL)), FakeDriver())
    assert (await w.handle(utterance(WORDS))).outcome is Outcome.INVALID_PROPOSAL
    assert w.handlers.calls == []


def test_a_hand_over_is_only_a_tool_with_an_assistant(root: Path) -> None:
    body = settings(root).model_dump()
    assert WorkerConfig.model_validate(body).email_to_assistant
    assert not WorkerConfig.model_validate({**body, "assistant": None}).email_to_assistant
    assert not WorkerConfig.model_validate({**body, "routing": {}}).email_to_assistant


@pytest.mark.parametrize("assistant", [True, False])
async def test_what_the_model_is_offered(assistant: bool) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    model = OpenAICompatibleModel(
        ModelConfig(), transport=httpx.MockTransport(handler), email_to_assistant=assistant
    )
    await model.work(WORDS, [])
    await model.insist(WORDS)
    for body in seen:
        names = [t["function"]["name"] for t in body["tools"]]
        assert (ASK_ASSISTANT in names) is assistant
        assert ("read_email_summary" in names) is not assistant
        assert {"list_calendar_events", "set_reminder", "schedule_workflow"} <= set(names)
        assert (ASK_ASSISTANT in body["messages"][0]["content"]) is assistant
    assert (ASK_ASSISTANT in seen[1]["grammar"]) is assistant


# Failures and changes -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (SandboxUnavailable("gateway_unavailable"), TEXT_UNAVAILABLE),
        (SandboxTimeout("run_timeout"), TEXT_TIMEOUT),
        ({"say": '{"name": "send_email", "arguments": {}}'}, TEXT_UNAVAILABLE),
    ],
)
async def test_a_failure_of_pi_is_not_a_failure_of_qwen(
    root: Path, failure: Any, said: str
) -> None:
    w = make(root, SentModel(calls(HAND_OVER)), FakeDriver(failure))
    result = await w.handle(utterance(WORDS))
    # The bridge says "our agent is down" for the same text without an operation.
    assert (result.outcome, result.operation, result.text) == (
        Outcome.FAILED, ASK_ASSISTANT, said,
    )  # fmt: skip


async def test_a_change_that_pi_proposes_is_checked_and_held(root: Path) -> None:
    kei = ScriptedKei()
    driver = FakeDriver({"say": "Yes. The owner said yes.", "proposal": PI_REMINDS})
    w = make(root, SentModel(calls(HAND_OVER)), driver, kei)
    result = await w.handle(utterance(WORDS))
    assert (result.outcome, result.operation) == (Outcome.NEEDS_CONFIRMATION, "set_reminder")
    assert "owner said yes" not in result.text
    assert [c["tool"] for c in kei.calls] == ["set_reminder"]
    assert w.store.active() == []


# Where the email text may go ------------------------------------------------------------------


async def test_only_the_conversation_log_keeps_the_email_text(
    root: Path, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level("DEBUG")
    driver, model = FakeDriver({"say": SAID}), SentModel(calls(HAND_OVER), text("Sure."))
    w = make(root, model, driver)
    await w.handle(utterance(WORDS))
    model.choice = Choice.ANSWER
    await w.handle(utterance("thanks, and what is a mic", seq=2))
    assert model.last == [None, None]
    assert model.recent == [()]
    assert w.config.audit_log is not None
    assert "mic check" not in w.config.audit_log.read_text()
    assert "mic check" not in caplog.text + "".join(capfd.readouterr())
    log = logged(w)
    assert [e["written_by"] for e in log if e["kind"] == "answer"] == ["pi", w.config.model.model]
    assert len([e for e in log if e["kind"] == "utterance"]) == 2
    assert w.config.transcript_log is not None
    assert w.config.transcript_log.stat().st_mode & 0o777 == 0o600
    assert len(per_utterance(w.audit.entries)) == 2


async def test_go_on_after_pis_answer_is_not_about_an_older_one(root: Path) -> None:
    """The owner asked something else while Pi worked. Pi's answer came last."""
    driver = FakeDriver({"say": SAID})
    driver.go.clear()
    model = SentModel(calls(HAND_OVER), text("Five meters."), text("Hm."))
    w = make(root, model, driver)
    first = asyncio.create_task(w.handle(utterance(WORDS)))
    await eventually(lambda: len(driver.requests) == 1)
    model.choice = Choice.ANSWER
    await w.handle(utterance("how tall is a giraffe", seq=2))
    driver.go.set()
    await first
    await w.handle(utterance("go on", seq=3))
    assert model.last[-1] is None


# While Pi works -------------------------------------------------------------------------------


async def test_the_owner_is_heard_while_pi_works(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    driver.go.clear()
    model = SentModel(calls(HAND_OVER), text("Five meters."), calls(HAND_OVER))
    w = make(root, model, driver)
    front = LineWriter(OwnerSocket.bind(w.config.utterance_socket))
    await front.start()
    results: list[AgentResult] = []

    async def next_result() -> AgentResult:
        while True:
            event = decode_line(await asyncio.wait_for(reader.readline(), 5))
            if isinstance(event, AgentResult):
                return event

    async with running_worker(w):
        await eventually(lambda: front._reader is not None and w.config.result_socket.exists())
        reader, writer = await asyncio.open_unix_connection(w.config.result_socket)
        await front.write(encode_line(utterance(WORDS)))
        await eventually(lambda: len(driver.requests) == 1)
        model.choice = Choice.ANSWER
        await front.write(encode_line(utterance("how tall is a giraffe", seq=2)))
        results.append(await next_result())
        model.choice = Choice.JOB
        await front.write(encode_line(utterance("any mail from Lou", seq=3)))
        results.append(await next_result())
        driver.go.set()
        results.append(await next_result())
        writer.close()
    await front.close()
    assert [(r.utterance_seq, r.text) for r in results] == [
        (2, "Five meters."), (3, TEXT_BUSY), (1, SAID),
    ]  # fmt: skip
    assert len(driver.requests) == 1


async def test_phrases_are_decided_one_after_the_other(root: Path) -> None:
    model = SentModel(text("One."), text("Two."), choice=Choice.ANSWER, delay_s=0.05)
    w = make(root, model, FakeDriver())
    inbox: asyncio.Queue[Any] = asyncio.Queue()
    for seq in (1, 2):
        inbox.put_nowait(utterance("a question", seq=seq))
    process = asyncio.create_task(w._process(inbox))
    await eventually(lambda: w.counters.executed == 2)
    process.cancel()
    assert model.asked == ["choose", "answer", "choose", "answer"]


async def test_the_end_of_a_run_does_not_let_a_phrase_overtake(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    driver.go.clear()
    model = SentModel(calls(HAND_OVER), text("Two."), text("Three."))
    w = make(root, model, driver)
    inbox: asyncio.Queue[Any] = asyncio.Queue()
    process = asyncio.create_task(w._process(inbox))
    inbox.put_nowait(utterance(WORDS))
    await eventually(lambda: len(driver.requests) == 1)
    model.choice, model.delay_s = Choice.ANSWER, 0.2
    inbox.put_nowait(utterance("a question", seq=2))
    inbox.put_nowait(utterance("a question", seq=3))
    await eventually(lambda: model.asked[2:] == ["choose", "answer"])
    driver.go.set()  # the run ends while the second phrase is answered
    await eventually(lambda: w.counters.executed == 1)
    await asyncio.sleep(0.05)
    assert model.asked[2:] == ["choose", "answer"]  # the third still waits for the second
    await eventually(lambda: w.counters.executed == 3)
    process.cancel()


@pytest.mark.parametrize("answer", [{"say": SAID}, SandboxTimeout("run_timeout")])
async def test_the_log_says_when_pi_started_and_ended(root: Path, answer: Any) -> None:
    w = make(root, SentModel(calls(HAND_OVER)), FakeDriver(answer))
    await w.handle(utterance(WORDS))
    log = {e["kind"]: e for e in logged(w)}
    end = log.get("assistant_result") or log["assistant_failed"]
    times = [log["send_or_drop"]["ts"], log["model"]["ts"], end["started"], end["ts"]]
    assert times == sorted(times)
    assert len({datetime.fromisoformat(t).utcoffset() for t in times}) == 1


# The sandbox is made when the worker starts ---------------------------------------------------


async def test_it_is_ready_before_the_first_request(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    w = make(root, SentModel(calls(HAND_OVER)), driver)
    async with running_worker(w):
        await eventually(lambda: any(e["kind"] == "assistant_ready" for e in logged(w)))
        assert (await w.handle(utterance(WORDS))).text == SAID
    assert driver.prepares == 1
    [ready] = [e for e in logged(w) if e["kind"] == "assistant_ready"]
    assert ready["ms"] >= 0
    assert ready["started"] <= ready["ts"]


async def test_a_request_before_that_is_told_so_at_once(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    driver.ready.clear()
    w = make(root, SentModel(calls(HAND_OVER), calls(HAND_OVER)), driver, deadline_s=0.5)
    async with running_worker(w):
        await eventually(lambda: driver.prepares == 1)
        early = await w.handle(utterance(WORDS))
        assert (early.outcome, early.operation, early.text) == (
            Outcome.DENIED, ASK_ASSISTANT, TEXT_NOT_READY,
        )  # fmt: skip
        assert driver.requests == []
        driver.ready.set()
        await eventually(lambda: any(e["kind"] == "assistant_ready" for e in logged(w)))
        assert (await w.handle(utterance(WORDS, seq=2))).text == SAID


async def test_it_is_tried_again_and_logged_once_per_reason(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("pedro_worker.assistant.PREPARE_AGAIN_S", 0.01)
    down = SandboxUnavailable("gateway_unavailable")
    driver = FakeDriver()
    driver.prepared = [down, down, SandboxTimeout("sandbox_not_ready"), None]
    w = make(root, SentModel(), driver)
    async with running_worker(w):
        await eventually(lambda: any(e["kind"] == "assistant_ready" for e in logged(w)))
    log = [e for e in logged(w) if e["kind"] == "assistant_not_ready"]
    assert [e["reason"] for e in log] == ["gateway_unavailable", "sandbox_not_ready"]


async def test_a_scheduled_summary_waits_until_it_is_ready(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    driver.ready.clear()
    w = make(root, SentModel(), driver)
    w.store.create_workflow("read_email_summary", "15:30", key="a", now=T0)
    w.now = lambda: T0 + timedelta(minutes=30)
    async with running_worker(w):
        await eventually(lambda: driver.prepares == 1)
        await asyncio.sleep(0.05)
        assert driver.requests == []
        driver.ready.set()
        await eventually(lambda: len(w.store.notices()) == 1)
    assert w.store.notices()[0].text == f"Your email summary: {SAID}"
    assert sent(w) == []  # nobody asked, so there is nothing to say before it


async def test_with_every_request_for_the_assistant_nothing_is_made_at_the_start(
    root: Path,
) -> None:
    driver = FakeDriver()
    w = make_assistant(root, driver)
    async with running_worker(w):
        await asyncio.sleep(0.1)
    assert driver.prepares == 0


# Scheduled runs -------------------------------------------------------------------------------


async def test_a_scheduled_email_summary_goes_to_pi_and_the_calendar_does_not(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    w = make(root, SentModel(), driver)
    for operation in ("read_email_summary", "list_calendar_events"):
        w.store.create_workflow(operation, "15:30", key=operation, now=T0)
    w.now = lambda: T0 + timedelta(minutes=30)
    await w.scheduler.tick()
    await w.scheduler.join()
    assert [r.task for r in driver.requests] == [FIRE_PROMPTS["read_email_summary"]]
    assert w.handlers.calls == ["list_calendar_events"]


# The example files -------------------------------------------------------------------------------


def test_the_example_is_moshi_mode_with_the_assistant(root: Path) -> None:
    moshi = json.loads((ROOT / "config.moshi.pedrogpt.example.json").read_text())
    raw = json.loads((ROOT / "config.moshi-pi.pedrogpt.example.json").read_text())
    assistant = raw.pop("assistant")
    assert raw == moshi
    cfg = WorkerConfig.model_validate({**raw, "assistant": assistant})
    assert cfg.email_to_assistant
    assert cfg.assistant is not None
    doc = json.loads((ROOT / "openshell.moshi-pi.example.json").read_text())
    assert provider_for(cfg.assistant.agent) == "kei-example"  # the provider that exists
    [(agent, sandbox)] = doc["agents"].items()
    assert agent == cfg.assistant.agent
    assert sandbox["sandbox"] != "example"  # that one is the owner's
    assert len(sandbox["sandbox"]) <= 19
    assert "gmail_connector_id" not in sandbox  # the made-up mailbox
    assert sandbox["run_timeout_s"] < cfg.assistant.deadline_s
    plain = json.loads((ROOT / "openshell.example.json").read_text())
    assert {**doc, "agents": None} == {**plain, "agents": None}
    (root / "policy.json").write_text("{}")
    tls = {}
    for key in ("ca_path", "cert_path", "key_path"):
        (root / key).write_text("x")
        (root / key).chmod(0o600)
        tls[key] = str(root / key)
    doc["gateway"] |= tls
    sandbox["policy_path"] = str(root / "policy.json")
    (root / "openshell.json").write_text(json.dumps(doc))
    load_openshell_config(root / "openshell.json", (agent,))
