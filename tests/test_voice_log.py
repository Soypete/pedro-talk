"""The voice side of the development conversation log. Invented conversations only."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from pedro_protocol import AgentResult, Notification, NotificationKind, Outcome
from pedro_voice.approval import Heard
from pedro_voice.approver import TEXT_NEED_PTT, TEXT_WINDOW_CLOSED
from pedro_voice.conversation import ConversationLog
from pedro_voice.loop import TEXT_ACK, TEXT_GAVE_UP, TEXT_WORKER_DOWN
from pedro_worker.config import DebugConfig

from .test_voice_loop import CREATED, EMAIL_3PM, READ_BACK, Rig, rig
from .test_voice_phrases import start_voice
from .voice_fakes import ScriptedTts
from .worker_fakes import config


def logged(r: Rig, root: Path) -> Path:
    path = root / "dev" / "conversation.jsonl"
    r.loop.log.open(path)
    return path


def lines(path: Path, kind: str | None = None) -> list[dict[str, Any]]:
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    return [e for e in entries if kind is None or e["kind"] == kind]


def events(path: Path) -> list[str]:
    return [e["event"] for e in lines(path, "voice_approval")]


async def test_a_whole_approval_is_in_the_log_under_one_correlation_id(root: Path) -> None:
    r = rig(root, needs_ptt=True)
    path = logged(r, root)
    await r.ask(ptt=True)
    await r.hear("yes", ptt=False)
    await r.hear("yes", ptt=True)
    assert [(e["kind"], e.get("event") or e.get("text")) for e in lines(path)] == [
        ("voice_heard", EMAIL_3PM),
        ("voice_result", lines(path, "voice_result")[0]["text"]),
        ("voice_approval", "read_back"),
        ("voice_spoken", READ_BACK[0]),
        ("voice_approval", "window_opened"),
        ("voice_spoken", READ_BACK[1]),
        ("voice_approval", "refused"),
        ("voice_spoken", TEXT_NEED_PTT),
        ("voice_approval", "approved"),
        ("voice_approval", "ran"),
        ("voice_spoken", CREATED),
    ]
    heard, result, *rest = lines(path)
    # The worker makes the correlation id, so the request is linked through its result.
    assert (heard["session_id"], heard["seq"]) == (result["session_id"], result["seq"])
    assert result["correlation_id"]
    assert {e["correlation_id"] for e in rest} == {result["correlation_id"]}
    assert {(e["session_id"], e["seq"]) for e in rest} == {("voice-test", 1)}
    refused, approved, ran = (
        next(e for e in rest if e.get("event") == name) for name in ("refused", "approved", "ran")
    )
    assert (refused["refusal"], refused["heard"]) == ("no_push_to_talk", "yes")
    assert (approved["by"], approved["heard"]) == ("talk_key", "yes")
    assert (ran["executed"], ran["text"]) == (True, CREATED)
    assert {e["pending_id"] for e in rest if e["kind"] == "voice_approval"} == {
        result["pending_id"]
    }


@pytest.mark.parametrize(
    ("answer", "event"), [("no", "declined"), (None, "window_closed"), ("key", "approved")]
)
async def test_every_way_an_approval_ends_is_logged(
    root: Path, answer: str | None, event: str
) -> None:
    r = rig(root, confirm_key=True)
    path = logged(r, root)
    await r.ask()
    if answer == "no":
        await r.hear("no", ptt=False)
    elif answer == "key":
        r.keys.confirm_presses = [r.clock.now]
        await r.loop.tick()
    else:
        r.clock.now += 11
        await r.loop.tick()
    await r.loop.flush_speech()
    assert event in events(path)
    [entry] = [e for e in lines(path, "voice_approval") if e["event"] == event]
    assert entry["correlation_id"] == lines(path, "voice_result")[0]["correlation_id"]
    if answer == "key":
        assert entry["by"] == "confirm_key"
    if answer is None:
        assert lines(path, "voice_spoken")[-1]["text"] == TEXT_WINDOW_CLOSED


async def test_an_unheard_read_back_is_logged(root: Path) -> None:
    r = rig(root, tts=ScriptedTts(fail_on=lambda t: t.endswith(READ_BACK[0])))
    path = logged(r, root)
    await r.ask()
    assert events(path) == ["read_back", "cut_short", "read_back", "unheard"]
    spoken = lines(path, "voice_spoken")
    assert (spoken[0]["text"], spoken[0]["played"], spoken[0]["error"]) == (
        READ_BACK[0],
        False,
        "RuntimeError",
    )


async def test_waiting_phrases_and_timings_are_logged(root: Path) -> None:
    r = rig(root)
    path = logged(r, root)
    await r.loop.handle_heard(Heard("tell a joke", 1001.0, 1002.0, True))
    r.clock.now += 2.0
    await r.loop.tick()
    await r.loop.flush_speech()
    answer = AgentResult("voice-test", 1, "c-joke", None, Outcome.NO_ACTION, "A joke.")
    await r.loop.handle_result(answer)
    await r.loop.flush_speech()
    ack, joke = lines(path, "voice_spoken")
    assert (ack["text"], ack["seq"], ack["correlation_id"]) == (TEXT_ACK, 1, "")
    assert (joke["text"], joke["correlation_id"], joke["played"]) == ("A joke.", "c-joke", True)
    assert joke["play_ms"] == 1000  # the fake speaker takes one second
    assert lines(path, "voice_result")[0]["answered_ms"] == 3000


async def test_late_results_failures_and_giving_up_are_logged(root: Path) -> None:
    r = rig(root)
    path = logged(r, root)
    await r.loop.handle_heard(Heard("tell a joke", 1001.0, 1002.0, True))
    r.clock.now += 101.0
    await r.loop.tick()
    late = AgentResult("voice-test", 1, "c-joke", None, Outcome.NO_ACTION, "A joke.")
    await r.loop.handle_result(late)
    r.link.down = True
    await r.loop.handle_heard(Heard("hello", 1201.0, 1202.0, True))
    await r.loop.flush_speech()
    assert [(e["text"], e["sent"]) for e in lines(path, "voice_heard")] == [
        ("tell a joke", True),
        ("hello", False),
    ]
    [result] = lines(path, "voice_result")
    assert (result["text"], result["dropped"]) == ("A joke.", True)
    assert [(e["text"], e["seq"]) for e in lines(path, "voice_spoken")] == [
        (TEXT_GAVE_UP, 1),
        (TEXT_WORKER_DOWN, 2),
    ]


async def test_a_notification_and_its_speech_are_logged(root: Path) -> None:
    r = rig(root)
    path = logged(r, root)
    due = Notification("wf-3@once", "c-3", NotificationKind.REMINDER, "Reminder: stretch")
    r.loop.handle_notification(due)
    await r.loop.flush_speech()
    received, spoken = lines(path)
    assert (received["kind"], received["notification_id"]) == ("voice_notification", "wf-3@once")
    assert (spoken["kind"], spoken["text"]) == ("voice_spoken", "Reminder: stretch")
    assert {received["correlation_id"], spoken["correlation_id"]} == {"c-3"}


async def test_speech_that_is_not_for_pedro_is_not_logged(root: Path) -> None:
    r = rig(root, needs_ptt=True)
    path = logged(r, root)
    await r.loop.handle_heard(Heard("a guest says something private", 1.0, 2.0, False))
    await r.loop.handle_heard(Heard("yes", 3.0, 4.0, False))  # nothing waits for an answer
    assert lines(path) == []
    await r.loop.handle_heard(Heard("yes", 5.0, 6.0, True))  # with the key it is for Pedro
    assert events(path) == ["refused"]


async def test_the_log_is_owner_only_and_off_by_default(root: Path) -> None:
    r = rig(root)
    await r.ask()  # no log: nothing is written and nothing breaks
    path = logged(r, root)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


async def test_a_failing_log_does_not_stop_the_voice(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    r = rig(root)
    path = logged(r, root)
    os.unlink(path)
    with caplog.at_level(logging.WARNING):
        await r.ask()
    assert r.said == [*READ_BACK]
    assert "conversation log" in caplog.text
    assert EMAIL_3PM not in caplog.text  # the warning does not repeat the conversation


@pytest.mark.parametrize("on", [True, False])
async def test_only_the_debug_setting_turns_the_log_on(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, on: bool
) -> None:
    path = root / "dev" / "conversation.jsonl"
    worker = config(root).model_copy(
        update={"transcript_log": path, "debug": DebugConfig(conversation_log=on)}
    )
    with caplog.at_level(logging.WARNING):
        await start_voice(monkeypatch, worker)
    assert path.exists() is on
    assert caplog.text.count(f"Debug: this conversation is saved in {path.parent}") == int(on)


def test_a_log_without_a_path_records_nothing() -> None:
    ConversationLog().record("heard", text="x")
