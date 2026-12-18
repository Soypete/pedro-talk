"""Due reminders through the Moshi bridge's result voice: spoken, and not taken if it can't."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pedro_bridge.result_voice import QUEUE_SIZE, ResultVoice, Speech
from pedro_protocol import AgentResult, Notification, NotificationKind, Outcome, encode_line
from pedro_protocol.ipc import LineWriter, OwnerSocket

from .helpers import eventually
from .test_moshi_approval import Moshi, Speaker
from .test_moshi_approval import moshi as moshi  # a fixture
from .test_moshi_result_voice import FakeSpeaker
from .test_worker import make as make_worker
from .test_worker_e2e import running_worker
from .voice_fakes import ScriptedTts
from .worker_fakes import ScriptedKei, ScriptedModel, config, utterance

SESSION = "s-test-1"
STRETCH = Notification("wf-3@once", "c-3", NotificationKind.REMINDER, "Reminder: stretch")

TODAY = Notification("wf-1@2026-12-06", "c-1", NotificationKind.WORKFLOW, "One recording, at four.")


class Tts:
    """Speech that can be down."""

    def __init__(self, *, works: bool = True) -> None:
        self.works = works
        self.failures = 0

    async def synthesize(self, text: str) -> bytes:
        if not self.works:
            self.failures += 1
            raise RuntimeError("speech is down")
        return text.encode()


@asynccontextmanager
async def started(
    root: Path, speaker: Speaker | FakeSpeaker, tts: Tts | None = None
) -> AsyncIterator[tuple[ResultVoice, LineWriter]]:
    """The result voice on a real socket. The test plays the worker."""
    cfg = config(root).model_copy(update={"reconnect_delay_s": 0.01})
    writer = LineWriter(OwnerSocket.bind(cfg.result_socket))
    await writer.start()
    voice = ResultVoice(cfg, tts or Tts(), speaker, None)
    voice.start()
    try:
        yield voice, writer
    finally:
        await voice.close()
        await writer.close()


def connected(writer: LineWriter) -> bool:
    return writer._reader is not None and not writer._reader.is_closing()


async def test_a_reminder_waits_for_a_pause_and_ducks_moshi(root: Path) -> None:
    speaker = FakeSpeaker()
    async with started(root, speaker) as (voice, writer):
        voice.session_start(SESSION)
        await eventually(lambda: connected(writer))
        voice.activity(SESSION, True)
        await writer.write(encode_line(STRETCH))
        await asyncio.sleep(0.1)
        assert speaker.spoken == []
        voice.activity(SESSION, False)
        await asyncio.wait_for(speaker.started.wait(), 1)
        assert speaker.spoken == [STRETCH.text]
        assert voice.ducking
        speaker.release.set()
        await eventually(lambda: not voice.ducking)


async def test_without_a_session_a_reminder_is_spoken_at_once(root: Path) -> None:
    speaker = Speaker()
    async with started(root, speaker) as (_, writer):
        await eventually(lambda: connected(writer))
        await writer.write(encode_line(STRETCH))
        await eventually(lambda: speaker.spoken == [STRETCH.text])


async def test_a_reminder_outlives_a_session_without_a_pause(root: Path) -> None:
    speaker = Speaker()
    async with started(root, speaker) as (voice, writer):
        voice.session_start(SESSION)
        await eventually(lambda: connected(writer))
        voice.invalidate_activity()  # no pause will be seen in this session
        await writer.write(encode_line(STRETCH))
        await asyncio.sleep(0.1)
        assert speaker.spoken == []
        voice.session_end(SESSION)
        await eventually(lambda: speaker.spoken == [STRETCH.text])


async def test_a_repeated_reminder_is_spoken_once(root: Path) -> None:
    speaker = Speaker()
    async with started(root, speaker) as (_, writer):
        await eventually(lambda: connected(writer))
        await writer.write(encode_line(STRETCH) * 2)
        await eventually(lambda: speaker.spoken == [STRETCH.text])
        await asyncio.sleep(0.4)  # longer than a tick
        assert speaker.spoken == [STRETCH.text]


async def test_more_reminders_than_the_queue_holds_are_all_spoken(
    root: Path,
) -> None:
    speaker = Speaker()
    texts = [f"Reminder: {n}" for n in range(QUEUE_SIZE + 4)]
    async with started(root, speaker) as (_, writer):
        await eventually(lambda: connected(writer))
        for n, text in enumerate(texts):
            await writer.write(
                encode_line(Notification(f"wf-{n}@once", "c", NotificationKind.REMINDER, text))
            )
        async with asyncio.timeout(10):
            while len(speaker.spoken) < len(texts):  # noqa: ASYNC110 - longer than eventually()
                await asyncio.sleep(0.02)
    assert speaker.spoken == texts


async def test_a_reminder_never_talks_over_an_approval(moshi: Moshi) -> None:
    await moshi.ask()
    moshi.voice.notification(STRETCH)
    await moshi.waiting()  # read back, and the window is open
    await asyncio.sleep(0.4)
    assert STRETCH.text not in moshi.speaker.spoken
    assert await moshi.says("no", ptt=False)
    await eventually(lambda: moshi.speaker.spoken[-1] == STRETCH.text)
    assert moshi.agent.calls == []


class SlowSpeaker(Speaker):
    async def play(self, wav: bytes) -> bool:
        self.spoken.append(wav.decode())
        await asyncio.sleep(0.4)
        return True


def keep_quiet(voice: ResultVoice) -> None:
    """A pause that lasts: the session reports no speech for a while."""
    voice.activity(SESSION, False)
    voice._activity_at += 60


async def test_a_waiting_reminder_does_not_make_an_answer_expire(root: Path) -> None:
    speaker = SlowSpeaker()
    async with started(root, speaker) as (voice, _):
        voice.session_start(SESSION)
        voice.notification(STRETCH)
        await eventually(lambda: voice._queue.empty())  # it waits for a pause
        voice._offer(Speech(SESSION, "Answer.", time.monotonic() + 0.3))
        keep_quiet(voice)
        await eventually(lambda: len(speaker.spoken) == 2)
        assert speaker.spoken == ["Answer.", STRETCH.text]


async def test_a_playing_reminder_does_not_make_an_answer_expire(root: Path) -> None:
    speaker = SlowSpeaker()
    async with started(root, speaker) as (voice, _):
        voice.session_start(SESSION)
        keep_quiet(voice)
        voice.notification(STRETCH)
        await eventually(lambda: speaker.spoken == [STRETCH.text])
        voice._offer(Speech(SESSION, "Answer.", time.monotonic() + 0.1))
        await eventually(lambda: speaker.spoken == [STRETCH.text, "Answer."])


async def test_a_read_back_goes_before_a_waiting_reminder_and_is_not_talked_over(
    moshi: Moshi, monkeypatch: pytest.MonkeyPatch
) -> None:
    pause = [False]
    monkeypatch.setattr(moshi.voice, "_pause", lambda: pause[0])
    moshi.voice.notification(STRETCH)
    await eventually(lambda: moshi.voice._queue.empty())
    await moshi.ask()
    pause[0] = True
    await moshi.waiting()
    await asyncio.sleep(0.4)
    assert len(moshi.speaker.spoken) == 2  # the read-back; its window is open
    assert STRETCH.text not in moshi.speaker.spoken
    assert await moshi.says("no", ptt=False)
    await eventually(lambda: moshi.speaker.spoken[-1] == STRETCH.text)


async def test_while_speech_is_down_the_worker_keeps_the_reminder(root: Path) -> None:
    """With the real worker: nothing is taken until it can be said."""
    worker = make_worker(root, ScriptedModel(None), ScriptedKei())
    t0 = datetime(2026, 12, 6, 15, 0).astimezone()
    worker.store.create_reminder(t0 + timedelta(minutes=1), "stretch", key="a", now=t0)
    worker.now = lambda: t0 + timedelta(minutes=1)
    tts, speaker = Tts(works=False), Speaker()
    voice = ResultVoice(worker.config, tts, speaker, None)
    async with running_worker(worker):
        voice.start()
        try:
            await eventually(lambda: len(worker.store.notices()) == 1 and tts.failures > 2)
            assert len(worker.store.notices()) == 1
            tts.works = True
            await eventually(lambda: speaker.spoken == ["Reminder: stretch"])
            await eventually(lambda: worker.store.notices() == [])
        finally:
            await voice.close()


async def test_speech_that_fails_later_keeps_this_one_and_takes_no_more(root: Path) -> None:
    tts, speaker = Tts(), Speaker()
    async with started(root, speaker, tts) as (_, writer):
        await eventually(lambda: connected(writer))
        tts.works = False
        await writer.write(encode_line(STRETCH))
        await eventually(lambda: tts.failures > 5)
        taken = writer.counters.sent
        await writer.write(encode_line(TODAY))
        assert writer.counters.sent == taken  # so the worker keeps it
        tts.works = True
        await eventually(lambda: speaker.spoken == [STRETCH.text])
        await eventually(lambda: connected(writer))
        await writer.write(encode_line(TODAY))
        await eventually(lambda: speaker.spoken == [STRETCH.text, TODAY.text])


async def test_one_text_that_cannot_be_spoken_does_not_disconnect(root: Path) -> None:
    tts, speaker = ScriptedTts(fail_on=lambda text: "odd" in text), Speaker()
    async with started(root, speaker, tts) as (voice, writer):  # type: ignore[arg-type]
        voice.session_start(SESSION)
        await eventually(lambda: connected(writer))
        reader = writer._reader
        request = utterance()
        voice.reserve(request)
        voice.delivered(request, True)
        voice.activity(SESSION, False)
        odd = AgentResult(SESSION, 1, "c", None, Outcome.EXECUTED, "odd")
        await writer.write(encode_line(odd))
        await eventually(lambda: tts.asked.count("odd") == 2)
        voice.session_end(SESSION)
        await writer.write(encode_line(STRETCH))
        await eventually(lambda: speaker.spoken == [STRETCH.text])
        assert writer._reader is reader
