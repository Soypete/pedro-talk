"""The whole loop over the real owner-only sockets: voice ⇄ worker ⇄ store.

Only the brain (scripted model), Kei (scripted), audio and speech are fakes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from pedro_bridge.vad import Pcm, VadConfig
from pedro_voice.approval import ApprovalGate, Heard
from pedro_voice.capture import Segmenter
from pedro_voice.config import TimingConfig
from pedro_voice.confirmation import StoreConfirmation
from pedro_voice.link import SocketLink
from pedro_voice.loop import VoiceLoop
from pedro_worker.policy import build_evaluator

from .test_voice_loop import CREATED, READ_BACK, _Source
from .test_worker import make
from .voice_fakes import (
    FakeClock,
    FakeSpeaker,
    ScriptedKeys,
    ScriptedTranscriber,
    ScriptedTts,
    typed,
)
from .worker_fakes import SCHEDULE_3PM, ScriptedKei, ScriptedModel


class SilentMic:
    async def frames(self) -> AsyncIterator[tuple[Pcm, float]]:
        await asyncio.Event().wait()
        yield  # type: ignore[misc]  # pragma: no cover


async def until(check: Callable[[], bool], limit_s: float = 5.0) -> None:
    """Poll a condition the loop's own tasks will make true (test helper)."""
    async with asyncio.timeout(limit_s):
        while not check():  # noqa: ASYNC110 - the state lives in tasks we do not own
            await asyncio.sleep(0.01)


async def test_request_read_back_push_to_talk_yes_over_sockets(root: Path) -> None:
    kei = ScriptedKei()
    worker = typed(make(root, ScriptedModel(SCHEDULE_3PM), kei))
    clock = FakeClock()
    speaker = FakeSpeaker(clock)
    link = SocketLink(worker.config)
    await link.start()
    voice = VoiceLoop(
        link=link,
        confirmation=StoreConfirmation(
            worker.config,
            evaluator=build_evaluator(worker.config.kei, "pedro-realtime", client=kei),
        ),
        transcriber=_Source(ScriptedTranscriber([])),
        tts=ScriptedTts(),
        speaker=speaker,
        keys=ScriptedKeys(clock),
        segmenter=Segmenter(VadConfig()),
        gate=ApprovalGate(window_s=10.0),
        timing=TimingConfig(),
        brain_host="pedrogpt",
        clock=clock,
    )
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(worker.run(stop)),
        asyncio.create_task(voice.run(SilentMic(), stop)),
    ]
    try:
        # The worker connects to the voice's utterance socket on its own retry loop.
        await until(lambda: worker.counters.connects == 1)
        await voice.handle_heard(Heard("check my email every day at 3pm", 1.0, 2.5, True))
        await until(lambda: speaker.played == [*READ_BACK])
        await until(lambda: voice.gate.pending is not None)
        clock.now += 1.0
        await voice.handle_heard(Heard("yes", clock.now, clock.now + 0.5, True))
        await until(lambda: speaker.played[-1:] == [CREATED])
        assert [i.id for i in worker.store.active()] == ["wf-1"]
        assert worker.counters.needs_confirmation == 1
    finally:
        stop.set()
        await asyncio.gather(*tasks)
        await link.close()
