"""Moshi result speech with fake TTS, synthetic frames and local sockets."""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from pathlib import Path
from typing import Any

import pytest

from pedro_bridge.counters import Counters
from pedro_bridge.moshi import PedroState, Who, pedro_state
from pedro_bridge.moshi_sound import Gate
from pedro_bridge.proxy import Bridge
from pedro_bridge.result_voice import ResultVoice
from pedro_protocol import AgentResult, Outcome, encode_line
from pedro_protocol.ipc import LineWriter, OwnerSocket
from pedro_voice.conversation import ConversationLog
from pedro_worker.worker import TEXT_MODEL_DOWN

from .helpers import eventually
from .worker_fakes import config, utterance


class FakeTts:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def synthesize(self, text: str) -> bytes:
        self.asked.append(text)
        return text.encode()


class FakeSpeaker:
    def __init__(self) -> None:
        self.playing = False
        self.spoken: list[str] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def play(self, wav: bytes) -> bool:
        self.playing = True
        self.spoken.append(wav.decode())
        self.started.set()
        await self.release.wait()
        self.playing = False
        return True

    def stop(self) -> None:
        self.release.set()


async def test_socket_result_waits_for_pause_and_speaks_worker_text() -> None:
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        root = Path(folder)
        (root / "run").mkdir(mode=0o700)
        worker = config(root)
        writer = LineWriter(OwnerSocket.bind(worker.result_socket))
        await writer.start()
        tts, speaker = FakeTts(), FakeSpeaker()
        voice = ResultVoice(worker, tts, speaker, None)
        voice.session_start("s-test-1")
        voice.start()
        try:
            await eventually(lambda: writer._reader is not None)
            request = utterance()
            voice.reserve(request)
            voice.delivered(request, True)
            voice.activity(request.session_id, True)
            result = AgentResult("s-test-1", 1, "c-1", None, Outcome.EXECUTED, "Done safely.")
            await writer.write(encode_line(result))
            await eventually(lambda: len(voice._pending) == 0)
            await asyncio.sleep(0.1)
            assert speaker.spoken == []
            voice.activity(request.session_id, False)
            await asyncio.wait_for(speaker.started.wait(), 1)
            assert speaker.spoken == ["Done safely."]  # no "Let me see." over Moshi
            assert voice.ducking
            speaker.release.set()
        finally:
            await voice.close()
            await writer.close()


async def test_fast_worker_response_is_queued_after_delivery_without_ack() -> None:
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        voice = ResultVoice(config(Path(folder)), FakeTts(), FakeSpeaker(), None)
        voice.session_start("s-test-1")
        request = utterance()
        voice.reserve(request)
        voice.result(AgentResult("s-test-1", 1, "c", None, Outcome.FAILED, "Worker failed."))
        voice.delivered(request, True)
        assert voice._queue.get_nowait().text == "Worker failed."
        assert voice._queue.empty()


async def test_duck_drops_moshi_without_waiting_on_tts() -> None:
    class Upstream:
        close_code = 1000
        close_reason = ""

        def __aiter__(self) -> Any:
            return self.messages()

        async def messages(self) -> Any:
            yield b"\x01audio"
            yield b"\x02text"

    class Client:
        def __init__(self) -> None:
            self.sent: list[bytes] = []

        async def send(self, message: bytes) -> None:
            self.sent.append(message)

        async def close(self, code: int, reason: str) -> None:
            pass

    class Duck:
        log = ConversationLog()
        moshi_since = None

        def moshi_gate(self) -> Gate:
            return Gate.SHUT

        def moshi_state(self) -> PedroState:
            return PedroState.SPEAKING

        def show(self, _who: Who, _text: str) -> None: ...

        def take_lines(self) -> list[bytes]:
            return []

    bridge = Bridge.__new__(Bridge)
    bridge.counters = Counters()
    bridge.face = None
    bridge.result_voice = Duck()  # type: ignore[assignment]
    client = Client()
    result = await asyncio.wait_for(bridge._upstream_to_client(Upstream(), client, "s"), 0.2)  # type: ignore[arg-type]
    assert result == "upstream_closed"
    assert client.sent == [pedro_state(PedroState.SPEAKING)]


