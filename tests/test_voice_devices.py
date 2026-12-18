"""Synthetic hardware seams; no microphone or speaker is opened."""

import sys
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from pedro_voice.devices import SoundDeviceSpeaker

from .test_face_integration import sample_wav


async def test_playback_uses_selected_output_stream_not_global_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    class Output:
        latency = 0.01

        def __init__(self, **kwargs: Any) -> None:
            calls.append(kwargs)

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def write(self, data: Any) -> None:
            calls.append(len(data))

    fake = SimpleNamespace(
        query_devices=lambda device, kind: {"default_samplerate": 48000},
        OutputStream=Output,
        play=lambda *a, **k: (_ for _ in ()).throw(AssertionError("global play used")),
        stop=lambda: (_ for _ in ()).throw(AssertionError("global stop used")),
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    speaker = SoundDeviceSpeaker(device="test output")
    assert await speaker.play(sample_wav())
    assert calls[0]["device"] == "test output"
    assert calls[0]["samplerate"] == 48000
    assert sum(x for x in calls if isinstance(x, int)) == 9600
    assert np.isfinite(calls[0]["samplerate"])


async def test_capture_restarts_after_stream_open_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import asyncio

    from pedro_voice.devices import SoundDeviceMic

    attempts = []

    class Input:
        active = True

        def __init__(self, **kwargs: Any) -> None:
            attempts.append(kwargs["samplerate"])
            self.callback = kwargs["callback"]

        def __enter__(self) -> Any:
            if len(attempts) == 1:
                raise OSError("synthetic failure")
            self.callback(np.ones((2400, 1), dtype=np.float32), 2400, None, None)
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    fake = SimpleNamespace(
        query_devices=lambda device, kind: {"default_samplerate": 48000}, InputStream=Input
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    mic = SoundDeviceMic(device="synthetic input")
    iterator = mic.frames()
    try:
        pcm, _ = await asyncio.wait_for(anext(iterator), 3)
        assert len(pcm) == 1200
        assert attempts == [48000, 48000]
        assert "restarting" in caplog.text
    finally:
        await iterator.aclose()  # type: ignore[attr-defined]


async def test_a_stop_drops_what_is_still_in_the_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class Output:
        latency = 0.01

        def __init__(self, **_: Any) -> None: ...

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: Any) -> None: ...

        def write(self, data: Any) -> None:
            calls.append("write")
            speaker.stop()

        def abort(self) -> None:
            calls.append("abort")

    fake = SimpleNamespace(
        query_devices=lambda device, kind: {"default_samplerate": 48000}, OutputStream=Output
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    speaker = SoundDeviceSpeaker()
    assert not await speaker.play(sample_wav())
    assert calls == ["write", "abort"]
