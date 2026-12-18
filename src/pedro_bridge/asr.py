"""A client for one loopback ``POST /v1/audio/transcriptions`` endpoint.

The request is the shape validated against LFM3-Audio on ``llama serve`` on
2026-11-04: multipart ``file`` (16 kHz mono 16-bit WAV) and ``model``. The
reply's ``text`` is untrusted: it is whatever the model heard. This module
never logs it; errors carry a fixed category, never the response.
"""

from __future__ import annotations

import io
import ipaddress
import json
import time
import wave
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import httpx
import numpy as np
import sphn

from pedro_protocol import MAX_UTTERANCE_TEXT_BYTES

from .config import ConfigError
from .vad import SAMPLE_RATE, Pcm

TRANSCRIPTIONS_PATH = "/v1/audio/transcriptions"
WAV_SAMPLE_RATE = 16_000
MAX_RESPONSE_BYTES = 64 * 1024
MAX_MODEL_BYTES = 128


class AsrFailure(StrEnum):
    """Why a transcription failed. A closed set, so it is safe to count and log."""

    CONNECT = "connect"
    TIMEOUT = "timeout"
    HTTP_STATUS = "http_status"
    OVERSIZE = "oversize"
    BAD_RESPONSE = "bad_response"


class AsrError(Exception):
    def __init__(self, failure: AsrFailure) -> None:
        super().__init__(failure.value)
        self.failure = failure


@dataclass(frozen=True)
class AsrEndpoint:
    """``http://<loopback>:<port>`` and a model name. Nothing else is accepted."""

    base: str
    model: str
    timeout_s: float = 10.0

    @classmethod
    def parse(cls, url: str, model: str, timeout_s: float = 10.0) -> AsrEndpoint:
        def bad(why: str) -> ConfigError:
            return ConfigError(f"--stt-url {url!r}: {why}")

        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise bad("not a URL") from exc
        if parts.scheme != "http":
            raise bad("scheme must be http (the server is on this machine)")
        if "@" in parts.netloc:
            raise bad("credentials in the URL are refused")
        host = parts.hostname or ""
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise bad("host must be loopback (localhost, 127.0.0.0/8 or [::1])")
        if port is None:
            raise bad("port is required")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise bad(f"give only scheme, host and port; {TRANSCRIPTIONS_PATH} is added")
        if not model.strip() or len(model.encode()) > MAX_MODEL_BYTES:
            raise ConfigError("--stt-model must be 1 to 128 bytes")
        if not 0 < timeout_s <= 60:
            raise ConfigError("--stt-timeout must be above 0 and at most 60 seconds")
        return cls(base=f"http://{parts.netloc}", model=model, timeout_s=timeout_s)


@dataclass
class AsrClient:
    """A blocking client: the bridge calls it from a worker thread, never the event loop."""

    endpoint: AsrEndpoint
    transport: httpx.BaseTransport | None = None
    _client: httpx.Client = field(init=False, repr=False)

    def __post_init__(self) -> None:
        # trust_env=False: no ambient proxy settings and no .netrc credentials.
        # follow_redirects=False: a 3xx is an error, never a second request.
        self._client = httpx.Client(
            base_url=self.endpoint.base,
            timeout=self.endpoint.timeout_s,
            transport=self.transport,
            trust_env=False,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def transcribe(self, pcm: Pcm) -> str:
        """The text the server heard, stripped; may be empty. Raises ``AsrError``."""
        wav = wav_bytes(pcm)
        deadline = time.monotonic() + self.endpoint.timeout_s
        try:
            with self._client.stream(
                "POST",
                TRANSCRIPTIONS_PATH,
                files={"file": ("segment.wav", wav, "audio/wav")},
                data={"model": self.endpoint.model},
            ) as resp:
                if resp.status_code != httpx.codes.OK:
                    raise AsrError(AsrFailure.HTTP_STATUS)
                body = bytearray()
                for part in resp.iter_bytes():
                    body += part
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise AsrError(AsrFailure.OVERSIZE)
                    if time.monotonic() > deadline:
                        raise AsrError(AsrFailure.TIMEOUT)
        except httpx.TimeoutException as exc:
            raise AsrError(AsrFailure.TIMEOUT) from exc
        except httpx.HTTPError as exc:
            raise AsrError(AsrFailure.CONNECT) from exc
        return parse_text(bytes(body))


def parse_text(body: bytes) -> str:
    try:
        obj: Any = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise AsrError(AsrFailure.BAD_RESPONSE) from exc
    if not isinstance(obj, dict) or not isinstance(obj.get("text"), str):
        raise AsrError(AsrFailure.BAD_RESPONSE)
    text: str = obj["text"].strip()
    if len(text.encode()) > MAX_UTTERANCE_TEXT_BYTES:
        raise AsrError(AsrFailure.OVERSIZE)
    return text


def wav_bytes(pcm: Pcm) -> bytes:
    """24 kHz float PCM as a 16 kHz mono 16-bit WAV file."""
    resampled = np.asarray(sphn.resample(pcm, SAMPLE_RATE, WAV_SAMPLE_RATE), dtype=np.float32)
    samples = (np.clip(resampled, -1.0, 1.0) * 32767.0).astype("<i2")
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(WAV_SAMPLE_RATE)
        w.writeframes(samples.tobytes())
    return out.getvalue()
