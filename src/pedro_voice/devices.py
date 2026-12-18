"""The owner's microphone, speaker and keys. Live only: offline tests use fakes.

``sounddevice`` (PortAudio) and ``pynput`` are the optional ``live`` extra and
are imported only here, only when the live loop starts. On macOS the terminal
needs Microphone permission, and Input Monitoring permission for the key
listener to see key-down and key-up events.

Push-to-talk needs real key-up events: a terminal only sees characters, and
key auto-repeat cannot tell "held" from "pressed twice". That is why this is
a key listener and not ``stdin``.
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading
import time
import wave
from collections.abc import AsyncIterator, Sequence
from typing import Any, Protocol

import numpy as np

from pedro_bridge.vad import SAMPLE_RATE, Pcm

logger = logging.getLogger(__name__)

BLOCK_S = 0.05
MIC_QUEUE_BLOCKS = 200
"""Ten seconds of audio. When the loop falls further behind, blocks are dropped."""


class Microphone(Protocol):
    def frames(self) -> AsyncIterator[tuple[Pcm, float]]:
        """24 kHz mono float blocks, each with the monotonic time of its first sample."""
        ...


class Speaker(Protocol):
    @property
    def playing(self) -> bool: ...

    async def play(self, wav: bytes) -> bool:
        """Play to the end (``True``) or until ``stop()`` (``False``)."""
        ...

    def stop(self) -> None: ...


class Keys(Protocol):
    @property
    def held(self) -> bool:
        """Push-to-talk is down right now."""
        ...

    def take_confirm_presses(self) -> list[float]:
        """Monotonic times of confirm-key presses since the last call."""
        ...


def decode_wav(data: bytes) -> tuple[Pcm, int]:
    """16-bit PCM WAV to mono float32 and its sample rate."""
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("only 16-bit WAV is supported")
        rate, channels = w.getframerate(), w.getnchannels()
        raw = w.readframes(w.getnframes())
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.float32)
    return samples, rate


def resample(samples: Pcm, source_rate: int, target_rate: int) -> Pcm:
    """Convert a block to the requested rate without touching a hardware stream."""
    if not len(samples) or source_rate == target_rate:
        return samples
    count = round(len(samples) * target_rate / source_rate)
    positions = np.arange(count, dtype=np.float64) * source_rate / target_rate
    return np.interp(positions, np.arange(len(samples)), samples).astype(np.float32)


class SoundDeviceMic:
    def __init__(self, device: int | str | None = None) -> None:
        self._device = device
        self.dropped_blocks = 0

    async def frames(self) -> AsyncIterator[tuple[Pcm, float]]:
        import sounddevice as sd

        loop = asyncio.get_running_loop()
        while True:
            queue: asyncio.Queue[tuple[Pcm, float]] = asyncio.Queue(maxsize=MIC_QUEUE_BLOCKS)
            try:
                rate = int(sd.query_devices(self._device, "input")["default_samplerate"])

                def put(
                    item: tuple[Pcm, float], target: asyncio.Queue[tuple[Pcm, float]] = queue
                ) -> None:
                    try:
                        target.put_nowait(item)
                    except asyncio.QueueFull:
                        self.dropped_blocks += 1

                def callback(
                    indata: Any, frames: int, _time: Any, status: Any, sample_rate: int = rate
                ) -> None:
                    if status:
                        loop.call_soon_threadsafe(
                            logger.warning, "microphone callback status: %s", status
                        )
                    at = time.monotonic() - frames / sample_rate
                    loop.call_soon_threadsafe(put, (indata[:, 0].copy(), at))

                with sd.InputStream(
                    samplerate=rate,
                    channels=1,
                    dtype="float32",
                    blocksize=int(rate * BLOCK_S),
                    device=self._device,
                    callback=callback,
                ):
                    while True:
                        try:
                            pcm, at = await asyncio.wait_for(queue.get(), timeout=2.0)
                        except TimeoutError:
                            raise RuntimeError(
                                "microphone stream has not delivered audio for 2 seconds"
                            ) from None
                        yield resample(pcm, rate, SAMPLE_RATE), at
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("microphone stream failed (%s); restarting", type(exc).__name__)
                await asyncio.sleep(1.0)


class SoundDeviceSpeaker:
    def __init__(self, device: int | str | None = None) -> None:
        self._device = device
        self._playing = False
        self._stopped = threading.Event()
        self.started_at: float | None = None
        """Monotonic time of the first sample of the last sound, for the log."""

    @property
    def playing(self) -> bool:
        return self._playing

    async def play(self, wav: bytes) -> bool:
        import sounddevice as sd

        samples, rate = decode_wav(wav)
        output_rate = int(sd.query_devices(self._device, "output")["default_samplerate"])
        samples = resample(samples, rate, output_rate)
        self._stopped.clear()
        self.started_at = None
        self._playing = True

        def write() -> None:
            with sd.OutputStream(
                samplerate=output_rate, channels=1, dtype="float32", device=self._device
            ) as stream:
                block = max(1, int(output_rate * BLOCK_S))
                self.started_at = time.monotonic() + float(stream.latency)
                for start in range(0, len(samples), block):
                    if self._stopped.is_set():
                        stream.abort()  # not the rest of the buffer
                        break
                    stream.write(samples[start : start + block])

        try:
            await asyncio.to_thread(write)
        finally:
            self._playing = False
        return not self._stopped.is_set()

    def stop(self) -> None:
        if self._playing:
            self._stopped.set()


def front_app() -> str:
    """The app whose window is in front, or nothing when macOS does not say. It reads only the
    names of apps, never window titles, and needs no permission. ``NSWorkspace`` would be out of
    date in a process without an event loop of its own."""
    import Quartz

    shown = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    windows = Quartz.CGWindowListCopyWindowInfo(shown, Quartz.kCGNullWindowID) or []
    # Front to back. Other layers are the menu bar, the Dock and overlays.
    names = (w.get("kCGWindowOwnerName") for w in windows if w.get("kCGWindowLayer") == 0)
    return str(next(names, None) or "")


class PynputKeys:
    def __init__(self, push_to_talk: str, confirm: str | None, only_in: Sequence[str] = ()) -> None:
        """``only_in``: the apps in which the talk key counts, see ``KeysConfig``."""
        from pynput import keyboard

        if only_in:
            import Quartz  # noqa: F401 - comes with pynput on macOS; fail now, not at a key press
        self._only_in = {name.casefold() for name in only_in}
        self._down = False

        self._ptt = _key(keyboard, push_to_talk)
        self._confirm = _key(keyboard, confirm) if confirm is not None else None
        self._held = False
        self._presses: list[float] = []
        self._lock = threading.Lock()
        self._listener = keyboard.Listener(on_press=self._on_press, on_release=self._on_release)

    def start(self) -> None:
        self._listener.start()

    def stop(self) -> None:
        self._listener.stop()

    @property
    def held(self) -> bool:
        return self._held

    def take_confirm_presses(self) -> list[float]:
        with self._lock:
            presses, self._presses = self._presses, []
        return presses

    def _on_press(self, key: Any) -> None:
        if key == self._ptt:
            if not self._down:  # macOS repeats a key that is down
                self._held = not self._only_in or front_app().casefold() in self._only_in
            self._down = True
        elif self._confirm is not None and key == self._confirm:
            with self._lock:
                self._presses.append(time.monotonic())

    def _on_release(self, key: Any) -> None:
        if key == self._ptt:
            self._down = self._held = False


def _key(keyboard: Any, name: str) -> Any:
    if len(name) == 1:
        return keyboard.KeyCode.from_char(name)
    try:
        return getattr(keyboard.Key, name)
    except AttributeError as exc:
        raise ValueError(f"unknown key name {name!r}") from exc
