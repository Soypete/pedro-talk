"""Pedro tells Moshi an answer privately, and Moshi tells the owner, who hears one voice.

Moshi takes no text, so LFM3 says the message and the bridge sends that sound to Moshi in place
of the microphone. It is never played. Speech to text gets the microphone itself, taken before
this point, so a private message is never transcribed, sent to the worker or taken as a yes.

Moshi may change the message or ignore it: ``evals/handoff`` measures how often. Only an answer in
the model's own words goes this way. Read-backs, what was done after a yes, reminders, refusals
and everything from mail, calendar, tools or agents is always said aloud, word for word.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import numpy as np
import sphn

from .moshi import MoshiKind
from .vad import SAMPLE_RATE, Pcm

MESSAGE = "{answer} Can you say that again?"
"""What LFM3 says to Moshi: the best of seven wordings in ``evals/handoff``, and still bad."""


class MoshiEar:
    """What Moshi hears: the microphone, or a private message in its place."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._reader = sphn.OpusStreamReader(SAMPLE_RATE)
        self._writer = sphn.OpusStreamWriter(SAMPLE_RATE)
        self._message: Pcm = np.zeros(0, np.float32)
        self._told: asyncio.Event | None = None
        self.broken = False
        """The microphone could not be decoded. It is passed on, and nothing can be told."""

    def hear(self, message: bytes) -> list[bytes]:
        """An audio message of the client. Returns what Moshi gets for it."""
        if not self.broken:
            try:
                pcm = self._reader.append_bytes(message[1:])
            except ValueError:
                self.broken = True
        if self.broken:
            return [message]
        if self._told is not None:
            part, self._message = self._message[: len(pcm)], self._message[len(pcm) :]
            pcm = np.concatenate([part, np.zeros(len(pcm) - len(part), np.float32)])
            if len(self._message) == 0:
                self._told.set()
                self._told = None
        page = bytes(self._writer.append_pcm(pcm)) if len(pcm) else b""
        return [bytes([MoshiKind.AUDIO]) + page] if page else []

    async def tell(self, pcm: Pcm) -> float | None:
        """In real time, because the microphone's messages set the pace. Returns when it ended,
        or ``None``: Moshi did not get all of it."""
        if self.broken:
            return None
        told = self._told = asyncio.Event()
        self._message = pcm
        try:
            async with asyncio.timeout(len(pcm) / SAMPLE_RATE + 1.0):
                await told.wait()
        except TimeoutError:
            return None
        finally:
            if self._told is told:
                self._told = None
                self._message = np.zeros(0, np.float32)
        return self._clock()
