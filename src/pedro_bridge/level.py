"""Pedro's voice as loud as Moshi's, so that the switch between them does not jump."""

from __future__ import annotations

import io
import wave

import numpy as np

from pedro_voice.devices import decode_wav
from pedro_voice.speech import Synthesizer

from .vad import Pcm

MOSHI_DBFS = -21.3
"""Moshi's level while it talks: the median of 24 sessions on 2026-12-07, which were between
-24.0 and -17.2. LFM3's male voice was at -23.1, between -24.6 and -21.2."""
MAX_GAIN_DB = 6.0
PEAK = 0.9
QUIET = 0.01
"""Pauses do not count."""


def leveled(samples: Pcm, rate: int) -> Pcm:
    size = rate // 25
    frames = samples[: len(samples) // size * size].reshape(-1, size)
    power = np.mean(np.square(frames), axis=1)
    talking = power[power > QUIET**2]
    if len(talking) == 0:
        return samples
    gain_db = MOSHI_DBFS - 10 * np.log10(float(np.mean(talking)))
    gain = 10 ** (min(max(gain_db, -MAX_GAIN_DB), MAX_GAIN_DB) / 20)
    top = float(np.abs(samples).max())
    return samples * np.float32(min(gain, max(1.0, PEAK / top)))


class Leveled:
    def __init__(self, inner: Synthesizer) -> None:
        self._inner = inner

    async def synthesize(self, text: str) -> bytes:
        samples, rate = decode_wav(await self._inner.synthesize(text))
        pcm = np.clip(leveled(samples, rate) * 32767, -32768, 32767).astype("<i2")
        out = io.BytesIO()
        with wave.open(out, "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(rate)
            f.writeframes(pcm.tobytes())
        return out.getvalue()
