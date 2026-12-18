"""Synthetic audio only: no microphone, model, or real speaker."""

import asyncio
import io
import queue
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from pedro_face.feed import Publisher, Receiver, wav_envelope

from .test_voice_loop import rig


def sample_wav() -> bytes:
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes((np.ones(4800, dtype="<i2") * 10000).tobytes())
    return data.getvalue()


@pytest.mark.asyncio
async def test_playback_unchanged_when_disabled_and_queue_stuck(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    disabled = rig(tmp_path / "a")
    disabled.loop.say("hello")
    await disabled.loop.flush_speech()
    stuck = rig(tmp_path / "b")
    publisher = Publisher.__new__(Publisher)
    publisher.queue = queue.Queue(maxsize=1)
    publisher.queue.put_nowait(("blocked", None))
    stuck.loop.face = publisher
    stuck.loop.say("hello")
    await asyncio.wait_for(stuck.loop.flush_speech(), timeout=0.5)
    assert disabled.said == stuck.said == ["hello"]
    assert publisher.queue.qsize() == 1


def test_synthetic_wav_produces_live_talking_events() -> None:
    directory = tempfile.TemporaryDirectory(prefix="pedro-face-", dir="/tmp")
    receiver = Receiver(Path(directory.name) / "face.sock")
    publisher = Publisher(str(receiver.path))
    try:
        assert wav_envelope(sample_wav())[0] > 0.5
        publisher.offer("wav", sample_wav())
        deadline = time.monotonic() + 2
        state, level = "idle", 0.0
        while time.monotonic() < deadline and state != "talking":
            time.sleep(0.01)
            state, level = receiver.poll()
        assert state == "talking"
        assert level > 0.5
        publisher.offer("stop", None)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and state != "idle":
            time.sleep(0.01)
            state, _ = receiver.poll()
        assert state == "idle"
    finally:
        receiver.close()
        directory.cleanup()


def test_moshi_opus_fixture_produces_talking() -> None:
    from .asr_fakes import ogg_pages, tone

    directory = tempfile.TemporaryDirectory(prefix="pedro-face-", dir="/tmp")
    receiver = Receiver(Path(directory.name) / "face.sock")
    publisher = Publisher(str(receiver.path))
    try:
        publisher.offer("moshi_reset", None)
        for page in ogg_pages(tone(800)):
            publisher.offer("moshi", page)
        deadline = time.monotonic() + 2
        state, level = "idle", 0.0
        while time.monotonic() < deadline and state != "talking":
            time.sleep(0.01)
            state, level = receiver.poll()
        assert state == "talking"
        assert level > 0
    finally:
        receiver.close()
        directory.cleanup()


@pytest.mark.asyncio
async def test_voice_playback_emits_synthetic_audio_level(tmp_path: Path) -> None:
    class Tts:
        async def synthesize(self, text: str) -> bytes:
            return sample_wav()

    class Speaker:
        playing = False

        async def play(self, wav: bytes) -> bool:
            self.playing = True
            await asyncio.sleep(0.2)
            self.playing = False
            return True

        def stop(self) -> None:
            self.playing = False

    directory = tempfile.TemporaryDirectory(prefix="pedro-face-", dir="/tmp")
    receiver = Receiver(Path(directory.name) / "face.sock")
    instance = rig(tmp_path)
    instance.loop.face = Publisher(str(receiver.path))
    instance.loop.tts = Tts()
    instance.loop.speaker = Speaker()
    try:
        instance.loop.say("synthetic")
        playback = asyncio.create_task(instance.loop.flush_speech())
        deadline = time.monotonic() + 2
        state, level = "idle", 0.0
        while time.monotonic() < deadline and state != "talking":
            await asyncio.sleep(0.01)
            state, level = receiver.poll()
        assert state == "talking"
        assert level > 0.5
        await playback
    finally:
        receiver.close()
        directory.cleanup()


@pytest.mark.asyncio
async def test_listening_and_checking_signals_follow_voice_loop(tmp_path: Path) -> None:
    from pedro_voice.approval import Heard

    from .voice_fakes import tone

    instance = rig(tmp_path)
    publisher = Publisher.__new__(Publisher)
    publisher.queue = queue.Queue(maxsize=16)
    instance.loop.face = publisher
    instance.keys.held_during = [(instance.clock.now, instance.clock.now + 1)]
    await instance.loop.feed(tone(0.1), instance.clock.now)
    assert publisher.queue.get_nowait() == ("listening", True)
    await instance.loop.handle_heard(
        Heard("hello", instance.clock.now, instance.clock.now + 0.1, True)
    )
    await instance.loop.tick()
    assert publisher.queue.get_nowait() == ("checking", True)
