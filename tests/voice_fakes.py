"""Fake audio, scripted speech-to-text and text-to-speech for the voice loop.

No microphone, speaker, key listener or model is touched. Audio is synthetic
PCM; a "WAV" from the scripted TTS is just the text it was asked to say.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field, replace

import numpy as np

from pedro_bridge.vad import SAMPLE_RATE, Pcm
from pedro_protocol import AgentResult, Outcome, UserUtterance
from pedro_worker.worker import Worker

BLOCK_S = 0.1
BLOCK = int(SAMPLE_RATE * BLOCK_S)


def typed(worker: Worker) -> Worker:
    """Set ``pending_id`` on a held result, as the worker will (one-assistant design,
    task 4). Today it only ends its text with the id. A result that has one is unchanged."""
    handle = worker.handle

    async def typed_handle(utterance: UserUtterance) -> AgentResult:
        result = await handle(utterance)
        if result.outcome is not Outcome.NEEDS_CONFIRMATION or result.pending_id is not None:
            return result
        return replace(result, pending_id=result.text.rsplit(" ", 1)[-1])

    worker.handle = typed_handle  # type: ignore[method-assign]
    return worker


def tone(seconds: float, amplitude: float = 0.3) -> Pcm:
    t = np.arange(int(SAMPLE_RATE * seconds), dtype=np.float32) / SAMPLE_RATE
    return (amplitude * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)


def silence(seconds: float) -> Pcm:
    return np.zeros(int(SAMPLE_RATE * seconds), dtype=np.float32)


def blocks(pcm: Pcm) -> list[Pcm]:
    return [pcm[i : i + BLOCK] for i in range(0, len(pcm), BLOCK)]


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


@dataclass
class ScriptedKeys:
    """Push-to-talk held during the given ``[start, end)`` intervals of the fake clock."""

    clock: FakeClock
    held_during: Sequence[tuple[float, float]] = ()
    confirm_presses: list[float] = field(default_factory=list)

    @property
    def held(self) -> bool:
        return any(a <= self.clock.now < b for a, b in self.held_during)

    def take_confirm_presses(self) -> list[float]:
        due = [t for t in self.confirm_presses if t <= self.clock.now]
        self.confirm_presses = [t for t in self.confirm_presses if t > self.clock.now]
        return due


@dataclass
class ScriptedMic:
    """Plays a script of PCM blocks, moving the fake clock one block at a time."""

    clock: FakeClock
    script: list[Pcm]
    pace_s: float = 0.0
    """Real seconds to sleep per block, so other tasks can run between blocks."""

    async def frames(self) -> AsyncIterator[tuple[Pcm, float]]:
        for block in self.script:
            at = self.clock.now
            yield block, at
            self.clock.now = at + len(block) / SAMPLE_RATE
            await asyncio.sleep(self.pace_s)


@dataclass
class ScriptedTranscriber:
    """Returns the next scripted text for each phrase it is given, in order."""

    texts: list[str | None]
    heard: list[tuple[float, float]] = field(default_factory=list)

    async def transcribe(self, pcm: Pcm) -> str | None:
        self.heard.append((0.0, len(pcm) / SAMPLE_RATE))
        return self.texts.pop(0) if self.texts else None


@dataclass
class ScriptedTts:
    fail_on: Callable[[str], bool] = lambda _text: False
    asked: list[str] = field(default_factory=list)

    async def synthesize(self, text: str) -> bytes:
        self.asked.append(text)
        if self.fail_on(text):
            raise RuntimeError("scripted tts failure")
        return text.encode()


@dataclass
class FakeSpeaker:
    """Records what was played. ``play`` takes ``seconds`` of the fake clock."""

    clock: FakeClock
    seconds: float = 1.0
    played: list[str] = field(default_factory=list)
    stopped: int = 0
    playing: bool = False

    async def play(self, wav: bytes) -> bool:
        self.playing = True
        self.played.append(wav.decode())
        self.clock.now += self.seconds
        await asyncio.sleep(0)
        self.playing = False
        return True

    def stop(self) -> None:
        self.stopped += 1
