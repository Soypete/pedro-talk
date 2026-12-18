"""Best-effort one-way animation feed; no audio or text leaves the process."""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import queue
import socket
import stat
import threading
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np


class Publisher:
    """A bounded, lossy queue drained by a daemon, isolated from voice work."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=16)
        threading.Thread(target=self._run, daemon=True, name="pedro-face", args=()).start()

    def offer(self, kind: str, value: Any) -> None:
        with contextlib.suppress(queue.Full):
            self.queue.put_nowait((kind, value))

    def _run(self) -> None:
        import sphn

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.setblocking(False)
        reader: Any = None
        wav_levels: list[float] = []
        wav_start = 0.0
        last_sent = 0.0

        def send(kind: str, active: bool, level: float = 0.0) -> None:
            with contextlib.suppress(OSError):
                sock.sendto(json.dumps([kind, active, level]).encode(), self.path)

        while True:
            try:
                kind, value = self.queue.get(timeout=0.05)
                if kind in ("listening", "checking"):
                    send(kind, bool(value))
                elif kind == "wav":
                    wav_start = time.monotonic()
                    wav_levels = wav_envelope(value)
                    send("talking", True, wav_levels[0] if wav_levels else 0.2)
                elif kind == "stop":
                    wav_levels = []
                    send("talking", False)
                elif kind == "moshi_reset":
                    reader = sphn.OpusStreamReader(24000)
                    send("talking", False)
                elif kind == "moshi" and reader is not None:
                    try:
                        pcm = reader.append_bytes(value)
                        if len(pcm):
                            level = min(1.0, float(np.sqrt(np.mean(np.square(pcm)))) * 5)
                            send("talking", level > 0.025, level)
                    except Exception:
                        reader = None
                        send("talking", False)
            except queue.Empty:
                pass
            except Exception:
                # Animation failures cannot stop audio.
                wav_levels = []
            now = time.monotonic()
            if wav_levels and now - last_sent >= 0.05:
                index = int((now - wav_start) / 0.05)
                if index < len(wav_levels):
                    send("talking", True, wav_levels[index])
                last_sent = now


def wav_envelope(data: bytes) -> list[float]:
    """Synthetic or TTS 16-bit PCM WAV into 50ms RMS windows, off the voice loop."""
    with wave.open(io.BytesIO(data), "rb") as wav:
        if wav.getsampwidth() != 2:
            return []
        channels, rate = wav.getnchannels(), wav.getframerate()
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(np.float32)
    size = max(1, rate * channels // 20)
    return [
        min(1.0, float(np.sqrt(np.mean(np.square(samples[i : i + size])))) / 6553.6)
        for i in range(0, len(samples), size)
    ]


def configured_publisher() -> Publisher | None:
    path = os.environ.get("PEDRO_FACE_SOCKET")
    if not path:
        return None
    try:
        return Publisher(path)
    except (OSError, RuntimeError):
        return None


class Receiver:
    """Owner-only datagram endpoint with expiring display signals."""

    def __init__(self, path: Path) -> None:
        parent = path.parent.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid()
            or stat.S_IMODE(parent.st_mode) != 0o700
        ):
            raise ValueError("face socket parent must be an owner-owned 0700 directory")
        self.path = path
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(str(path))  # never replace an existing file or socket
        os.chmod(path, 0o600)
        self.sock.setblocking(False)
        self.identity = path.stat().st_ino
        self.signals: dict[str, tuple[float, float]] = {}

    def poll(self) -> tuple[str, float]:
        now = time.monotonic()
        for _ in range(32):
            try:
                raw = self.sock.recv(256)
            except BlockingIOError:
                break
            try:
                value = json.loads(raw)
                if (
                    not isinstance(value, list)
                    or len(value) != 3
                    or value[0] not in ("listening", "checking", "talking")
                    or type(value[1]) is not bool
                    or type(value[2]) not in (float, int)
                    or not math.isfinite(value[2])
                    or not 0 <= value[2] <= 1
                ):
                    continue
                kind, active, level = value
                if active:
                    self.signals[kind] = (now, float(level))
                else:
                    self.signals.pop(kind, None)
            except (ValueError, UnicodeDecodeError, TypeError):
                continue
        # Checking is received, and not shown: the face keeps what is there.
        for kind in ("talking", "listening"):
            stamp, level = self.signals.get(kind, (0.0, 0.0))
            if now - stamp < 1.0:
                return kind, level
        return "idle", 0.0

    def close(self) -> None:
        self.sock.close()
        try:
            if self.path.stat().st_ino == self.identity:
                self.path.unlink()
        except FileNotFoundError:
            pass
