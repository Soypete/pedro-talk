"""Pedro is as loud as Moshi."""

from __future__ import annotations

import numpy as np
import pytest

from pedro_bridge.level import MOSHI_DBFS, PEAK, Leveled, leveled
from pedro_bridge.vad import SAMPLE_RATE, Pcm
from pedro_voice.devices import decode_wav

from .asr_fakes import silence, tone
from .test_e2e_eval import wav


def dbfs(pcm: Pcm) -> float:
    return float(20 * np.log10(np.sqrt(np.mean(np.square(pcm)))))


@pytest.mark.parametrize("start", [-24.0, -18.0])
def test_the_level_is_moshis_and_pauses_do_not_count(start: float) -> None:
    speech = tone(800)
    speech = speech * np.float32(10 ** ((start - dbfs(speech)) / 20))
    out = leveled(np.concatenate([speech, silence(2000)]), SAMPLE_RATE)
    assert dbfs(out[: len(speech)]) == pytest.approx(MOSHI_DBFS, abs=0.3)


def test_the_gain_is_limited() -> None:
    faint = tone(800)
    faint = faint * np.float32(10 ** ((-36 - dbfs(faint)) / 20))
    assert dbfs(leveled(faint, SAMPLE_RATE)) == pytest.approx(-30, abs=0.3)
    click = np.concatenate([tone(800) * np.float32(0.1), np.full(10, 0.8, np.float32)])
    assert float(np.abs(leveled(click, SAMPLE_RATE)).max()) <= PEAK + 0.001
    assert (leveled(silence(100), SAMPLE_RATE) == 0).all()


async def test_it_is_still_a_wav() -> None:
    class Tts:
        async def synthesize(self, _text: str) -> bytes:
            return wav(tone(400))

    samples, rate = decode_wav(await Leveled(Tts()).synthesize("x"))
    assert (rate, len(samples)) == (SAMPLE_RATE, len(tone(400)))
