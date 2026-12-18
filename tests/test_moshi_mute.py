"""After Pedro has answered a request, Moshi stays muted until the owner's next phrase."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pytest
from websockets.asyncio.client import ClientConnection, connect

from pedro_bridge import Bridge, BridgeConfig
from pedro_bridge.moshi import PEDRO_LINE, PedroState, pedro_state
from pedro_bridge.mute import Mute
from pedro_bridge.result_voice import ResultVoice
from pedro_bridge.stt import LfmSttFactory
from pedro_bridge.timings import QUIET_AFTER_ANSWER_S
from pedro_protocol import AgentResult, Outcome
from pedro_protocol.ipc import OwnerSocket

from .asr_fakes import ogg_pages, silence, tone
from .helpers import FakeUpstream, eventually, fake_upstream, plain
from .test_moshi_approval import SESSION, Moshi, Speaker
from .test_moshi_approval import moshi as moshi  # a fixture
from .test_moshi_reminders import STRETCH
from .test_moshi_result_voice import FakeSpeaker, FakeTts
from .worker_fakes import config, utterance

MOSHI = b"\x01moshi"
NORMAL, SPEAKING, MUTED, _ = (pedro_state(s) for s in PedroState)


# The rule -----------------------------------------------------------------------------------


def test_the_mute_ends_with_the_next_phrase_or_at_the_limit() -> None:
    now = [100.0]
    mute = Mute(lambda: now[0])
    assert not mute.active
    mute.spoke()
    now[0] += QUIET_AFTER_ANSWER_S - 0.1
    assert mute.active
    now[0] += 0.2
    assert not mute.active
    mute.phrase_started()  # too late to bring it back
    assert not mute.active
    mute.spoke()
    mute.phrase_ended()
    assert not mute.active


def test_the_limit_does_not_cut_into_a_phrase_but_still_holds() -> None:
    now = [100.0]
    mute = Mute(lambda: now[0])
    mute.spoke()
    now[0] += QUIET_AFTER_ANSWER_S - 1
    mute.phrase_started()
    now[0] += 5
    assert mute.active  # the owner is still talking
    for _ in range(20):  # clicks that never become a phrase
        mute.phrase_started()
        now[0] += 1
    assert not mute.active


# The result voice ---------------------------------------------------------------------------


def answer(outcome: Outcome, text: str = "Two emails from Ada.") -> AgentResult:
    return AgentResult(SESSION, 1, "c", None, outcome, text)


@contextlib.asynccontextmanager
async def voice_with(root: Path, speaker: Speaker | FakeSpeaker) -> AsyncIterator[ResultVoice]:
    voice = ResultVoice(config(root), FakeTts(), speaker, None)
    voice.session_start(SESSION)
    voice.start()
    request = utterance()
    voice.reserve(request)
    voice.delivered(request, True)
    voice.activity(SESSION, False)
    try:
        yield voice
    finally:
        await voice.close()


@pytest.mark.parametrize("outcome", [Outcome.EXECUTED, Outcome.DENIED, Outcome.FAILED])
async def test_a_spoken_answer_mutes_moshi_until_the_next_phrase(
    root: Path, outcome: Outcome
) -> None:
    speaker = FakeSpeaker()
    async with voice_with(root, speaker) as voice:
        assert voice.moshi_state() is PedroState.NORMAL
        voice.result(answer(outcome))
        await asyncio.wait_for(speaker.started.wait(), 1)
        assert voice.moshi_state() is PedroState.SPEAKING
        speaker.release.set()
        await eventually(lambda: voice.moshi_state() is PedroState.MUTED)
        voice.activity(SESSION, True, speaking=True)
        assert voice.moshi_state() is PedroState.MUTED  # its sound would turn the mic off
        voice.phrase_ended(SESSION)
        assert voice.moshi_state() is PedroState.NORMAL


async def test_chat_never_mutes_moshi(root: Path) -> None:
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        voice.result(answer(Outcome.NO_ACTION, "Hi there."))
        await asyncio.sleep(0.2)
        assert speaker.spoken == []
        assert voice.moshi_state() is PedroState.NORMAL


@pytest.mark.parametrize("in_session", [True, False])
async def test_a_due_reminder_does_not_start_the_mute(root: Path, in_session: bool) -> None:
    speaker = FakeSpeaker()
    async with voice_with(root, speaker) as voice:
        if not in_session:
            voice.session_end(SESSION)
        voice.notification(STRETCH)
        await asyncio.wait_for(speaker.started.wait(), 1)
        assert voice.moshi_state() is PedroState.SPEAKING  # still ducked while it plays
        speaker.release.set()
        await eventually(lambda: not voice.ducking)
        assert voice.moshi_state() is PedroState.NORMAL


async def test_a_due_reminder_does_not_end_a_mute(root: Path) -> None:
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        voice.result(answer(Outcome.EXECUTED))
        await eventually(lambda: voice.moshi_state() is PedroState.MUTED)
        voice.notification(STRETCH)
        await eventually(lambda: speaker.spoken[-1] == STRETCH.text and not voice.ducking)
        assert voice.moshi_state() is PedroState.MUTED


async def test_an_answer_that_could_not_be_played_does_not_mute_moshi(root: Path) -> None:
    class Broken(Speaker):
        async def play(self, wav: bytes) -> bool:
            self.spoken.append(wav.decode())
            raise OSError("no device")

    speaker = Broken()
    async with voice_with(root, speaker) as voice:
        voice.result(answer(Outcome.EXECUTED))
        await eventually(lambda: len(speaker.spoken) == 1)
        await asyncio.sleep(0.05)
        assert voice.moshi_state() is PedroState.NORMAL


async def test_a_new_session_starts_unmuted(root: Path) -> None:
    speaker = Speaker()
    async with voice_with(root, speaker) as voice:
        voice.result(answer(Outcome.EXECUTED))
        await eventually(lambda: voice.moshi_state() is PedroState.MUTED)
        voice.session_end(SESSION)
        voice.session_start("s-next")
        assert voice.moshi_state() is PedroState.NORMAL


async def test_a_read_back_mutes_moshi_until_the_approval_is_over(moshi: Moshi) -> None:
    voice = moshi.voice
    await moshi.ask()
    assert voice.moshi_state() is not PedroState.NORMAL
    await moshi.waiting()
    voice.mute.clear()  # the approval alone is enough
    voice.activity(SESSION, False, speaking=True)
    voice.phrase_ended(SESSION)  # the answer itself, before it is transcribed
    assert voice.moshi_state() is PedroState.MUTED
    await asyncio.sleep(0.4)
    assert await moshi.says("yes", ptt=True)
    assert voice.moshi_state() is not PedroState.NORMAL  # no gap before the outcome is spoken
    await eventually(lambda: len(moshi.agent.calls) == 1)
    await eventually(lambda: moshi.speaker.spoken[-1].startswith("The dinner agent finished"))
    await eventually(lambda: voice.moshi_state() is PedroState.MUTED)
    voice.phrase_ended(SESSION)
    assert voice.moshi_state() is PedroState.NORMAL


# Through the bridge -------------------------------------------------------------------------


class Asr:
    def transcribe(self, pcm: object) -> str:
        return "what is next"

    def close(self) -> None: ...


async def until(client: ClientConnection, up: FakeUpstream, wanted: bytes) -> list[bytes]:
    """Moshi keeps streaming; everything the client gets up to ``wanted``,
    without the lines for its terminal."""
    got: list[bytes] = []
    async with asyncio.timeout(5):
        while not got or got[-1] != wanted:
            await up.outbox.put(MOSHI)
            with contextlib.suppress(TimeoutError):
                message = await asyncio.wait_for(client.recv(), 0.02)
                assert isinstance(message, bytes)
                if message[0] != PEDRO_LINE:
                    got.append(message)
    return got


async def speak(client: ClientConnection, pages: list[bytes]) -> None:
    for page in pages:
        await client.send(b"\x01" + page)
        await asyncio.sleep(0.005)


async def test_the_client_is_told_and_moshi_is_dropped_until_the_next_phrase(root: Path) -> None:
    """Real sockets, Opus and phrase detection."""
    speaker = FakeSpeaker()
    voice = ResultVoice(config(root), FakeTts(), speaker, None)
    pages = ogg_pages(np.concatenate([silence(480), tone(800), silence(1200)]))
    quiet, phrase = pages[:6], pages[6:]
    async with fake_upstream() as up:
        cfg = BridgeConfig("127.0.0.1", 0, plain(up.port), max_sessions=1)
        stt = LfmSttFactory(Asr())  # type: ignore[arg-type]
        bridge = Bridge(cfg, stt, OwnerSocket.bind(root / "run" / "bridge.sock"), voice)
        await bridge.start()
        try:
            client = await connect(
                f"ws://127.0.0.1:{bridge.port}/api/chat", proxy=None, compression=None
            )
            assert await until(client, up, MOSHI) == [MOSHI]  # nothing extra for a stock client
            await speak(client, quiet)
            assert voice._session is not None
            voice._say("Two emails from Ada.")
            await asyncio.wait_for(speaker.started.wait(), 2)
            await until(client, up, SPEAKING)
            speaker.release.set()
            assert await until(client, up, MUTED) == [MUTED]
            await speak(client, phrase)
            assert await until(client, up, NORMAL) == [NORMAL]
            assert await until(client, up, MOSHI) == [MOSHI]
            await client.close()
        finally:
            await bridge.stop()
