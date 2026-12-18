"""What the owner hears of Moshi: its stream, held, skipped or faded without a click.

Moshi's server sends a never-ending Ogg/Opus stream in real time. A held reply is played late
from its beginning: skipping what was held would start a greeting in the middle of a word. The
quiet before the reply is left out, and later pauses are shortened until Moshi is on time
again. One block goes out for each that comes in, so the client never has more than it plays
now, and a mute works at once.

The sound is decoded and encoded again: then the client's stream has no gaps, and the edges
can be faded.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

import numpy as np
import sphn

from .moshi import MoshiKind
from .moshi_words import HEARD, HELD, MUTED
from .timings import LOUD, PAUSE_KEPT_S, RESUME_PAUSE_S, RESUME_WAIT_S
from .vad import SAMPLE_RATE, Pcm

MAX_HELD_S = 20.0
PAGE = b"OggS"
"""How each of the server's sound messages starts: it sends whole pages."""


class Gate(Enum):
    OPEN = "open"
    HELD = "held"
    """Keep it: it may be played later."""
    SHUT = "shut"
    """Nobody will hear it."""


@dataclass
class Block:
    pcm: Pcm
    at: float
    words: str = ""
    """What Moshi said here, for the log."""

    @property
    def seconds(self) -> float:
        return len(self.pcm) / SAMPLE_RATE

    @property
    def loud(self) -> bool:
        return len(self.pcm) > 0 and float(np.sqrt(np.mean(np.square(self.pcm)))) > LOUD


Told = Callable[[str, str, float], None]
"""The words, what became of them, and when they were heard or would have been."""


def _ignore(_words: str, _fate: str, _at: float) -> None: ...


@dataclass
class Flow:
    """The delay line, on decoded sound."""

    clock: Callable[[], float]
    told: Told = _ignore
    _line: deque[Block] = field(default_factory=deque)
    _before: Gate = Gate.OPEN
    playing: bool = False
    _quiet_s: float = 0.0
    """How long the sound that went out last has been quiet."""
    _pause_s: float = 0.0
    """How long Moshi has been quiet, in what comes in."""
    _line_after_s: float = 0.0
    """The same when the line began."""
    _wait_until: float | None = None
    """Skip until Moshi pauses, or until this time."""

    def next(self, block: Block, gate: Gate, since: float | None = None) -> Pcm | None:
        """One block in, and at most one out."""
        before, self._before = self._before, gate
        if gate is Gate.HELD and before is not Gate.HELD:
            self.drop(HELD)  # it was still late from the hold before
            self._line_after_s = self._pause_s
        paused_s = self._pause_s
        self._pause_s = 0.0 if block.loud else self._pause_s + block.seconds
        if gate is Gate.OPEN:
            if before is Gate.HELD:
                self._release(since)
            return self._play(block, paused_s)
        if gate is Gate.SHUT:
            self.drop(MUTED if before is not Gate.HELD else HELD)
            self._wait_until = self.clock() + RESUME_WAIT_S
        else:
            self._wait_until = None
        if self.playing:  # the last block fades out
            self.playing = False
            self._tell(block, HEARD)
            return _ramp(block.pcm, down=True)
        if gate is Gate.HELD:
            self._line.append(block)
            while sum(b.seconds for b in self._line) > MAX_HELD_S:
                self._tell(self._line.popleft(), HELD)
        else:
            self._tell(block, MUTED)
        return None

    def _release(self, since: float | None) -> None:
        """Start with the first thing that Moshi began to say after the owner stopped. What
        was going on before belongs to something else."""
        quiet_s = self._line_after_s
        while self._line:
            first = self._line[0]
            new = since is None or first.at >= since
            if new and first.loud and quiet_s >= RESUME_PAUSE_S:
                return
            quiet_s = 0.0 if first.loud else quiet_s + first.seconds
            self._tell(self._line.popleft(), HELD)
        self._wait_until = self.clock() + RESUME_WAIT_S

    def _play(self, block: Block, paused_s: float) -> Pcm | None:
        if self._wait_until is not None:
            if max(paused_s, self._pause_s) < RESUME_PAUSE_S and self.clock() < self._wait_until:
                self._tell(block, MUTED)
                return None
            self._wait_until = None
        self._line.append(block)
        out = self._line.popleft()
        while self._line and not out.loud and self._quiet_s >= PAUSE_KEPT_S:
            self._tell(out, HEARD)  # a word may belong to the quiet before its sound
            out = self._line.popleft()
        self._quiet_s = 0.0 if out.loud else self._quiet_s + out.seconds
        self._tell(out, HEARD)
        pcm = out.pcm if self.playing else _ramp(out.pcm, down=False)
        self.playing = True
        return pcm

    def began(self, since: float) -> bool:
        """What is held has something in it that Moshi began to say after ``since``."""
        quiet_s = self._line_after_s
        for block in self._line:
            if block.at >= since and block.loud and quiet_s >= RESUME_PAUSE_S:
                return True
            quiet_s = 0.0 if block.loud else quiet_s + block.seconds
        return False

    def drop(self, fate: str) -> None:
        while self._line:
            self._tell(self._line.popleft(), fate)

    def _tell(self, block: Block, fate: str) -> None:
        if block.words:
            self.told(block.words, fate, self.clock() if fate is HEARD else block.at)


def _ramp(pcm: Pcm, *, down: bool) -> Pcm:
    ramp = np.linspace(0.0, 1.0, len(pcm), dtype=np.float32)
    return pcm * (ramp[::-1] if down else ramp)


class MoshiSound:
    """``Flow`` on Moshi's messages."""

    def __init__(self, clock: Callable[[], float], told: Told = _ignore) -> None:
        self._clock = clock
        self._flow = Flow(clock, told)
        self._told = told
        self._open = True
        self._reader = sphn.OpusStreamReader(SAMPLE_RATE)
        self._writer = sphn.OpusStreamWriter(SAMPLE_RATE)
        self._words = ""
        self.broken = False
        """The sound could not be decoded. Then it is passed on or dropped as it is."""

    @property
    def playing(self) -> bool:
        """The next block that is held or shut still goes out, as a fade."""
        return self._flow.playing and not self.broken

    def began(self, since: float) -> bool:
        return not self.broken and self._flow.began(since)

    def words(self, piece: str) -> None:
        """Text arrives before the sound that it belongs to."""
        self._words += piece

    def close(self) -> None:
        """Nothing more comes, so what is still held was not heard."""
        self._flow.drop(HELD)
        self._tell_rest()

    def _tell_rest(self) -> None:
        words, self._words = self._words, ""
        if words:
            self._told(words, HEARD if self._open else MUTED, self._clock())

    def take(self, message: bytes, gate: Gate, since: float | None = None) -> list[bytes]:
        """An audio message of Moshi's. Returns what the client gets now."""
        if not message[1:].startswith(PAGE):  # the decoder would wait for the rest of it
            self.broken = True
        if not self.broken:
            try:
                pcm = self._reader.append_bytes(message[1:])
            except ValueError:
                self.broken = True
        self._open = gate is Gate.OPEN
        if self.broken:
            self._tell_rest()
            return [message] if gate is Gate.OPEN else []
        if len(pcm) == 0:  # the stream's header: this stream has its own
            return []
        words, self._words = self._words, ""
        out = self._flow.next(Block(pcm, self._clock(), words), gate, since)
        page = b"" if out is None else bytes(self._writer.append_pcm(out))
        return [bytes([MoshiKind.AUDIO]) + page] if page else []
