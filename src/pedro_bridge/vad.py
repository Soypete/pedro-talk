"""An energy voice-activity detector that cuts the user's audio into phrases.

It sees only PCM samples and keeps no audio after a phrase is handed off. It
is deliberately simple: a fixed loudness threshold per 20 ms frame, a silence
gap that ends a phrase, and a hard cap on phrase length.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import numpy.typing as npt

from .timings import PHRASE_QUIET_MS, TALKING_MS, TAP_MS

SAMPLE_RATE = 24_000
"""Moshi's client audio rate. Ogg/Opus is decoded straight to this rate."""

FRAME_SAMPLES = SAMPLE_RATE // 50
"""20 ms."""

FRAME_MS = 20

Pcm = npt.NDArray[np.float32]


@dataclass(frozen=True, slots=True)
class VadConfig:
    threshold_dbfs: float = -45.0
    """A frame louder than this (RMS, dB full scale) counts as speech."""

    silence_gap_ms: int = PHRASE_QUIET_MS
    """This much quiet after speech ends the phrase."""

    max_utterance_ms: int = 15_000
    """A phrase longer than this is cut, and the next one starts at once."""

    min_speech_ms: int = TALKING_MS
    """A phrase with less voiced audio than this is a click or a cough: dropped."""

    pre_roll_ms: int = 200
    """Quiet audio kept before the first voiced frame, so the first sound isn't clipped."""

    def __post_init__(self) -> None:
        if not -100.0 <= self.threshold_dbfs <= 0.0:
            raise ValueError("threshold_dbfs must be between -100 and 0")
        if not 100 <= self.silence_gap_ms <= 5_000:
            raise ValueError("silence_gap_ms must be 100 to 5000")
        if not 1_000 <= self.max_utterance_ms <= 30_000:
            raise ValueError("max_utterance_ms must be 1000 to 30000")
        if not 0 <= self.min_speech_ms < self.max_utterance_ms:
            raise ValueError("min_speech_ms must be at least 0 and below max_utterance_ms")
        if not 0 <= self.pre_roll_ms <= 1_000:
            raise ValueError("pre_roll_ms must be 0 to 1000")


@dataclass(frozen=True, slots=True)
class Segment:
    """One phrase of the user's audio, 24 kHz mono float PCM.

    ``started_ms`` and ``ended_ms`` count from the session's first audio sample.
    """

    pcm: Pcm = field(repr=False)
    started_ms: int
    ended_ms: int
    push_to_talk: bool = False
    """Captured from key press to key release (:class:`PushToTalk`), never by the VAD."""
    arrived_ms: int | None = None
    """When the phrase ended on the session's arrival clock, not the sample clock."""


class PushToTalk:
    """Audio from key press to key release, as one phrase. Both front ends use it."""

    def __init__(self, min_s: float = TAP_MS / 1000, max_s: float = 15.0) -> None:
        self._min = min_s
        self._max = max_s
        self._started: float | None = None
        self._blocks: list[Pcm] = []
        self._samples = 0
        self._stuck = False

    @property
    def active(self) -> bool:
        return self._started is not None

    @property
    def talking(self) -> bool:
        """The key has been down for longer than a tap."""
        return self._started is not None and self._samples / SAMPLE_RATE >= self._min

    def feed(self, pcm: Pcm, at_s: float) -> None:
        """One block captured while the key was held."""
        if self._started is None:
            self._started = at_s
            self._blocks, self._samples, self._stuck = [], 0, False
        if self._stuck:
            return
        self._blocks.append(pcm)
        self._samples += len(pcm)
        if self._samples / SAMPLE_RATE > self._max:
            self._stuck, self._blocks = True, []

    def release(self) -> tuple[Pcm, float] | None:
        """The phrase and when it started; ``None`` when too short, too long or empty."""
        started, blocks, stuck = self._started, self._blocks, self._stuck
        tap = not self.talking
        self._started, self._blocks, self._samples = None, [], 0
        if started is None or stuck or not blocks or tap:
            return None
        return np.concatenate(blocks), started


@dataclass
class EnergyVad:
    """Feed PCM in any chunk size; get finished phrases back."""

    config: VadConfig = field(default_factory=VadConfig)
    _carry: Pcm = field(default_factory=lambda: np.zeros(0, np.float32))
    _frames_seen: int = 0
    _pre_roll: list[Pcm] = field(default_factory=list)
    _phrase: list[Pcm] = field(default_factory=list)
    _phrase_start: int = 0
    _voiced: int = 0
    _quiet_run: int = 0

    def feed(self, pcm: Pcm) -> list[Segment]:
        data = np.concatenate((self._carry, pcm.astype(np.float32, copy=False)))
        whole = len(data) - len(data) % FRAME_SAMPLES
        self._carry = data[whole:].copy()
        out: list[Segment] = []
        for start in range(0, whole, FRAME_SAMPLES):
            segment = self._frame(data[start : start + FRAME_SAMPLES])
            if segment is not None:
                out.append(segment)
        return out

    def discard(self) -> None:
        """Forget a phrase in progress; the sample clock keeps counting."""
        self._phrase, self._pre_roll, self._voiced, self._quiet_run = [], [], 0, 0

    @property
    def in_phrase(self) -> bool:
        return bool(self._phrase)

    @property
    def talking(self) -> bool:
        """It is long enough to be speech, and not a click."""
        return self.in_phrase and self._voiced * FRAME_MS >= self.config.min_speech_ms

    def _frame(self, frame: Pcm) -> Segment | None:
        cfg = self.config
        index = self._frames_seen
        self._frames_seen += 1
        loud = _dbfs(frame) > cfg.threshold_dbfs
        if not self._phrase:
            if not loud:
                self._pre_roll.append(frame)
                if len(self._pre_roll) > cfg.pre_roll_ms // FRAME_MS:
                    self._pre_roll.pop(0)
                return None
            self._phrase = [*self._pre_roll, frame]
            self._phrase_start = index - len(self._pre_roll)
            self._pre_roll = []
            self._voiced, self._quiet_run = 1, 0
            return None
        self._phrase.append(frame)
        if loud:
            self._voiced += 1
            self._quiet_run = 0
        else:
            self._quiet_run += 1
        if self._quiet_run * FRAME_MS >= cfg.silence_gap_ms:
            return self._finish(drop_tail=self._quiet_run)
        if len(self._phrase) * FRAME_MS >= cfg.max_utterance_ms:
            return self._finish(drop_tail=0)
        return None

    def _finish(self, drop_tail: int) -> Segment | None:
        frames = self._phrase[: len(self._phrase) - drop_tail]
        voiced, start = self._voiced, self._phrase_start
        self._phrase, self._voiced, self._quiet_run = [], 0, 0
        if voiced * FRAME_MS < self.config.min_speech_ms:
            return None
        return Segment(
            pcm=np.concatenate(frames),
            started_ms=start * FRAME_MS,
            ended_ms=(start + len(frames)) * FRAME_MS,
        )


def _dbfs(frame: Pcm) -> float:
    rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float64))))
    return float(20.0 * np.log10(max(rms, 1e-10)))
