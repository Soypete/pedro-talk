"""Cutting microphone audio into phrases, and marking which were push-to-talk."""

from __future__ import annotations

import numpy as np
import pytest

from pedro_bridge.vad import Pcm, VadConfig
from pedro_voice.capture import Phrase, Segmenter

from .voice_fakes import BLOCK_S, blocks, silence, tone


def run(
    seg: Segmenter,
    pcm: Pcm,
    *,
    start: float = 0.0,
    ptt: tuple[float, float] | None = None,
    muted: tuple[float, float] | None = None,
) -> list[Phrase]:
    out: list[Phrase] = []
    at = start
    for block in blocks(pcm):
        held = ptt is not None and ptt[0] <= at < ptt[1]
        quiet = muted is not None and muted[0] <= at < muted[1]
        out += seg.feed(block, at_s=at, ptt=held, muted=quiet)
        at += BLOCK_S
    return out


def _concat(*parts: Pcm) -> Pcm:
    return np.concatenate(parts)


def segmenter() -> Segmenter:
    return Segmenter(VadConfig(silence_gap_ms=300))


def test_open_mic_speech_is_a_phrase_without_push_to_talk() -> None:
    [p] = run(segmenter(), _concat(silence(0.5), tone(1.0), silence(1.0)))
    assert not p.push_to_talk
    assert p.started_s == pytest.approx(0.3, abs=0.05)  # 200 ms pre-roll
    assert p.ended_s == pytest.approx(1.5, abs=0.05)


def test_push_to_talk_phrase_runs_from_press_to_release() -> None:
    audio = _concat(silence(0.5), tone(0.8), silence(0.7))
    [p] = run(segmenter(), audio, ptt=(0.4, 1.5))
    assert p.push_to_talk
    assert p.started_s == pytest.approx(0.4)
    assert p.ended_s == pytest.approx(1.5)
    assert len(p.pcm) == pytest.approx(1.1 * 24_000, abs=10)


def test_pressing_push_to_talk_discards_the_open_mic_phrase_in_progress() -> None:
    """TV audio already running when the owner presses the key is not merged in."""
    audio = _concat(tone(0.6), tone(0.6), silence(1.0))
    phrases = run(segmenter(), audio, ptt=(0.6, 1.2))
    assert [p.push_to_talk for p in phrases] == [True]


def test_open_mic_audio_is_dropped_while_pedro_speaks() -> None:
    """Pedro's own read-back ('...say yes...') never reaches speech-to-text."""
    audio = _concat(tone(1.0), silence(1.0))
    assert run(segmenter(), audio, muted=(0.0, 2.0)) == []


def test_push_to_talk_still_captures_while_pedro_speaks() -> None:
    audio = _concat(tone(1.0), silence(0.5))
    [p] = run(segmenter(), audio, ptt=(0.2, 1.0), muted=(0.0, 1.5))
    assert p.push_to_talk


def test_a_tap_too_short_to_be_speech_is_dropped() -> None:
    audio = _concat(tone(0.5), silence(0.5))
    phrases = run(segmenter(), audio, ptt=(0.2, 0.3))
    assert not any(p.push_to_talk for p in phrases)


def test_a_stuck_key_yields_nothing() -> None:
    seg = Segmenter(VadConfig(silence_gap_ms=300), max_push_to_talk_s=2.0)
    audio = _concat(tone(3.0), silence(0.5))
    assert run(seg, audio, ptt=(0.0, 3.0)) == []


def test_busy_while_the_owner_is_talking() -> None:
    seg = segmenter()
    seg.feed(tone(BLOCK_S), at_s=0.0, ptt=True, muted=False)
    assert seg.busy
    seg.feed(silence(BLOCK_S), at_s=BLOCK_S, ptt=False, muted=False)
    assert not seg.busy
    seg.feed(tone(BLOCK_S), at_s=2 * BLOCK_S, ptt=False, muted=False)
    assert seg.busy  # an open-mic phrase in progress


def test_a_gap_in_the_microphone_restarts_the_open_mic_clock() -> None:
    """Dropped blocks must not make later phrases look older than they are."""
    seg = segmenter()
    run(seg, _concat(tone(0.5), silence(0.5)), start=0.0)
    [p] = run(seg, _concat(silence(0.3), tone(0.5), silence(0.5)), start=50.0)
    assert p.started_s == pytest.approx(50.1, abs=0.05)
    assert p.ended_s == pytest.approx(50.8, abs=0.05)
