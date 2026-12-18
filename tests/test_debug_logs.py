"""Conversation logs are for debugging only (owner, 2026-12-08). Invented conversations only."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pedro_agents.openshell import OpenShellDriver
from pedro_agents.openshell_config import load_openshell_config
from pedro_bridge.moshi import Who
from pedro_bridge.result_voice import ResultVoice
from pedro_protocol.private_log import log_text, start_logging
from pedro_voice.conversation import ConversationLog
from pedro_worker.__main__ import main
from pedro_worker.config import AssistantConfig, DebugConfig, RoutingConfig, WorkerConfig
from pedro_worker.policy import build_evaluator
from pedro_worker.send_or_drop import Choice
from pedro_worker.store import Store
from pedro_worker.transcript import prune_transcript, utc_now
from pedro_worker.worker import Worker

from .helpers import eventually
from .test_email_to_assistant import HAND_OVER
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_audio_route import run_bridge
from .test_moshi_result_voice import FakeTts
from .test_openshell import FakeClient, config_doc, write_config
from .test_send_or_drop import SentModel
from .test_tool_loop import REMIND, calls, text
from .test_worker_e2e import running_worker
from .worker_fakes import ScriptedKei, config, utterance

MARKER = "zanzibar"


@pytest.fixture(autouse=True)
def _logging(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("pedro_worker.assistant.local_time_zone", lambda: "America/Denver")
    logger = logging.getLogger()
    before, level, hook = logger.handlers[:], logger.level, sys.excepthook
    yield
    logger.handlers[:], sys.excepthook = before, hook
    logger.setLevel(level)


def log_to(stream: io.StringIO) -> None:
    logging.getLogger().handlers.clear()  # pytest's own
    start_logging(stream)


def settings(root: Path, *, debug: bool) -> WorkerConfig:
    body = config(root, audit=True).model_dump()
    body["routing"] = RoutingConfig(send_or_drop=True, one_voice=True)
    body["assistant"] = AssistantConfig(
        openshell_config=root / "openshell.json", drafts_dir=root / "drafts"
    )
    body["transcript_log"] = root / "conversation" / "conversation.jsonl"
    body["debug"] = DebugConfig(conversation_log=debug)
    return WorkerConfig.model_validate(body)


class Broken(Exception):
    pass


class FailingModel(SentModel):
    async def _next(self) -> dict[str, Any]:
        reply = await super()._next()
        if isinstance(reply, Exception):
            raise reply
        return reply


async def talk(root: Path, cfg: WorkerConfig, log: io.StringIO) -> FakeClient:
    """An email question through the real driver, chat, a failed one, and a held reminder."""
    log_to(log)
    if cfg.debug.conversation_log:
        log_text()
    (root / "osh").mkdir()
    openshell = load_openshell_config(
        write_config(root / "osh", config_doc(root / "osh")), ("assistant",)
    )
    sandbox = FakeClient()
    sandbox.say = f"Ada wrote about {MARKER}."
    sandbox.log_body = json.dumps({"text": MARKER}).encode()
    driver = OpenShellDriver(
        openshell, client_factory=lambda gw: sandbox, spec_factory=lambda s, p: {},
        keep_logs=cfg.debug.conversation_log,
    )  # fmt: skip
    model = FailingModel(
        calls(HAND_OVER),
        text(f"{MARKER} is an island."),
        Broken(f"could not parse {MARKER}"),
        calls((REMIND[0], {"in_minutes": 20, "text": MARKER})),
    )
    w = Worker(
        cfg, model, build_evaluator(cfg.kei, "x", client=ScriptedKei()),
        driver=driver, pi_logs=openshell.log_dir,
    )  # fmt: skip
    speaker = Speaker()
    voice = ResultVoice(cfg, FakeTts(), speaker, None, log=ConversationLog.of(cfg))
    voice.session_start(SESSION)
    async with running_worker(w):
        await eventually(lambda: "the assistant is ready" in log.getvalue())
        voice.start()
        for seq, choice in enumerate((Choice.JOB, Choice.ANSWER, Choice.ANSWER, Choice.JOB), 1):
            model.choice = choice
            said = utterance(f"tell me about {MARKER}", seq=seq)
            try:
                result = await w.handle(said)
                if seq != 3:
                    assert MARKER in result.text
            except Broken:
                logging.getLogger("pedro_worker").exception("request failed")
        voice.log.record("heard", speaker="owner", text=MARKER)
        await asyncio.sleep(0.1)
        await voice.close()
    return sandbox


def holding(root: Path, word: str) -> set[str]:
    files = [p for p in root.rglob("*") if p.is_file()]
    assert files
    return {p.relative_to(root).as_posix() for p in files if word.encode() in p.read_bytes()}


async def test_without_debug_no_file_has_the_conversation(root: Path, capfd: Any) -> None:
    log = io.StringIO()
    sandbox = await talk(root, settings(root, debug=False), log)
    assert holding(root, MARKER) <= {"state/pedro.sqlite3", "state/pedro.sqlite3-wal"}
    assert not (root / "conversation").exists()
    assert not (root / "osh" / "logs").exists()
    assert sandbox.files == {}
    assert MARKER not in log.getvalue() + "".join(capfd.readouterr())
    audit = (root / "audit" / "worker.jsonl").read_text().splitlines()
    assert len(audit) >= 3  # what was decided is always recorded


async def test_with_debug_the_logs_are_as_before(root: Path) -> None:
    sandbox = await talk(root, settings(root, debug=True), io.StringIO())
    path = root / "conversation" / "conversation.jsonl"
    kinds = {json.loads(line)["kind"] for line in path.read_text().splitlines()}
    assert kinds >= {
        "utterance", "assistant_ready", "assistant_request", "assistant_result", "answer",
        "tool_args", "voice_heard",
    }  # fmt: skip
    copies = [*(root / "osh" / "logs").iterdir()]
    assert len(copies) == 1
    assert MARKER in copies[0].read_text()
    for p in (path, *copies):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert sandbox.files == {}


def test_what_was_answered_is_wiped_from_the_store(root: Path) -> None:
    store = Store.open(root / "state" / "p.sqlite3")
    now = utc_now()
    held = store.add_pending("set_reminder", {"text": MARKER * 20}, now=now)
    store.delete_pending(held.id)
    store.close()
    assert holding(root, MARKER) == set()


# The setting --------------------------------------------------------------------------------


def test_it_is_off_by_default_also_with_a_path(root: Path) -> None:
    body = json.loads(config(root).model_dump_json())
    body["assistant"] = {"openshell_config": "openshell.json"}
    assert body["debug"] == {"conversation_log": False}
    del body["debug"]
    assert WorkerConfig.model_validate(body).conversation_log is None  # and needs no path
    body["transcript_log"] = str(root / "c.jsonl")
    assert WorkerConfig.model_validate(body).conversation_log is None
    body["debug"] = {"conversation_log": True}
    assert WorkerConfig.model_validate(body).conversation_log == root / "c.jsonl"
    del body["transcript_log"]
    with pytest.raises(ValidationError, match="transcript_log"):
        WorkerConfig.model_validate(body)


EXAMPLES = [
    p for p in Path(__file__).parent.parent.glob("config*.json") if "voice" not in p.name.split(".")
]


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_no_example_turns_it_on(path: Path) -> None:
    assert not WorkerConfig.load(path).debug.conversation_log


@pytest.mark.parametrize("on", [True, False])
def test_the_bridge_says_where_the_conversation_is_saved(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, on: bool
) -> None:
    cfg = config(root).model_copy(
        update={"transcript_log": root / "c" / "c.jsonl",
                "debug": DebugConfig(conversation_log=on)}
    )  # fmt: skip
    monkeypatch.setattr("tests.test_moshi_audio_route.config", lambda _root: cfg)
    with caplog.at_level(logging.INFO):
        assert run_bridge(root, monkeypatch)[0] == 0
    line = f"Debug: this conversation is saved in {root / 'c'}"
    assert caplog.text.count(line) == int(on)
    assert (root / "c").exists() is on


def test_the_models_reasoning_is_printed_only_in_debug(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = root / "worker.json"
    path.write_text(config(root).model_dump_json())
    assert main(["--config", str(path), "--debug-reasoning"]) == 2
    assert "debug.conversation_log" in capsys.readouterr().err


def test_old_entries_go_after_14_days_with_the_log_off_too(root: Path) -> None:
    path = root / "c.jsonl"
    prune_transcript(path, now=utc_now())
    assert not path.exists()
    new = json.dumps({"ts": utc_now().isoformat()}) + "\n"
    path.write_text('{"ts": "2020-01-01T00:00:00+00:00"}\n' + new)
    prune_transcript(path, now=utc_now())
    assert path.read_text() == new


# Errors -------------------------------------------------------------------------------------


def fail() -> None:
    try:
        raise ValueError(MARKER)
    except ValueError as exc:
        exc.add_note(MARKER)
        raise RuntimeError(f"while reading {MARKER}") from exc


@pytest.mark.parametrize("on", [True, False])
def test_an_error_is_logged_without_its_text(on: bool) -> None:
    out = io.StringIO()
    log_to(out)
    if on:
        log_text()
    try:
        fail()
    except RuntimeError:
        logging.getLogger("x").exception("it failed")
    got = out.getvalue()
    assert "ERROR it failed" in got
    assert "RuntimeError" in got
    assert "ValueError" in got
    assert "test_debug_logs.py" in got  # where, so that it can be found
    assert (MARKER in got) is on


async def test_an_error_nobody_awaited_is_logged_without_its_text() -> None:
    out = io.StringIO()
    log_to(out)

    async def broken() -> None:
        fail()

    task = asyncio.create_task(broken())
    await asyncio.wait({task})
    del task
    await eventually(lambda: "never retrieved" in out.getvalue())
    assert "RuntimeError" in out.getvalue()
    assert MARKER not in out.getvalue()


def test_an_error_that_ends_the_process_is_printed_without_its_text() -> None:
    out = io.StringIO()
    log_to(out)
    try:
        fail()
    except RuntimeError as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)
    assert "RuntimeError" in out.getvalue()
    assert MARKER not in out.getvalue()


# The terminal -------------------------------------------------------------------------------


async def test_the_lines_in_the_terminal_can_be_hidden(root: Path) -> None:
    for show in (True, False):
        cfg = config(root).model_copy(update={"show_conversation": show})
        voice = ResultVoice(cfg, FakeTts(), Speaker(), None)
        voice.session_start(SESSION)
        voice.show(Who.PEDRO, "Two emails from Ada.")
        assert bool(voice.take_lines()) is show
