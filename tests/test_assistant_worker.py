"""Every request goes to one assistant. The driver is a fake; store, sockets and log are real."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pedro_agents.contract import AssistantRequest, AssistantResult
from pedro_agents.openshell import SandboxProtocolError, SandboxTimeout, SandboxUnavailable
from pedro_protocol import Notification, Outcome, decode_line, encode_line
from pedro_protocol.ipc import LineWriter, OwnerSocket
from pedro_worker import drafts
from pedro_worker.assistant import (
    TEXT_BUSY,
    TEXT_TIMEOUT,
    TEXT_UNAVAILABLE,
    load_driver,
    local_time_zone,
)
from pedro_worker.audit import AuditLog
from pedro_worker.config import AssistantConfig, ConfigError, DebugConfig, WorkerConfig
from pedro_worker.confirm import Confirmer
from pedro_worker.handlers import FixtureHandlers
from pedro_worker.policy import build_evaluator
from pedro_worker.scheduler import TEXT_RUN_FAILED
from pedro_worker.worker import TEXT_DENIED, TEXT_INVALID, Worker

from .helpers import eventually
from .test_worker_e2e import running_worker
from .worker_fakes import ScriptedKei, ScriptedModel, config, utterance

T0 = datetime(2026, 12, 6, 15, 0, 40).astimezone()
REMIND = {"operation": "set_reminder", "arguments": {"in_minutes": 20, "text": "stretch"}}

Answer = dict[str, Any] | Exception | Callable[[AssistantRequest], dict[str, Any]]


class FakeDriver:
    """Answers in order, like ``run-task`` would, from another thread."""

    def __init__(self, *answers: Answer) -> None:
        self.answers = list(answers)
        self.requests: list[AssistantRequest] = []
        self.threads: set[int] = set()
        self.prepared: list[Exception | None] = []
        """What each ``prepare`` does, in order. After that it works."""
        self.prepares = 0
        self.ready = threading.Event()
        self.ready.set()
        self.go = threading.Event()
        self.go.set()

    def prepare(self, agent: str) -> None:
        self.prepares += 1
        assert self.ready.wait(10)
        if self.prepared and (error := self.prepared.pop(0)) is not None:
            raise error

    def run(self, agent: str, request: AssistantRequest) -> AssistantResult:
        assert agent == "assistant"
        self.requests.append(request)
        self.threads.add(threading.get_ident())
        answer = self.answers.pop(0)
        assert self.go.wait(10)
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            answer = answer(request)
        base = {"status": "ok", "say": "Okay.", "reason": None, "proposal": None, "draft": None}
        return AssistantResult.model_validate(
            {"correlation_id": request.correlation_id, **base, **answer}
        )


@pytest.fixture(autouse=True)
def _zone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pedro_worker.assistant.local_time_zone", lambda: "America/Denver")


def make(
    root: Path, driver: FakeDriver, kei: ScriptedKei | None = None, **assistant: Any
) -> Worker:
    settings = AssistantConfig(
        openshell_config=root / "openshell.json", drafts_dir=root / "drafts", **assistant
    )
    cfg = config(root).model_copy(
        update={
            "assistant": settings,
            "transcript_log": root / "logs" / "conversation.jsonl",
            "debug": DebugConfig(conversation_log=True),
        }
    )
    model = ScriptedModel(fail=True)
    evaluator = build_evaluator(cfg.kei, "pedro-realtime", client=kei or ScriptedKei())
    worker = Worker(cfg, model, evaluator, driver=driver, pi_logs=root / "pi")
    worker.now = lambda: T0
    return worker


def logged(worker: Worker) -> list[dict[str, Any]]:
    assert worker.config.transcript_log is not None
    return [json.loads(line) for line in worker.config.transcript_log.read_text().splitlines()]


# Answers -----------------------------------------------------------------------------------


async def test_the_owners_words_go_to_the_assistant_and_its_answer_is_spoken(root: Path) -> None:
    driver = FakeDriver({"say": "An email from Ada says the mic check moved."})
    kei = ScriptedKei()
    w = make(root, driver, kei)
    result = await w.handle(utterance("what did Ada send me? see https://x.test"))
    assert (result.outcome, result.text) == (
        Outcome.EXECUTED, "An email from Ada says the mic check moved.",
    )  # fmt: skip
    [request] = driver.requests
    assert request.task == "what did Ada send me? see https://x.test"
    assert request.correlation_id == result.correlation_id
    assert request.context.time_zone == "America/Denver"
    assert datetime.fromisoformat(request.context.now) == T0
    assert threading.get_ident() not in driver.threads
    assert kei.calls == []  # a read needs no permission of the worker
    assert isinstance(w.model, ScriptedModel)
    assert w.model.asked == []


@pytest.mark.parametrize(
    ("answer", "outcome", "said", "reason"),
    [
        ({"status": "refused", "say": "I can't send email.", "reason": "not_supported"},
         Outcome.DENIED, "I can't send email.", "assistant_refused"),
        ({"status": "error", "say": "I can't reach your calendar.", "reason": "kei_denied"},
         Outcome.FAILED, "I can't reach your calendar.", "assistant_error"),
        ({"say": '{"name": "send_email", "arguments": {}}'},
         Outcome.FAILED, TEXT_UNAVAILABLE, "unspeakable"),
        (SandboxTimeout("run_timeout"), Outcome.FAILED, TEXT_TIMEOUT, "run_timeout"),
        (SandboxUnavailable("gateway_unavailable"),
         Outcome.FAILED, TEXT_UNAVAILABLE, "gateway_unavailable"),
        (SandboxUnavailable("agent_busy"), Outcome.DENIED, TEXT_BUSY, "agent_busy"),
        (SandboxProtocolError("not_json"), Outcome.FAILED, TEXT_UNAVAILABLE, "not_json"),
        (RuntimeError("secret detail"), Outcome.FAILED, TEXT_UNAVAILABLE, "RuntimeError"),
    ],
)  # fmt: skip
async def test_every_other_ending_says_something_and_changes_nothing(
    root: Path, answer: Answer, outcome: Outcome, said: str, reason: str
) -> None:
    w = make(root, FakeDriver(answer))
    result = await w.handle(utterance())
    assert (result.outcome, result.text, result.pending_id) == (outcome, said, None)
    assert w.audit.entries[-1].reason_class == reason
    assert w.store.active() == []
    assert "secret detail" not in json.dumps(logged(w))


async def test_words_outside_the_contract_are_not_sent(root: Path) -> None:
    driver = FakeDriver()
    w = make(root, driver)
    result = await w.handle(utterance("a" * 2001))
    assert (result.outcome, result.text) == (Outcome.INVALID_PROPOSAL, TEXT_INVALID)
    assert driver.requests == []


# Proposals ---------------------------------------------------------------------------------


async def test_a_reminder_is_held_confirmed_once_and_fires_at_the_time_it_was_held_for(
    root: Path,
) -> None:
    driver = FakeDriver({"say": "Done! I set it.", "proposal": REMIND})
    kei = ScriptedKei()
    w = make(root, driver, kei)
    held = await w.handle(utterance("remind me to stretch in twenty minutes"))
    assert (held.outcome, held.operation) == (Outcome.NEEDS_CONFIRMATION, "set_reminder")
    assert held.pending_id is not None
    assert "Done!" not in held.text  # the assistant cannot talk over the read-back
    assert w.store.active() == []
    assert [c["tool"] for c in kei.calls] == ["set_reminder"]

    late = T0 + timedelta(seconds=90)  # the yes comes later
    confirmer = Confirmer(
        w.config, w.store, w.evaluator, FixtureHandlers(store=w.store), AuditLog(None),
        now=lambda: late,
    )  # fmt: skip
    assert (await confirmer.confirm(held.pending_id)).outcome is Outcome.EXECUTED
    assert (await confirmer.confirm(held.pending_id)).outcome is Outcome.DENIED
    [item] = w.store.active()
    assert (item.text, item.fire_at) == ("stretch", T0 + timedelta(minutes=20))
    assert [c["tool"] for c in kei.calls] == ["set_reminder"] * 2  # asked again

    w.now = lambda: T0 + timedelta(minutes=20)
    assert await w.scheduler.tick() == [("wf-1@once", "due")]
    assert await w.scheduler.tick() == []
    [notice] = w.store.notices()
    assert (notice.key, notice.text) == ("wf-1@once", "stretch")


async def test_a_time_that_passes_before_the_yes_still_fires_today(root: Path) -> None:
    proposal = {"operation": "set_reminder", "arguments": {"at": "15:01", "text": "call Ada"}}
    w = make(root, FakeDriver({"proposal": proposal}))
    held = await w.handle(utterance())
    assert held.pending_id is not None
    after = T0 + timedelta(seconds=50)  # 15:01:30
    confirmer = Confirmer(
        w.config, w.store, w.evaluator, FixtureHandlers(store=w.store), AuditLog(None),
        now=lambda: after,
    )  # fmt: skip
    await confirmer.confirm(held.pending_id)
    w.now = lambda: after
    assert await w.scheduler.tick() == [("wf-1@once", "due")]


async def test_kei_denies_a_proposal(root: Path) -> None:
    w = make(root, FakeDriver({"proposal": REMIND}), ScriptedKei({"decision": "deny"}))
    result = await w.handle(utterance())
    assert (result.outcome, result.text, result.pending_id) == (Outcome.DENIED, TEXT_DENIED, None)


# Drafts ------------------------------------------------------------------------------------


async def test_a_draft_is_saved_privately(root: Path) -> None:
    draft = {"platform": "bluesky", "text": "Episode 42 is out.\n\nFay joins me. 👩‍💻"}
    w = make(root, FakeDriver({"say": "The draft is ready to review.", "draft": draft}))
    result = await w.handle(utterance("draft a bluesky post"))
    assert (result.outcome, result.text) == (Outcome.EXECUTED, "The draft is ready to review.")
    [path] = (root / "drafts").iterdir()
    assert path.name == f"2026-12-06-{result.correlation_id}.bluesky.txt"
    assert path.read_text() == draft["text"] + "\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


async def test_a_draft_that_is_too_long_or_cannot_be_saved_is_not_called_ready(
    root: Path,
) -> None:
    long = {"draft": {"platform": "bluesky", "text": "a" * 301}}
    w = make(root, FakeDriver(long, {"draft": {"platform": "linkedin", "text": "a" * 3000}}))
    result = await w.handle(utterance())
    assert result.outcome is Outcome.FAILED
    assert "too long for Bluesky" in result.text
    (root / "drafts").write_text("not a directory")
    result = await w.handle(utterance())
    assert (result.outcome, w.audit.entries[-1].reason_class) == (Outcome.FAILED, "draft_not_saved")


@pytest.mark.parametrize(
    ("text", "count"),
    [("abc", 3), ("éa", 2), ("👩‍💻", 1), ("👍🏽", 1), ("🇺🇸🇫🇷", 2), ("❤️!", 2), ("🇺🇸a🇫", 3)],
)
def test_bluesky_counts_visible_characters(text: str, count: int) -> None:
    assert drafts._visible_characters(text) == count


# Context -----------------------------------------------------------------------------------


async def test_the_last_three_exchanges_are_sent_for_ten_minutes(root: Path) -> None:
    driver = FakeDriver(*({"say": f"Answer {n}."} for n in range(6)))
    w = make(root, driver)
    for n in range(5):
        await w.handle(utterance(f"question {n}", seq=n + 1))
    assert driver.requests[0].context.history == ()
    assert [(e.owner, e.pedro) for e in driver.requests[4].context.history] == [
        (f"question {n}", f"Answer {n}.") for n in (1, 2, 3)
    ]
    w.now = lambda: T0 + timedelta(minutes=10)
    await w.handle(utterance("question 5", seq=6))
    assert driver.requests[5].context.history == ()


async def test_active_items_are_sent_and_the_pending_id_is_not(root: Path) -> None:
    driver = FakeDriver({"proposal": REMIND}, {})
    w = make(root, driver)
    w.store.create_workflow("read_email_summary", "07:30", key="a", now=T0)
    w.store.create_reminder(T0 + timedelta(hours=1), "stretch", key="b", now=T0)
    w.store.create_reminder(T0 + timedelta(hours=1), "odd � text", key="c", now=T0)
    held = await w.handle(utterance("remind me to stretch"))
    await w.handle(utterance("and then", seq=2))
    request = driver.requests[1]
    assert [i.id for i in request.context.active] == ["wf-1", "wf-2"]
    assert request.context.history[0].pedro == "Remind you at 3:20 pm: stretch."
    assert held.pending_id is not None
    assert held.pending_id not in request.model_dump_json()


def test_the_time_zone_comes_from_the_machine(root: Path) -> None:
    link = root / "localtime"
    link.symlink_to("/var/db/timezone/zoneinfo/Europe/Berlin")
    assert local_time_zone({}, link) == "Europe/Berlin"
    assert local_time_zone({"TZ": ":America/Denver"}, link) == "America/Denver"
    for env, path in (({"TZ": "Mars/Base"}, link), ({}, root / "missing")):
        with pytest.raises(ConfigError):
            local_time_zone(env, path)


# One run at a time ---------------------------------------------------------------------------


async def test_a_request_during_a_run_is_told_so_at_once(root: Path) -> None:
    driver = FakeDriver({"say": "First."}, {"say": "Third."})
    driver.go.clear()
    w = make(root, driver)
    first = asyncio.create_task(w.handle(utterance("one")))
    await eventually(lambda: len(driver.requests) == 1)
    second = await w.handle(utterance("two", seq=2))
    assert (second.outcome, second.text) == (Outcome.DENIED, "I'm still on the last one.")
    driver.go.set()
    assert (await first).text == "First."
    assert (await w.handle(utterance("three", seq=3))).text == "Third."


async def test_after_the_deadline_the_late_result_is_logged_and_not_used(root: Path) -> None:
    driver = FakeDriver({"proposal": REMIND}, {"say": "Back."})
    driver.go.clear()
    w = make(root, driver, deadline_s=0.05)
    result = await w.handle(utterance())
    assert (result.outcome, result.text) == (Outcome.FAILED, TEXT_TIMEOUT)
    assert (await w.handle(utterance(seq=2))).text == TEXT_BUSY  # it is really still running
    driver.go.set()
    await eventually(lambda: any(e["kind"] == "assistant_result" for e in logged(w)))
    [late] = [e for e in logged(w) if e["kind"] == "assistant_result"]
    assert late["late"] is True
    assert w.store._db.execute("SELECT count(*) FROM pending").fetchone() == (0,)


async def test_requests_are_limited_per_hour(root: Path) -> None:
    driver = FakeDriver({}, {})
    w = make(root, driver, requests_per_hour=2)
    results = [await w.handle(utterance(seq=n)) for n in (1, 2, 3)]
    assert [r.outcome for r in results] == [Outcome.EXECUTED, Outcome.EXECUTED, Outcome.DENIED]
    assert w.audit.entries[-1].reason_class == "rate_limited"
    assert len(driver.requests) == 2


# Scheduled runs --------------------------------------------------------------------------------


async def test_a_scheduled_run_sends_a_fixed_prompt_and_stores_the_answer(root: Path) -> None:
    driver = FakeDriver({"say": "Hi."}, {"say": "Two emails, both from Ada."})
    kei = ScriptedKei()
    w = make(root, driver, kei)
    await w.handle(utterance("hello"))
    w.store.create_workflow("read_email_summary", "15:30", key="a", now=T0)
    w.now = lambda: T0 + timedelta(minutes=30)
    assert await w.scheduler.tick() == [("wf-1@2026-12-06", "started")]
    await w.scheduler.join()
    assert driver.requests[1].task == "Summarize the email I received in the last 24 hours."
    assert driver.requests[1].context.history == ()
    assert [c["tool"] for c in kei.calls] == ["read_email_summary"]
    [notice] = w.store.notices()
    assert notice.text == "Your email summary: Two emails, both from Ada."
    assert notice.correlation_id == driver.requests[1].correlation_id


@pytest.mark.parametrize(
    "answer",
    [{"proposal": REMIND}, {"draft": {"platform": "bluesky", "text": "Hi"}},
     SandboxUnavailable("gateway_unavailable")],
)  # fmt: skip
async def test_a_scheduled_run_cannot_propose_anything(root: Path, answer: Answer) -> None:
    w = make(root, FakeDriver(answer))
    w.store.create_workflow("list_calendar_events", "15:30", key="a", now=T0)
    w.now = lambda: T0 + timedelta(minutes=30)
    await w.scheduler.tick()
    await w.scheduler.join()
    [notice] = w.store.notices()
    assert notice.text == f"Your calendar: {TEXT_RUN_FAILED}"
    assert w.store._db.execute("SELECT count(*) FROM pending").fetchone() == (0,)
    assert not (root / "drafts").exists()


async def test_a_denied_scheduled_run_never_reaches_the_assistant(root: Path) -> None:
    driver = FakeDriver()
    w = make(root, driver, ScriptedKei({"decision": "deny"}))
    w.store.create_workflow("list_calendar_events", "15:30", key="a", now=T0)
    w.now = lambda: T0 + timedelta(minutes=30)
    await w.scheduler.tick()
    await w.scheduler.join()
    assert (driver.requests, w.store.notices()) == ([], [])


async def test_a_reminder_does_not_wait_for_a_scheduled_run(root: Path) -> None:
    driver = FakeDriver({"say": "Nothing today."})
    driver.go.clear()
    w = make(root, driver)
    w.store.create_workflow("list_calendar_events", "15:30", key="a", now=T0)
    w.store.create_reminder(T0 + timedelta(minutes=31), "stretch", key="b", now=T0)
    w.now = lambda: T0 + timedelta(minutes=30)
    await w.scheduler.tick()
    await eventually(lambda: len(driver.requests) == 1)
    w.now = lambda: T0 + timedelta(minutes=31)
    assert await w.scheduler.tick() == [("wf-2@once", "due")]
    driver.go.set()
    await w.scheduler.join()
    assert {n.kind for n in w.store.notices()} == {"reminder", "workflow"}


# The log ---------------------------------------------------------------------------------------


async def test_the_whole_exchange_is_logged_under_one_id_without_secrets(root: Path) -> None:
    w = make(root, FakeDriver({"say": "Ready.", "proposal": REMIND}))
    result = await w.handle(utterance("my key is kh_live_DUMMYdummy00, remind me to stretch"))
    log = logged(w)
    assert [e["kind"] for e in log] == [
        "utterance", "assistant_request", "assistant_result", "tool_args", "tool_call", "answer",
    ]  # fmt: skip
    assert {e["correlation_id"] for e in log} == {result.correlation_id}
    assert log[1]["request"]["task"].startswith("my key is [REDACTED:kei_token], remind")
    assert log[2]["result"]["say"] == "Ready."
    assert "kh_live_" not in json.dumps(log)


def test_the_setting_is_off_and_replaces_the_agents(root: Path) -> None:
    body = json.loads(config(root).model_dump_json())
    assert body["assistant"] is None
    body["assistant"] = {"openshell_config": "openshell.json"}
    assert WorkerConfig.model_validate(body).assistant is not None
    body["agents"] = {"registry_path": "agents.json"}
    with pytest.raises(ValidationError, match="only one"):
        WorkerConfig.model_validate(body)


@pytest.mark.parametrize(
    ("run_timeout_s", "agent", "error"),
    [(90, "assistant", "openshell extra"), (95, "assistant", "deadline_s"),
     (90, "other", "agents_mismatch")],
)  # fmt: skip
def test_settings_that_cannot_work_stop_the_worker_at_start(
    root: Path, monkeypatch: pytest.MonkeyPatch, run_timeout_s: int, agent: str, error: str
) -> None:
    monkeypatch.setattr("importlib.util.find_spec", lambda name: None)
    (root / "policy.json").write_text("{}")
    sandbox = {
        "sandbox": "pedro-assistant",
        "image": f"localhost/a@sha256:{'0' * 64}",
        "policy_path": str(root / "policy.json"),
        "run_timeout_s": run_timeout_s,
    }
    for name in ("ca.pem", "cert.pem", "key.pem"):
        (root / name).write_text("x")
        (root / name).chmod(0o600)
    gateway = {"endpoint": "https://127.0.0.1:17670", "ca_path": str(root / "ca.pem"),
               "cert_path": str(root / "cert.pem"), "key_path": str(root / "key.pem")}  # fmt: skip
    path = root / "openshell.json"
    path.write_text(json.dumps({
        "version": 1, "log_dir": str(root / "pi"), "gateway": gateway, "agents": {agent: sandbox},
    }))  # fmt: skip
    with pytest.raises(ConfigError, match=error):
        load_driver(AssistantConfig(openshell_config=path))


# Over the sockets --------------------------------------------------------------------------------


async def test_a_second_request_is_answered_before_the_first_one_ends(root: Path) -> None:
    driver = FakeDriver({"say": "First."})
    driver.go.clear()
    w = make(root, driver)
    front = LineWriter(OwnerSocket.bind(w.config.utterance_socket))
    await front.start()
    async with running_worker(w):
        await eventually(lambda: front._reader is not None and w.config.result_socket.exists())
        reader, writer = await asyncio.open_unix_connection(w.config.result_socket)
        await front.write(encode_line(utterance("one")))
        await eventually(lambda: len(driver.requests) == 1)
        await front.write(encode_line(utterance("two", seq=2)))
        texts = [getattr(decode_line(await reader.readline()), "text", "")]
        driver.go.set()
        texts.append(getattr(decode_line(await reader.readline()), "text", ""))
        writer.close()
    await front.close()
    assert texts == [TEXT_BUSY, "First."]


async def test_a_reminder_waits_for_a_front_end_across_a_restart_and_is_sent_once(
    root: Path,
) -> None:
    w = make(root, FakeDriver())
    w.store.create_reminder(T0 + timedelta(minutes=20), "stretch", key="a", now=T0)
    w.now = lambda: T0 + timedelta(minutes=20)
    async with running_worker(w):
        await eventually(lambda: len(w.store.notices()) == 1)
        await asyncio.sleep(0.2)  # no front end: several attempts
        assert len(w.store.notices()) == 1
    w.store.close()

    again = make(root, FakeDriver())
    again.now = lambda: T0 + timedelta(days=1)
    async with running_worker(again):
        await eventually(again.config.result_socket.exists)
        reader, writer = await asyncio.open_unix_connection(again.config.result_socket)
        event = decode_line(await asyncio.wait_for(reader.readline(), 5))
        assert isinstance(event, Notification)
        assert event.notification_id == "wf-1@once"
        assert event.text == "Reminder from December 6 at 15:20: stretch"
        await eventually(lambda: again.store.notices() == [])
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reader.readline(), 0.3)
        writer.close()


async def test_a_front_end_that_went_away_has_not_taken_the_reminder(root: Path) -> None:
    w = make(root, FakeDriver())
    async with running_worker(w):
        await eventually(w.config.result_socket.exists)
        _, writer = await asyncio.open_unix_connection(w.config.result_socket)
        await asyncio.sleep(0.1)
        writer.close()
        await writer.wait_closed()
        w.store.create_reminder(T0 + timedelta(minutes=1), "stretch", key="a", now=T0)
        w.now = lambda: T0 + timedelta(minutes=1)
        await w.scheduler.tick()
        await asyncio.sleep(0.2)
        assert len(w.store.notices()) == 1
        reader, writer = await asyncio.open_unix_connection(w.config.result_socket)
        event = decode_line(await asyncio.wait_for(reader.readline(), 5))
        assert getattr(event, "text", "") == "Reminder: stretch"
        writer.close()


async def test_old_assistant_logs_go_when_the_worker_starts(root: Path) -> None:
    (root / "pi").mkdir(mode=0o700)
    old = root / "pi" / "0123abcd.jsonl"
    old.write_text("x")
    os.utime(old, (0, 0))
    async with running_worker(make(root, FakeDriver())):
        await eventually(lambda: not old.exists())
