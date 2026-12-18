"""The speech-to-text seam: a scripted fixture engine and LFM3-Audio (Step 04a).

An engine works in two stages, so a slow model never holds up decoding:

1. ``push`` takes one audio message and returns finished work: a ``Transcript``
   (the fixture knows its text at once) or a ``Segment`` of audio that still
   needs transcribing. It must be quick.
2. ``transcribe`` turns a ``Segment`` into a ``Transcript``. It may take
   seconds. The bridge runs it from its own bounded queue.

Both run in worker threads, never on the forwarding path.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import sphn

from pedro_protocol import MAX_UTTERANCE_TEXT_BYTES, SttSource

from .asr import AsrClient
from .vad import SAMPLE_RATE, EnergyVad, Pcm, PushToTalk, Segment, VadConfig

MAX_FIXTURE_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class AudioChunk:
    """One client audio message without its kind byte: a slice of one Ogg/Opus stream."""

    ogg_opus: bytes
    at_ms: int
    push_to_talk: bool = False
    """The talk key was down when this message arrived."""


@dataclass(frozen=True, slots=True)
class Transcript:
    text: str
    started_ms: int
    ended_ms: int
    push_to_talk: bool = False
    arrived_ms: int | None = field(default=None, compare=False)
    """See :class:`~pedro_bridge.vad.Segment`."""


class SttDecodeError(ValueError):
    """The audio could not be decoded. The session's speech-to-text stops; audio still flows."""


Work = Transcript | Segment


class Stt(Protocol):
    """One session's speech-to-text engine. See the module docstring for the two stages."""

    @property
    def source(self) -> SttSource: ...

    def push(self, chunk: AudioChunk) -> list[Work]: ...

    def transcribe(self, segment: Segment) -> Transcript | None: ...


class SttFactory(Protocol):
    def new_session(self) -> Stt: ...


class FixtureError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class FixtureLine:
    after_audio_messages: int
    text: str


@dataclass(frozen=True, slots=True)
class FixtureScript:
    """Emit scripted text after a set number of client audio messages."""

    lines: tuple[FixtureLine, ...]

    def __post_init__(self) -> None:
        previous = 0
        for line in self.lines:
            if line.after_audio_messages <= previous:
                raise FixtureError("after_audio_messages must be >= 1 and strictly increasing")
            if not line.text.strip():
                raise FixtureError("text must not be empty")
            if len(line.text.encode()) > MAX_UTTERANCE_TEXT_BYTES:
                raise FixtureError("text longer than the protocol limit")
            previous = line.after_audio_messages

    @classmethod
    def load(cls, path: Path) -> FixtureScript:
        raw = path.read_bytes()
        if len(raw) > MAX_FIXTURE_BYTES:
            raise FixtureError("fixture file larger than 64 KiB")
        try:
            obj: Any = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise FixtureError(f"parse fixture: {exc.msg}") from exc
        if not isinstance(obj, dict) or set(obj) != {"lines"} or not isinstance(obj["lines"], list):
            raise FixtureError('fixture must be {"lines": [...]}')
        lines = []
        for item in obj["lines"]:
            if not isinstance(item, dict) or set(item) != {"after_audio_messages", "text"}:
                raise FixtureError("each line needs exactly after_audio_messages and text")
            count, text = item["after_audio_messages"], item["text"]
            if type(count) is not int or not isinstance(text, str):
                raise FixtureError("after_audio_messages is an integer, text is a string")
            lines.append(FixtureLine(count, text))
        return cls(tuple(lines))

    def new_session(self) -> Stt:
        return FixtureStt(self.lines)


@dataclass
class FixtureStt:
    lines: tuple[FixtureLine, ...]
    _next: int = 0
    _audio_messages: int = 0
    _phrase_started_ms: int | None = field(default=None)

    @property
    def source(self) -> SttSource:
        return SttSource.FIXTURE

    def push(self, chunk: AudioChunk) -> list[Work]:
        self._audio_messages += 1
        if self._phrase_started_ms is None:
            self._phrase_started_ms = chunk.at_ms
        if self._next >= len(self.lines):
            return []
        line = self.lines[self._next]
        if self._audio_messages < line.after_audio_messages:
            return []
        started = self._phrase_started_ms
        self._next += 1
        self._phrase_started_ms = None
        return [Transcript(line.text, started, chunk.at_ms)]

    def transcribe(self, segment: Segment) -> Transcript | None:
        return None


class NoStt:
    """No speech-to-text: audio is still forwarded, nothing is transcribed."""

    @property
    def source(self) -> SttSource:
        return SttSource.FIXTURE

    def push(self, chunk: AudioChunk) -> list[Work]:
        return []

    def transcribe(self, segment: Segment) -> Transcript | None:
        return None

    def new_session(self) -> Stt:
        return self


@dataclass
class LfmSttFactory:
    """LFM3-Audio through a loopback transcription endpoint. One shared HTTP client."""

    client: AsrClient
    vad: VadConfig = field(default_factory=VadConfig)

    def new_session(self) -> Stt:
        return LfmStt(self.client, EnergyVad(self.vad))

    def close(self) -> None:
        self.client.close()


@dataclass
class LfmStt:
    """Decode the user's Ogg/Opus to 24 kHz PCM, cut phrases, transcribe each one.

    The decoded audio lives only in memory, for one phrase at a time. Nothing
    is written to disk, and the text is returned, never logged.
    """

    client: AsrClient
    vad: EnergyVad
    _reader: Any = field(default_factory=lambda: sphn.OpusStreamReader(SAMPLE_RATE))
    _broken: bool = False
    _ptt: PushToTalk = field(default_factory=PushToTalk)

    @property
    def busy(self) -> bool:
        """The owner is talking."""
        return self._ptt.talking or self.vad.in_phrase

    @property
    def talking(self) -> bool:
        """The same, but not for a click."""
        return self._ptt.talking or self.vad.talking

    @property
    def source(self) -> SttSource:
        return SttSource.LFM3_AUDIO

    def push(self, chunk: AudioChunk) -> list[Work]:
        if self._broken:
            return []
        try:
            pcm = self._reader.append_bytes(chunk.ogg_opus)
        except ValueError as exc:  # sphn: not an Ogg page, or a bad Opus packet
            self._broken = True
            raise SttDecodeError("audio is not Ogg/Opus") from exc
        return list(self._cut(pcm, chunk))

    def _cut(self, pcm: Pcm, chunk: AudioChunk) -> Iterator[Segment]:
        """Phrases that ended in this chunk: push-to-talk by the key, open mic by the VAD."""
        if chunk.push_to_talk:
            talking = self._ptt.talking
            self._ptt.feed(pcm, chunk.at_ms / 1000)
            if self._ptt.talking:
                if not talking:
                    self.vad.discard()  # an open-mic phrase in progress is not merged
                self.vad.feed(np.zeros_like(pcm))  # keeps the sample clock running
                return
            # It may be only a tap. Until that is known, the open mic goes on.
        elif self._ptt.active:
            released = self._ptt.release()
            if released is not None:
                held, started_s = released
                yield Segment(held, int(started_s * 1000), chunk.at_ms, True, chunk.at_ms)
        for segment in self.vad.feed(pcm):
            # The VAD ends a phrase only after this much quiet.
            ended = max(0, chunk.at_ms - self.vad.config.silence_gap_ms)
            yield replace(segment, arrived_ms=ended)

    def transcribe(self, segment: Segment) -> Transcript | None:
        text = self.client.transcribe(segment.pcm)
        if not text:
            return None
        return Transcript(
            text, segment.started_ms, segment.ended_ms, segment.push_to_talk, segment.arrived_ms
        )
