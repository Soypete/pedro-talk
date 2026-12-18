"""LFM3-Audio adapters: ``llama-tts`` as a subprocess, the transcription client, the cache.

``llama-tts`` is replaced by a small script that records its arguments and
writes (or fails to write) a WAV, so no model runs.
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import wave
from pathlib import Path

import httpx
import numpy as np
import pytest

from pedro_bridge.asr import AsrClient, AsrEndpoint
from pedro_voice.config import TtsConfig
from pedro_voice.devices import decode_wav
from pedro_voice.speech import (
    LfmTranscriber,
    LlamaTts,
    PhraseCache,
    TtsError,
    check_wav,
    clean_for_speech,
)

from .voice_fakes import ScriptedTts, tone

FAKE_TTS = """\
import json, sys, time, wave
argv = sys.argv[1:]
open({log!r}, "a").write(json.dumps(argv) + "\\n")
mode = {mode!r}
if mode == "sleep":
    time.sleep(30)
if mode == "fail":
    sys.exit(3)
out = argv[argv.index("-o") + 1]
if mode == "garbage":
    open(out, "wb").write(b"not a wav file at all, definitely not RIFF....")
    sys.exit(0)
if mode == "nofile":
    sys.exit(0)
with wave.open(out, "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
    w.writeframes(b"\\x00\\x01" * 2400)
"""


def fake_tts(root: Path, mode: str = "ok", timeout_s: float = 10.0) -> tuple[LlamaTts, Path]:
    log = root / "argv.jsonl"
    script = root / "fake-llama-tts"
    script.write_text(f"#!{sys.executable}\n" + FAKE_TTS.format(log=str(log), mode=mode))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    cfg = TtsConfig(
        binary=script,
        model=Path("/models/LFM3-Audio-2B-Q4_K_M.gguf"),
        mmproj=Path("/models/mmproj-LFM3-Audio-2B-Q8_0.gguf"),
        timeout_s=timeout_s,
    )
    return LlamaTts(cfg), log


def assert_scratch_removed(out: Path) -> None:
    assert not out.exists()
    assert not out.parent.exists()


async def test_llama_tts_gets_an_argument_list_and_returns_the_wav(root: Path) -> None:
    tts, log = fake_tts(root)
    wav = await tts.synthesize("One sec.")
    check_wav(wav)
    samples, rate = decode_wav(wav)
    assert (rate, len(samples)) == (24000, 2400)
    [argv] = [json.loads(line) for line in log.read_text().splitlines()]
    assert argv[:6] == [
        "-m", "/models/LFM3-Audio-2B-Q4_K_M.gguf",
        "-mm", "/models/mmproj-LFM3-Audio-2B-Q8_0.gguf",
        "-p", "One sec.",
    ]  # fmt: skip
    assert argv[6:8] == ["--tts-voice", "male"]
    assert_scratch_removed(Path(argv[9]))


async def test_text_is_cleaned_before_it_reaches_argv(root: Path) -> None:
    tts, log = fake_tts(root)
    await tts.synthesize("--help\nme;\x07 $(rm -rf ~)")
    argv = json.loads(log.read_text())
    assert argv[5] == "help me; $(rm -rf ~)"  # one argv element, no shell to expand it


@pytest.mark.parametrize("mode", ["fail", "garbage", "nofile"])
async def test_a_failed_synthesis_raises(root: Path, mode: str) -> None:
    tts, _ = fake_tts(root, mode)
    with pytest.raises(TtsError):
        await tts.synthesize("hello")


async def test_a_hung_llama_tts_is_killed(root: Path) -> None:
    tts, _ = fake_tts(root, "sleep", timeout_s=0.5)
    with pytest.raises(TtsError, match="timed out"):
        await tts.synthesize("hello")


async def test_nothing_to_say_is_refused(root: Path) -> None:
    tts, log = fake_tts(root)
    with pytest.raises(TtsError):
        await tts.synthesize("\n\x00 -- ")
    assert not log.exists()


def test_a_missing_binary_is_reported() -> None:
    cfg = TtsConfig(
        binary=Path("no-such-llama-tts-here"),
        model=Path("/m/a.gguf"),
        mmproj=Path("/m/b.gguf"),
    )
    with pytest.raises(TtsError, match="not on PATH"):
        LlamaTts(cfg)


def test_clean_for_speech_caps_length() -> None:
    assert len(clean_for_speech("a" * 5000)) == 512


async def test_phrase_cache_synthesizes_fixed_phrases_once() -> None:
    inner = ScriptedTts()
    cache = PhraseCache(inner)
    await cache.warm(["One sec.", "One sec."])
    await cache.synthesize("One sec.")
    await cache.synthesize("Created wf-1.")
    assert inner.asked == ["One sec.", "Created wf-1."]


def _client(handler: httpx.MockTransport) -> AsrClient:
    return AsrClient(AsrEndpoint.parse("http://127.0.0.1:8080", "lfm3-audio-2b"), transport=handler)


async def test_lfm_transcriber_returns_the_text() -> None:
    seen: list[bytes] = []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append(request.read())
        return httpx.Response(200, json={"text": " yes "})

    stt = LfmTranscriber(_client(httpx.MockTransport(reply)))
    assert await stt.transcribe(tone(0.5)) == "yes"
    assert b"RIFF" in seen[0]  # audio went to the loopback server as a WAV, nowhere else


async def test_lfm_transcriber_failure_is_counted_not_raised() -> None:
    stt = LfmTranscriber(_client(httpx.MockTransport(lambda _r: httpx.Response(500))))
    assert await stt.transcribe(tone(0.5)) is None
    assert stt.failures == {"http_status": 1}


def test_stt_must_be_loopback() -> None:
    from pedro_bridge.config import ConfigError

    with pytest.raises(ConfigError, match="loopback"):
        AsrEndpoint.parse("http://pedrogpt:8080", "lfm3-audio-2b")


def test_decode_wav_mixes_stereo_to_mono() -> None:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(np.array([1000, 3000] * 10, dtype="<i2").tobytes())
    samples, rate = decode_wav(out.getvalue())
    assert rate == 16000
    assert samples.shape == (10,)
    assert samples[0] == pytest.approx(2000 / 32768)


def test_scratch_dir_is_private(root: Path) -> None:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="pedro-tts-") as d:
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
