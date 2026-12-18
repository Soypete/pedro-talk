"""LFM3-Audio speech in and out, both on this Mac.

* **Speech-to-text:** Step 04a's loopback client for ``llama serve``'s
  ``/v1/audio/transcriptions``, run in a worker thread.
* **Text-to-speech:** ``llama-tts`` from the same llama.cpp build, as Pedro
  Agent Step 01 ran it. ``llama serve`` 0.8.0 lists no speech endpoint, so
  each phrase is one short-lived process: an argument list (never a shell),
  a time limit, a ``0700`` scratch directory, and the WAV deleted after it is
  read. Fixed phrases ("One sec.") are made once at start and cached.

Transcripts are untrusted and never logged. Errors carry a category only.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from pedro_bridge.asr import AsrClient, AsrError
from pedro_bridge.vad import Pcm
from pedro_protocol import MAX_RESULT_TEXT_BYTES, SttSource

from .config import TtsConfig

logger = logging.getLogger(__name__)

MAX_WAV_BYTES = 32 * 1024 * 1024
MAX_SPOKEN_CHARS = MAX_RESULT_TEXT_BYTES
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


class Transcriber(Protocol):
    @property
    def source(self) -> SttSource: ...

    async def transcribe(self, pcm: Pcm) -> str | None: ...


class LfmTranscriber:
    def __init__(self, client: AsrClient) -> None:
        self._client = client
        self.failures: dict[str, int] = {}

    @property
    def source(self) -> SttSource:
        return SttSource.LFM3_AUDIO

    async def transcribe(self, pcm: Pcm) -> str | None:
        try:
            text = await asyncio.to_thread(self._client.transcribe, pcm)
        except AsrError as exc:
            key = exc.failure.value
            self.failures[key] = self.failures.get(key, 0) + 1
            logger.info("speech-to-text failed: %s", key)
            return None
        return text or None

    def close(self) -> None:
        self._client.close()


class TtsError(RuntimeError):
    """``llama-tts`` failed, timed out or wrote something that is not a WAV."""


class Synthesizer(Protocol):
    async def synthesize(self, text: str) -> bytes: ...


def clean_for_speech(text: str) -> str:
    """One line, no control characters, no leading dash (never read as a flag), capped."""
    text = " ".join(_CONTROL.sub(" ", text).split()).lstrip("-").strip()
    return text[:MAX_SPOKEN_CHARS]


def check_wav(data: bytes) -> None:
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise TtsError("llama-tts did not write a WAV file")
    if len(data) > MAX_WAV_BYTES:
        raise TtsError("llama-tts wrote an oversized WAV file")


class LlamaTts:
    def __init__(self, config: TtsConfig) -> None:
        binary = str(config.binary)
        if not config.binary.is_absolute():
            found = shutil.which(binary)
            if found is None:
                raise TtsError(f"{binary} is not on PATH")
            binary = found
        self._binary = binary
        self._config = config

    def argv(self, text: str, out: Path) -> list[str]:
        cfg = self._config
        return [
            self._binary,
            "-m", str(cfg.model),
            "-mm", str(cfg.mmproj),
            "-p", text,
            "--tts-voice", cfg.voice,
            "-o", str(out),
        ]  # fmt: skip

    async def synthesize(self, text: str) -> bytes:
        spoken = clean_for_speech(text)
        if not spoken:
            raise TtsError("nothing to say")
        with tempfile.TemporaryDirectory(prefix="pedro-tts-") as scratch:
            out = Path(scratch) / "out.wav"  # mkdtemp makes the directory 0700
            proc = await asyncio.create_subprocess_exec(
                *self.argv(spoken, out),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                code = await asyncio.wait_for(proc.wait(), self._config.timeout_s)
            except TimeoutError as exc:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
                raise TtsError("llama-tts timed out") from exc
            if code != 0:
                raise TtsError(f"llama-tts exited {code}")
            try:
                data = out.read_bytes()
            except FileNotFoundError as exc:
                raise TtsError("llama-tts wrote no file") from exc
        check_wav(data)
        return data


class PhraseCache:
    """Fixed phrases are synthesized once; everything else goes to the synthesizer."""

    def __init__(self, inner: Synthesizer) -> None:
        self._inner = inner
        self._cache: dict[str, bytes] = {}

    async def warm(self, phrases: Iterable[str]) -> None:
        for phrase in phrases:
            if phrase not in self._cache:
                self._cache[phrase] = await self._inner.synthesize(phrase)

    async def synthesize(self, text: str) -> bytes:
        cached = self._cache.get(text)
        return cached if cached is not None else await self._inner.synthesize(text)
