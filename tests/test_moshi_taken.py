"""Moshi is quiet from the moment Qwen takes a request until the answer is spoken, and it
always comes back."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import pedro_bridge.result_voice as rv
from pedro_bridge.moshi import PedroState
from pedro_bridge.result_voice import TEXT_LOST, ResultVoice
from pedro_protocol import AgentResult, Outcome, RequestTaken, encode_line
from pedro_protocol.ipc import LineWriter, OwnerSocket
from pedro_worker.worker import TEXT_MODEL_DOWN

from .helpers import eventually
from .test_moshi_approval import SESSION, Moshi, Speaker
from .test_moshi_approval import moshi as moshi  # a fixture
from .test_moshi_reminders import STRETCH
from .test_moshi_result_voice import FakeSpeaker, FakeTts
from .worker_fakes import config, utterance

NORMAL, SPEAKING, MUTED = PedroState.NORMAL, PedroState.SPEAKING, PedroState.MUTED


def taken(seq: int = 1, session: str = SESSION) -> RequestTaken:
    return RequestTaken(session, seq)


def answer(text: str, seq: int = 1, outcome: Outcome = Outcome.EXECUTED) -> AgentResult:
    return AgentResult(SESSION, seq, f"c-{seq}", None, outcome, text)


def ask(voice: ResultVoice, seq: int = 1) -> None:
    request = replace(utterance(), session_id=SESSION, seq=seq)
    voice.reserve(request)
    voice.delivered(request, True)


@contextlib.asynccontextmanager
async def voice_with(
    root: Path, speaker: Any = None, tts: Any = None
) -> AsyncIterator[ResultVoice]:
    """A session with one request sent, and an owner who is quiet."""
    voice = ResultVoice(config(root), tts or FakeTts(), speaker or Speaker(), None)
    voice.session_start(SESSION)
    voice.start()
    ask(voice)

    async def quiet() -> None:
        while True:
            voice.activity(SESSION, False)
            await asyncio.sleep(0.1)

    listening = asyncio.create_task(quiet())
    try:
        yield voice
    finally:
        listening.cancel()
        await voice.close()


async def test_moshi_is_quiet_from_taken_until_the_answer_was_spoken(root: Path) -> None:
    speaker = FakeSpeaker()
    async with voice_with(root, speaker) as voice:
        assert voice.moshi_state() is NORMAL
        voice.taken(taken())
        assert voice.moshi_state() is MUTED  # at once, and the mic stays on
        await asyncio.sleep(0.4)
        assert voice.moshi_state() is MUTED
        voice.result(answer("Ten."))
        assert voice.moshi_state() is not NORMAL  # no gap while the speech is made
        await asyncio.wait_for(speaker.started.wait(), 1)
        assert voice.moshi_state() is SPEAKING
        speaker.release.set()
        await eventually(lambda: voice.moshi_state() is MUTED)
        voice.phrase_ended(SESSION)
        assert voice.moshi_state() is NORMAL


@pytest.mark.parametrize("other", [taken(seq=7), taken(session="s-old")])
async def test_only_a_request_of_this_session_mutes(root: Path, other: RequestTaken) -> None:
    async with voice_with(root) as voice:
        voice.taken(other)
        assert voice.moshi_state() is NORMAL


async def test_taken_may_arrive_before_the_send_is_known(root: Path) -> None:
    async with voice_with(root) as voice:
        request = replace(utterance(), session_id=SESSION, seq=2)
        voice.reserve(request)
        voice.taken(taken(2))
        assert voice.moshi_state() is MUTED
        voice.delivered(request, False)
        assert voice.moshi_state() is NORMAL


@pytest.mark.parametrize(
    ("result", "said"),
    [
        (answer("That didn't work.", outcome=Outcome.FAILED), "That didn't work."),
        (answer("", outcome=Outcome.EXECUTED), TEXT_LOST),
        (answer("", outcome=Outcome.NO_ACTION), TEXT_LOST),
        (answer(TEXT_MODEL_DOWN, outcome=Outcome.FAILED), TEXT_LOST),
    ],
)
async def test_a_taken_request_never_ends_in_silence(
    root: Path, result: AgentResult, said: str
) -> None:
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        voice.taken(taken())
        voice.result(result)
        await eventually(lambda: speaker.spoken == [said])
        voice.phrase_ended(SESSION)
        await eventually(lambda: voice.moshi_state() is NORMAL)


async def test_no_result_in_time(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rv, "WORKER_GRACE_S", -9.7)  # the worker's budget is 10 s
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        voice.taken(taken())
        assert voice.moshi_state() is MUTED
        await eventually(lambda: speaker.spoken == [TEXT_LOST])
        voice.result(answer("Too late."))
        voice.phrase_ended(SESSION)
        await asyncio.sleep(0.3)
        assert speaker.spoken == [TEXT_LOST]
        assert voice.moshi_state() is NORMAL


async def test_the_worker_goes_away_and_comes_back(root: Path) -> None:
    """Over the real socket: the request is lost with the worker, and said so at once."""
    cfg = config(root)
    speaker = Speaker()
    worker = LineWriter(OwnerSocket.bind(cfg.result_socket))
    await worker.start()
    async with voice_with(root, speaker) as voice:
        await eventually(lambda: worker._reader is not None)
        await worker.write(encode_line(taken()))
        await eventually(lambda: voice.moshi_state() is MUTED)
        await worker.close()
        await eventually(lambda: speaker.spoken == [TEXT_LOST])
        voice.phrase_ended(SESSION)
        assert voice.moshi_state() is NORMAL

        worker = LineWriter(OwnerSocket.bind(cfg.result_socket))
        await worker.start()
        await eventually(lambda: worker._reader is not None)
        ask(voice, 2)
        await worker.write(encode_line(taken(2)))
        await worker.write(encode_line(answer("Back again.", 2)))
        await eventually(lambda: speaker.spoken == [TEXT_LOST, "Back again."])
        await worker.close()


async def test_a_new_session_starts_unmuted(root: Path) -> None:
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        voice.taken(taken())
        voice.session_end(SESSION)
        assert voice.moshi_state() is NORMAL
        voice.session_start("s-next")
        voice.result(answer("For the old session."))
        await asyncio.sleep(0.2)
        assert voice.moshi_state() is NORMAL
        assert speaker.spoken == []


class NoSpeech(FakeTts):
    """It works once, for the check at the start, and then never again."""

    async def synthesize(self, text: str) -> bytes:
        if self.asked:
            raise OSError("no speech")
        return await super().synthesize(text)


async def test_moshi_comes_back_when_speech_is_broken(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing can be said, so Moshi must not stay quiet too."""
    monkeypatch.setattr(rv, "ANSWER_WAIT_S", 0.5)
    tts = NoSpeech()
    async with voice_with(root, tts=tts) as voice:
        await eventually(lambda: bool(tts.asked))
        voice.taken(taken())
        voice.result(answer("Ten."))
        assert voice.moshi_state() is MUTED
        await eventually(lambda: voice.moshi_state() is NORMAL)


