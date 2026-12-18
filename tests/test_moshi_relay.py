"""Pedro tells Moshi an answer privately, and nobody else ever hears it as something said."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import sphn
from websockets.asyncio.client import connect

import pedro_bridge.result_voice as rv
from pedro_bridge import Bridge, BridgeConfig
from pedro_bridge.moshi import PedroState
from pedro_bridge.moshi_sound import Gate, MoshiSound
from pedro_bridge.relay import MESSAGE, MoshiEar
from pedro_bridge.result_voice import ResultVoice
from pedro_bridge.stt import LfmSttFactory
from pedro_bridge.vad import SAMPLE_RATE, Pcm
from pedro_protocol import AgentResult, Outcome, RequestTaken
from pedro_protocol.ipc import OwnerSocket
from pedro_voice.summary import render
from pedro_worker.config import RoutingConfig
from pedro_worker.worker import TEXT_MODEL_DOWN

from .asr_fakes import ogg_pages, silence, tone
from .helpers import eventually, fake_upstream, plain
from .test_e2e_eval import wav
from .test_moshi_approval import SESSION
from .test_moshi_log import opened
from .test_moshi_waits import Session, session
from .worker_fakes import config

ANSWER = "A crab has ten legs."


def level(pages: list[bytes]) -> list[float]:
    reader = sphn.OpusStreamReader(SAMPLE_RATE)
    parts = [reader.append_bytes(p[1:]) for p in pages]
    return [float(np.abs(p).max()) for p in parts if len(p)]


def test_moshi_hears_the_message_in_place_of_the_microphone() -> None:
    async def run() -> None:
        ear = MoshiEar(time.monotonic)
        mic = [b"\x01" + p for p in ogg_pages(silence(2400))]
        out = [page for m in mic[:8] for page in ear.hear(m)]
        telling = asyncio.create_task(ear.tell(tone(800)))
        await asyncio.sleep(0)
        out += [page for m in mic[8:] for page in ear.hear(m)]
        assert await telling is not None
        levels = level(out)
        loud = [i for i, x in enumerate(levels) if x > 0.05]
        assert 0.6 < len(loud) / len(levels) * 2.4 < 1.2  # about 0.8 s of 2.4 s
        assert levels[-1] < 0.05  # the microphone again

    asyncio.run(run())


def test_a_microphone_that_stops_ends_the_message() -> None:
    async def run() -> None:
        ear = MoshiEar(time.monotonic)
        assert await ear.tell(tone(100)) is None
        ear.hear(b"\x01" + b"x" * 200)
        assert ear.broken
        assert ear.hear(b"\x01raw") == [b"\x01raw"]
        assert await ear.tell(tone(100)) is None

    asyncio.run(run())


class Voice:
    """Speech as sound, so that it can be told."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def synthesize(self, text: str) -> bytes:
        self.asked.append(text)
        return wav(tone(240))


class Speaker:
    playing = False

    def __init__(self) -> None:
        self.plays = 0

    async def play(self, _wav: bytes) -> bool:
        self.plays += 1
        return True

    def stop(self) -> None: ...


class Moshi:
    """Its stream in real time: quiet, until it is made to talk."""

    def __init__(self, s: Session) -> None:
        self.voice = s.voice
        self.talks = False
        self.heard: list[bytes] = []
        """What the client got of it."""
        self.got: list[bytes] = []
        """What it got itself."""
        self._writer = sphn.OpusStreamWriter(SAMPLE_RATE)

    async def run(self) -> None:
        ear = self.voice.ear = MoshiEar(time.monotonic)
        sound = self.voice.moshi = MoshiSound(time.monotonic)
        mic = sphn.OpusStreamWriter(SAMPLE_RATE)
        quiet: Pcm = np.zeros(1920, np.float32)
        while True:
            if page := bytes(mic.append_pcm(quiet)):
                self.got += ear.hear(b"\x01" + page)
            frame = tone(80) if self.talks else quiet
            if page := bytes(self._writer.append_pcm(frame)):
                gate, since = self.voice.moshi_gate(), self.voice.moshi_since
                self.heard += sound.take(b"\x01" + page, gate, since)
            await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def relaying(root: Path) -> AsyncIterator[tuple[Session, Moshi, Voice, Speaker]]:
    tts, speaker = Voice(), Speaker()
    async with session(root, speaker, tts) as s:
        s.voice.through_moshi = True
        moshi = Moshi(s)
        running = asyncio.create_task(moshi.run())
        await asyncio.sleep(0.1)
        try:
            yield s, moshi, tts, speaker
        finally:
            running.cancel()


def answered(s: Session, text: str = ANSWER, *, own_words: bool = True, **result: Any) -> None:
    seq = s.say()
    s.voice.taken(RequestTaken(SESSION, seq, own_words))
    fields = {"operation": None, "outcome": Outcome.EXECUTED, **result}
    s.voice.result(AgentResult(SESSION, seq, "c", text=text, **fields))


