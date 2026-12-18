"""Pedro is the only voice: the bridge runs without Moshi's server."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pytest
from websockets.asyncio.client import ClientConnection, connect

from pedro_bridge import Bridge, BridgeConfig
from pedro_bridge.__main__ import build, main, parse_args
from pedro_bridge.config import ConfigError
from pedro_bridge.moshi import PEDRO_LINE, PedroState, Who, pedro_line, pedro_state
from pedro_bridge.result_voice import TEXT_DOWN, TEXT_OUTAGE, ResultVoice
from pedro_bridge.stt import LfmSttFactory, NoStt
from pedro_protocol import Outcome, RequestTaken
from pedro_protocol.ipc import OwnerSocket
from pedro_voice.speech import PhraseCache
from pedro_worker.config import RoutingConfig, WorkerConfig

from .asr_fakes import ogg_pages, silence, tone
from .helpers import eventually
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_mute import Asr, speak
from .test_moshi_result_voice import FakeSpeaker, FakeTts
from .test_moshi_waits import DOWN, DROPPED, session
from .worker_fakes import config

MUTED, SPEAKING = pedro_state(PedroState.MUTED), pedro_state(PedroState.SPEAKING)


def settings(root: Path) -> WorkerConfig:
    routing = RoutingConfig(send_or_drop=True, one_voice=True)
    return config(root).model_copy(update={"routing": routing})


@contextlib.asynccontextmanager
async def bridge(root: Path, voice: ResultVoice) -> AsyncIterator[Bridge]:
    cfg = BridgeConfig("127.0.0.1", 0, None, max_sessions=1)
    stt = LfmSttFactory(Asr())  # type: ignore[arg-type]
    running = Bridge(cfg, stt, OwnerSocket.bind(root / "run" / "bridge.sock"), voice)
    await running.start()
    try:
        yield running
    finally:
        await running.stop()


async def open_client(running: Bridge) -> ClientConnection:
    return await connect(f"ws://127.0.0.1:{running.port}/api/chat", proxy=None, compression=None)


async def test_a_whole_turn_without_moshi(root: Path) -> None:
    """Real sockets, Opus and phrase detection."""
    speaker = FakeSpeaker()
    voice = ResultVoice(settings(root), FakeTts(), speaker, None)
    got: list[bytes | str] = []
    lines: list[bytes | str] = []

    async def receive(client: ClientConnection) -> None:
        async for message in client:
            (lines if message[0] == PEDRO_LINE else got).append(message)

    async with bridge(root, voice) as running:
        client = await open_client(running)
        receiving = asyncio.create_task(receive(client))
        await eventually(lambda: got == [MUTED])  # at once: the mic is on
        await speak(client, ogg_pages(np.concatenate([silence(480), tone(800), silence(1200)])))
        await eventually(lambda: running.counters.utterances_emitted == 1)

        async def quiet() -> None:
            while True:
                voice.activity(str(voice._session), False)
                await asyncio.sleep(0.1)

        listening = asyncio.create_task(quiet())
        await asyncio.wait_for(speaker.started.wait(), 2)
        await eventually(lambda: got == [MUTED, SPEAKING])
        speaker.release.set()
        await eventually(lambda: got == [MUTED, SPEAKING, MUTED])
        listening.cancel()
        await client.close()
        await receiving
        await eventually(lambda: voice._session is None)
        again = await open_client(running)
        assert await asyncio.wait_for(again.recv(), 1) == MUTED
        await again.close()
        assert running.counters.upstream_connect_failures == 0
    assert speaker.spoken == [TEXT_DOWN]  # no worker is connected
    assert lines == [pedro_line(Who.YOU, "what is next"), pedro_line(Who.PEDRO, TEXT_DOWN)]


async def test_moshi_is_never_let_through(root: Path) -> None:
    async with session(root, one_voice=True) as s:
        assert s.voice.moshi_state() is PedroState.MUTED
        s.result(s.say(), *DROPPED)
        assert s.voice.moshi_state() is PedroState.MUTED


async def test_chat_is_said_and_stray_speech_gets_silence(root: Path) -> None:
    speaker = Speaker()
    async with session(root, speaker, one_voice=True) as s:
        chat = s.say()
        s.voice.taken(RequestTaken(SESSION, chat, own_words=True))
        s.result(chat, Outcome.EXECUTED, "Morning!")
        await eventually(lambda: speaker.spoken == ["Morning!"])
        s.result(s.say(), *DROPPED)
        await asyncio.sleep(0.3)
        assert speaker.spoken == ["Morning!"]


async def test_an_outage_is_said_once_and_promises_no_chat(root: Path) -> None:
    speaker, tts = Speaker(), FakeTts()
    async with session(root, speaker, PhraseCache(tts), one_voice=True) as s:
        await eventually(lambda: s.voice._reading is not None)
        assert TEXT_DOWN in tts.asked  # made before it is needed
        assert TEXT_OUTAGE not in tts.asked
        for _ in range(2):
            s.result(s.say(), *DOWN)
            await eventually(lambda: s.voice._queue.empty() and not s.voice.ducking)
        await eventually(lambda: speaker.spoken == [TEXT_DOWN])
    assert TEXT_DOWN == "Oh, looks like our agent is down."


async def test_the_old_mode_still_says_that_it_can_chat(root: Path) -> None:
    speaker = Speaker()
    async with session(root, speaker) as s:
        s.result(s.say(), *DOWN)
        await eventually(lambda: speaker.spoken == [TEXT_OUTAGE])


# The command line ---------------------------------------------------------------------------


def arguments(root: Path, *more: str) -> argparse.Namespace:
    return parse_args(["--socket", str(root / "run" / "bridge.sock"), *more])


def test_without_moshi_its_address_and_certificate_are_not_needed(root: Path) -> None:
    cfg, _ = build(arguments(root), one_voice=True)
    assert cfg.upstream is None
    with pytest.raises(ValueError, match="upstream-ca"):
        build(arguments(root))


def test_a_bridge_with_nobody_to_speak_is_refused(root: Path) -> None:
    socket = OwnerSocket.bind(root / "run" / "bridge.sock")
    with pytest.raises(ConfigError, match="voice"):
        Bridge(BridgeConfig("127.0.0.1", 0, None), NoStt(), socket)


def test_answers_through_moshi_are_refused(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    worker = root / "worker.json"
    worker.write_text(settings(root).model_dump_json())
    voice = root / "voice.json"
    voice.write_text(f'{{"worker_config": "{worker}"}}')
    code = main(
        ["--socket", str(root / "run" / "bridge.sock"), "--stt", "lfm",
         "--voice-config", str(voice), "--answers", "through-moshi"]
    )  # fmt: skip
    assert code == 2
    assert "one_voice" in capsys.readouterr().err
