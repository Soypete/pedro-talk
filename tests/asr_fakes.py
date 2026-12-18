"""Synthetic audio and a fake ``/v1/audio/transcriptions`` server for offline tests.

All audio here is generated: a 440 Hz tone for "speech" and digital silence.
No recorded voice is used anywhere in the tests.
"""

from __future__ import annotations

import contextlib
import email.parser
import email.policy
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import sphn

from pedro_bridge.vad import SAMPLE_RATE, Pcm

OPUS_FRAME = 1920
"""80 ms at 24 kHz: what Kyutai's client sends per audio message."""


def tone(ms: int, amplitude: float = 0.3) -> Pcm:
    t = np.arange(SAMPLE_RATE * ms // 1000) / SAMPLE_RATE
    return (amplitude * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)


def silence(ms: int) -> Pcm:
    return np.zeros(SAMPLE_RATE * ms // 1000, np.float32)


def ogg_pages(pcm: Pcm) -> list[bytes]:
    """Encode like Kyutai's client: one ``append_pcm`` per 80 ms, keep non-empty output."""
    writer = sphn.OpusStreamWriter(SAMPLE_RATE)
    padded = np.concatenate((pcm, np.zeros(-len(pcm) % OPUS_FRAME, np.float32)))
    pages = [
        writer.append_pcm(padded[i : i + OPUS_FRAME]) for i in range(0, len(padded), OPUS_FRAME)
    ]
    return [bytes(p) for p in pages if p]


@dataclass(frozen=True)
class Reply:
    status: int = 200
    body: bytes = b'{"text": "hello"}'
    delay_s: float = 0.0
    headers: tuple[tuple[str, str], ...] = (("Content-Type", "application/json"),)


@dataclass(frozen=True)
class Captured:
    method: str
    path: str
    content_type: str
    body: bytes

    def form(self) -> dict[str, tuple[str | None, str | None, bytes]]:
        """Multipart fields: name -> (filename, content type, payload)."""
        raw = f"Content-Type: {self.content_type}\r\n\r\n".encode() + self.body
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(raw)
        out: dict[str, tuple[str | None, str | None, bytes]] = {}
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True)
            assert isinstance(name, str)
            assert isinstance(payload, bytes)
            ctype = part.get("Content-Type")
            out[name] = (part.get_filename(), str(ctype) if ctype else None, payload)
        return out


@dataclass
class FakeAsr:
    reply: Callable[[int], Reply]
    port: int = 0
    requests: list[Captured] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def count(self) -> int:
        with self._lock:
            return len(self.requests)


@contextlib.contextmanager
def fake_asr(reply: Callable[[int], Reply] | Reply | None = None) -> Iterator[FakeAsr]:
    fixed = reply if isinstance(reply, Reply) else Reply()

    def constant(_n: int) -> Reply:
        return fixed

    fake = FakeAsr(reply if callable(reply) else constant)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            with fake._lock:
                n = len(fake.requests)
                fake.requests.append(
                    Captured("POST", self.path, self.headers.get("Content-Type", ""), body)
                )
            r = fake.reply(n)
            if r.delay_s:
                time.sleep(r.delay_s)
            self.send_response(r.status)
            for k, v in r.headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(r.body)))
            self.end_headers()
            with contextlib.suppress(OSError):
                self.wfile.write(r.body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    fake.port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