async def test_moshi_is_told_and_only_its_reply_is_heard(root: Path) -> None:
    async with relaying(root) as (s, moshi, tts, speaker):
        s.voice.log, path = opened(root)
        moshi.talks = True  # over the message
        answered(s)
        assert s.voice.moshi_gate() is Gate.SHUT
        before = len(moshi.heard)
        await eventually(lambda: s.voice._relay_since is not None)
        moshi.talks = False
        assert s.voice.moshi_state() is PedroState.MUTED
        await asyncio.sleep(0.3)
        assert max(level(moshi.heard[before:]) or [0.0]) < 0.3  # at most the fade
        moshi.talks = True
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)
        await asyncio.sleep(0.2)
        assert speaker.plays == 0  # one voice
        assert MESSAGE.format(answer=ANSWER) in tts.asked
        [entry] = [json.loads(x) for x in path.read_text().splitlines() if "voice_private" in x]
    assert (entry["speaker"], entry["heard"]) == ("pedro to moshi", "private")
    assert entry["outcome"] == "Moshi began to speak"
    assert "the owner did not hear it" in render(path.read_text())[0]


async def test_if_moshi_says_nothing_pedro_says_it_aloud(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rv, "RELAY_WAIT_S", 0.2)
    async with relaying(root) as (s, _moshi, tts, speaker):
        answered(s)
        await eventually(lambda: speaker.plays == 1)
        assert tts.asked.count(ANSWER) == 1  # it was ready
        await eventually(lambda: s.voice.moshi_state() is PedroState.MUTED)  # as after any answer


@pytest.mark.parametrize(
    "result",
    [
        {"own_words": False},  # a job: it may have read the mail
        {"operation": "read_email_summary"},
        {"outcome": Outcome.DENIED},
        {"outcome": Outcome.FAILED, "text": "That didn't work."},
        {"outcome": Outcome.FAILED, "text": TEXT_MODEL_DOWN},
    ],
)
async def test_everything_else_is_said_aloud(root: Path, result: dict[str, Any]) -> None:
    async with relaying(root) as (s, _moshi, tts, speaker):
        answered(s, **result)
        await eventually(lambda: speaker.plays == 1)
        assert not [t for t in tts.asked if t.endswith(MESSAGE.split("}")[1])]


async def test_aloud_is_the_default(root: Path) -> None:
    async with relaying(root) as (s, _moshi, tts, speaker):
        s.voice.through_moshi = False
        answered(s)
        await eventually(lambda: speaker.plays == 1)
        assert MESSAGE.format(answer=ANSWER) not in tts.asked


async def test_the_owner_can_interrupt_it(root: Path) -> None:
    async with relaying(root) as (s, _moshi, _tts, speaker):
        answered(s)
        await eventually(lambda: s.voice._relay_since is not None)
        while s.voice._relay_since is not None:
            s.voice.activity(SESSION, True, speaking=True, talking=True)
            await asyncio.sleep(0.01)
        s.result(s.say(), Outcome.NO_ACTION, "")
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)
        assert speaker.plays == 0


async def test_a_private_message_is_never_a_phrase_of_the_owner(root: Path) -> None:
    """The real bridge: Moshi hears the message. Speech to text, the worker and the approval
    gate get the silent microphone."""

    class Asr:
        calls = 0

        def transcribe(self, _pcm: object) -> str:
            self.calls += 1
            return "yes"

        def close(self) -> None: ...

    asr, heard = Asr(), []
    worker = config(root).model_copy(update={"routing": RoutingConfig(send_or_drop=True)})
    voice = ResultVoice(worker, Voice(), Speaker(), None, through_moshi=True)

    async def answers(transcript: Any, _started: float) -> bool:
        heard.append(transcript)
        return True

    voice.heard = answers  # type: ignore[method-assign, assignment]
    pages = ogg_pages(np.concatenate([tone(800), silence(4000)]))
    async with fake_upstream() as up:
        cfg = BridgeConfig("127.0.0.1", 0, plain(up.port), max_sessions=1)
        stt = LfmSttFactory(asr)  # type: ignore[arg-type]
        bridge = Bridge(cfg, stt, OwnerSocket.bind(root / "run" / "bridge.sock"), voice)
        await bridge.start()
        try:
            url = f"ws://127.0.0.1:{bridge.port}/api/chat"
            async with connect(url, proxy=None, compression=None) as client:
                await eventually(lambda: voice.ear is not None)
                for page in pages[:25]:  # the owner's own phrase: speech to text works
                    await client.send(b"\x01" + page)
                await eventually(lambda: asr.calls == 1)
                assert voice.ear is not None
                telling = asyncio.create_task(voice.ear.tell(tone(1200)))
                await asyncio.sleep(0)
                for page in pages[25:]:
                    await client.send(b"\x01" + page)
                assert await telling is not None
                await asyncio.sleep(0.5)
        finally:
            await bridge.stop()
        got = [up.received.get_nowait() for _ in range(up.received.qsize())]
    loud = [x > 0.05 for x in level([m for m in got if isinstance(m, bytes)])]
    assert sum(loud) * 0.08 > 1.6  # 0.8 s of the owner and 1.2 s of Pedro
    assert asr.calls == len(heard) == 1
    assert bridge.counters.utterances_emitted == 0