async def test_forwarding_continues_during_stalled_synthesis() -> None:
    class StalledTts:
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def synthesize(self, text: str) -> bytes:
            self.started.set()
            await asyncio.Event().wait()
            return b""

    class Upstream:
        close_code = 1000
        close_reason = ""

        def __aiter__(self) -> Any:
            return self.messages()

        async def messages(self) -> Any:
            yield b"\x01first"
            yield b"\x01second"

    class Client:
        def __init__(self) -> None:
            self.sent: list[bytes] = []

        async def send(self, message: bytes) -> None:
            self.sent.append(message)

        async def close(self, code: int, reason: str) -> None:
            pass

    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        tts = StalledTts()
        voice = ResultVoice(config(Path(folder)), tts, FakeSpeaker(), None)
        voice.session_start("s-test-1")
        voice.start()
        try:
            request = utterance()
            voice.reserve(request)
            voice.delivered(request, True)
            voice.result(AgentResult("s-test-1", 1, "c", None, Outcome.EXECUTED, "Done."))
            await asyncio.wait_for(tts.started.wait(), 1)
            bridge = Bridge.__new__(Bridge)
            bridge.counters = Counters()
            bridge.face = None
            bridge.result_voice = voice
            client = Client()
            await asyncio.wait_for(bridge._upstream_to_client(Upstream(), client, "s"), 0.2)  # type: ignore[arg-type]
            assert client.sent == [b"\x01first", b"\x01second"]
        finally:
            await voice.close()


async def test_pending_and_playback_emit_face_events() -> None:
    import queue

    from pedro_face.feed import Publisher

    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        face = Publisher.__new__(Publisher)
        face.queue = queue.Queue(maxsize=16)
        speaker = FakeSpeaker()
        voice = ResultVoice(config(Path(folder)), FakeTts(), speaker, face)
        voice.session_start("s-test-1")
        request = utterance()
        voice.reserve(request)
        voice.delivered(request, True)
        voice.activity(request.session_id, False)
        voice.start()
        try:
            await eventually(lambda: ("checking", True) in list(face.queue.queue))
            voice.result(AgentResult("s-test-1", 1, "c", None, Outcome.EXECUTED, "Done safely."))
            await asyncio.wait_for(speaker.started.wait(), 1)
            await eventually(lambda: ("wav", b"Done safely.") in list(face.queue.queue))
            while not face.queue.empty():
                face.queue.get_nowait()
            speaker.release.set()
            await eventually(lambda: not voice.ducking)
            # The status loop also reports checking=False now: look for stop among them.
            await eventually(lambda: ("stop", None) in list(face.queue.queue))
        finally:
            await voice.close()


async def test_lost_audio_keeps_pause_detection_closed_until_new_session() -> None:
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        voice = ResultVoice(config(Path(folder)), FakeTts(), FakeSpeaker(), None)
        voice.session_start("s-test-1")
        voice.activity("s-test-1", False)
        assert not voice._busy
        voice.invalidate_activity()
        voice.activity("s-test-1", False)
        assert voice._busy
        voice.session_start("s-test-2")
        voice.activity("s-test-2", False)
        assert not voice._busy


async def test_delegate_started_then_final_after_170_seconds() -> None:
    import queue

    from pedro_face.feed import Publisher

    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        face = Publisher.__new__(Publisher)
        face.queue = queue.Queue(maxsize=32)
        speaker = FakeSpeaker()
        speaker.release.set()
        voice = ResultVoice(config(Path(folder)), FakeTts(), speaker, face)
        voice.session_start("s-test-1")
        voice.activity("s-test-1", False)
        request = utterance()
        voice.reserve(request)
        voice.delivered(request, True)
        started = AgentResult(
            "s-test-1",
            1,
            "delegate-c",
            "delegate_task",
            Outcome.STARTED,
            "On it, I asked the podcast-inbox agent.",
        )
        final = AgentResult(
            "s-test-1",
            1,
            "delegate-c",
            "delegate_task",
            Outcome.EXECUTED,
            "The podcast-inbox agent finished with 1 result.",
        )
        voice.result(started)
        voice.result(
            AgentResult("other", 1, "delegate-c", "delegate_task", Outcome.EXECUTED, "bad")
        )
        voice.result(AgentResult("s-test-1", 1, "wrong", "delegate_task", Outcome.EXECUTED, "bad"))
        voice.result(
            AgentResult(
                "s-test-1", 1, "delegate-c", "delegate_task", Outcome.NEEDS_CONFIRMATION, "bad"
            )
        )
        voice._pending[("s-test-1", 1)].since -= 170
        status = asyncio.create_task(voice.status())
        try:
            await eventually(lambda: not face.queue.empty())
            assert face.queue.get_nowait() == ("checking", True)
            voice.result(final)
            voice.result(final)  # duplicate final is ignored
            voice.activity("s-test-1", False)
            voice.start()
            await eventually(lambda: len(speaker.spoken) == 2)
            assert speaker.spoken == [started.text, final.text]
            await eventually(lambda: ("checking", False) in list(face.queue.queue))
        finally:
            status.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await status
            await voice.close()