async def test_moshi_comes_back_when_the_speaker_is_broken(root: Path) -> None:
    class Broken(Speaker):
        async def play(self, wav: bytes) -> bool:
            raise OSError("no device")

    async with voice_with(root, Broken()) as voice:
        voice.taken(taken())
        voice.result(answer("Ten."))
        await eventually(lambda: voice.moshi_state() is NORMAL)


async def test_moshi_comes_back_when_the_queue_is_full(root: Path) -> None:
    voice = ResultVoice(config(root), FakeTts(), Speaker(), None)  # nobody takes from the queue
    voice.session_start(SESSION)
    for _ in range(rv.QUEUE_SIZE):
        voice._say("x")
    ask(voice)
    voice.taken(taken())
    voice.result(answer("Ten."))
    assert voice.moshi_state() is NORMAL


async def test_the_clock_alone_ends_the_mute(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also if none of the voice's tasks runs any more."""
    monkeypatch.setattr(rv, "WORKER_GRACE_S", -9.8)
    voice = ResultVoice(config(root), FakeTts(), Speaker(), None)
    voice.session_start(SESSION)
    ask(voice)
    voice.taken(taken())
    assert voice.moshi_state() is MUTED
    await asyncio.sleep(0.25)
    assert voice.moshi_state() is NORMAL


# New speech and reminders while waiting -------------------------------------------------------


async def test_new_speech_keeps_both_answers_apart_and_in_order(root: Path) -> None:
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        voice.taken(taken())
        voice.activity(SESSION, True, speaking=True)
        voice.phrase_ended(SESSION)
        assert voice.moshi_state() is MUTED  # the first answer is still to come
        ask(voice, 2)
        voice.result(answer("First."))
        voice.taken(taken(2))
        await eventually(lambda: speaker.spoken == ["First."])
        voice.mute.clear()
        assert voice.moshi_state() is MUTED  # now for the second
        voice.result(answer("Second.", 2))
        await eventually(lambda: speaker.spoken == ["First.", "Second."])
        await eventually(lambda: voice.mute.active)
        voice.phrase_ended(SESSION)
        assert voice.moshi_state() is NORMAL


async def test_small_talk_while_waiting_does_not_bring_moshi_back(root: Path) -> None:
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        voice.taken(taken())
        ask(voice, 2)
        voice.phrase_ended(SESSION)
        voice.result(answer("", 2, Outcome.NO_ACTION))
        assert voice.moshi_state() is MUTED
        voice.result(answer("Ten."))
        await eventually(lambda: speaker.spoken == ["Ten."])


@pytest.mark.parametrize("due_first", [True, False])
async def test_a_reminder_due_while_waiting_comes_after_the_answer(
    root: Path, due_first: bool
) -> None:
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        if due_first:
            voice.activity(SESSION, True)  # it is taken from the queue, and waits for a pause
            voice.notification(STRETCH)
        voice.taken(taken())
        voice.notification(STRETCH)
        await asyncio.sleep(0.5)
        assert speaker.spoken == []
        voice.result(answer("Ten."))
        await eventually(lambda: speaker.spoken == ["Ten.", STRETCH.text])


async def test_a_read_back_takes_over_the_mute(moshi: Moshi) -> None:
    voice = moshi.voice
    voice.reserve(replace(utterance(), session_id=SESSION, seq=1))
    voice.taken(taken())
    await moshi.ask()
    assert voice.moshi_state() is not NORMAL
    await moshi.waiting()
    assert await moshi.says("no", ptt=False)
    await eventually(lambda: not voice._approving and not voice.ducking)
    voice.phrase_ended(SESSION)
    await eventually(lambda: voice.moshi_state() is NORMAL)