async def test_early_started_and_final_are_both_retained() -> None:
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        voice = ResultVoice(config(Path(folder)), FakeTts(), FakeSpeaker(), None)
        voice.session_start("s-test-1")
        request = utterance()
        voice.reserve(request)
        voice.result(AgentResult("s-test-1", 1, "c", "delegate_task", Outcome.STARTED, "started"))
        voice.result(AgentResult("s-test-1", 1, "c", "delegate_task", Outcome.EXECUTED, "done"))
        voice.delivered(request, True)
        assert [voice._queue.get_nowait().text for _ in range(2)] == ["started", "done"]
        assert voice._queue.empty()


def test_moshi_ignores_model_direct_answer() -> None:
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        voice = ResultVoice(config(Path(folder)), FakeTts(), FakeSpeaker(), None)
        voice.session_start("s-test-1")
        request = utterance()
        voice.reserve(request)
        voice.delivered(request, True)
        voice.result(AgentResult("s-test-1", 1, "c", None, Outcome.NO_ACTION, "Synthetic answer."))
        assert voice._queue.empty()


def _voice(folder: str) -> tuple[ResultVoice, Any]:
    voice = ResultVoice(config(Path(folder)), FakeTts(), FakeSpeaker(), None)
    voice.session_start("s-test-1")
    request = utterance()
    voice.reserve(request)
    voice.delivered(request, True)
    return voice, request


def test_moshi_says_nothing_while_waiting() -> None:
    """Moshi is already talking: no "Let me see." after a transcript is delivered."""
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        voice, _ = _voice(folder)
        assert voice._queue.empty()
        assert voice._pending  # still waiting for the worker's answer


def test_moshi_is_silent_on_an_empty_no_action() -> None:
    """Small talk and stray sounds are Moshi's: no "I didn't find anything to do"."""
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        voice, _ = _voice(folder)
        voice.result(AgentResult("s-test-1", 1, "c", None, Outcome.NO_ACTION, ""))
        assert voice._queue.empty()
        assert not voice._pending


def test_moshi_is_silent_and_logs_when_the_model_call_fails(caplog: Any) -> None:
    """A failed model call may have been chat: log it, never talk over Moshi."""
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        voice, _ = _voice(folder)
        with caplog.at_level("WARNING", logger="pedro_bridge.result_voice"):
            voice.result(AgentResult("s-test-1", 1, "c", None, Outcome.FAILED, TEXT_MODEL_DOWN))
        assert voice._queue.empty()
        assert not voice._pending
        assert "model call failed" in caplog.text
        assert TEXT_MODEL_DOWN not in caplog.text


@pytest.mark.parametrize(
    ("operation", "outcome", "text"),
    [
        ("list_calendar_events", Outcome.EXECUTED, "You have one recording, at four."),
        ("set_reminder", Outcome.DENIED, "I'm not allowed to do that, so I did nothing."),
        ("set_reminder", Outcome.FAILED, "That didn't work, and nothing was changed."),
        (None, Outcome.FAILED, "I couldn't turn that into a safe request, so I did nothing."),
        (
            "set_reminder",
            Outcome.NEEDS_CONFIRMATION,
            "Remind you in 20 minutes? To confirm, run: pedro-worker confirm p-1",
        ),
    ],
)
def test_moshi_still_speaks_tool_results_refusals_and_read_backs(
    operation: str | None, outcome: Outcome, text: str
) -> None:
    with tempfile.TemporaryDirectory(prefix="pedro-rv-", dir="/tmp") as folder:
        voice, _ = _voice(folder)
        voice.result(AgentResult("s-test-1", 1, "c", operation, outcome, text))
        assert voice._queue.get_nowait().text == text
        assert voice._queue.empty()
