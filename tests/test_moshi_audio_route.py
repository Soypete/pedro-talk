"""``pedro-bridge --voice-config`` plays Pedro's results on the configured output device."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pedro_bridge import __main__ as bridge_main
from pedro_voice import devices

from .worker_fakes import config

DEVICES = {None: "Default Speakers", "Desk Speakers": "Desk Speakers"}


class NoKeys:
    def __init__(self, *_: object) -> None: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...


def run_bridge(
    root: Path, monkeypatch: pytest.MonkeyPatch, *, tts_available: bool = True, **voice: str
) -> tuple[int, list[Any]]:
    """The real ``main`` up to serving, with a fake PortAudio. Returns the devices used."""
    used: list[Any] = []

    def query_devices(device: str | None, kind: str) -> dict[str, object]:
        assert kind == "output"  # the Moshi client owns the microphone
        if device not in DEVICES:
            raise ValueError(f"No output device matching {device!r}")
        return {"name": DEVICES[device], "default_samplerate": 48000.0}

    async def serve(_config: object, _stt: object, _socket: Path, result_voice: Any) -> Any:
        used.append(result_voice.speaker._device)
        return {}

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(query_devices=query_devices))
    monkeypatch.setattr(devices, "PynputKeys", NoKeys)
    monkeypatch.setattr(bridge_main, "serve", serve)
    monkeypatch.setattr(
        "pedro_voice.speech.shutil.which",
        lambda _name: "/example/llama-tts" if tts_available else None,
    )
    worker = config(root)
    (root / "worker.json").write_text(worker.model_dump_json())
    tts = {"model": str(root / "m.gguf"), "mmproj": str(root / "p.gguf")}
    path = root / "voice.json"
    path.write_text(json.dumps({"worker_config": "worker.json", "tts": tts, **voice}))
    code = bridge_main.main(
        ["--upstream", "ws://127.0.0.1:1", "--socket", str(worker.utterance_socket),
         "--stt", "lfm", "--voice-config", str(path)]
    )  # fmt: skip
    return code, used


@pytest.mark.parametrize("device", [None, "Desk Speakers"])
def test_results_play_on_the_configured_device_and_its_name_is_logged(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    device: str | None,
) -> None:
    caplog.set_level(logging.INFO)
    voice = {} if device is None else {"output_device": device}
    assert run_bridge(root, monkeypatch, **voice) == (0, [device])
    assert f"audio output: {DEVICES[device]} (48000.0 Hz)" in caplog.messages


def test_an_unknown_device_stops_the_bridge_at_start(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_bridge(root, monkeypatch, output_device="Gone") == (2, [])
    assert "No output device matching 'Gone'" in capsys.readouterr().err


def test_missing_llama_tts_stops_the_bridge_at_start(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_bridge(root, monkeypatch, tts_available=False) == (2, [])
    assert "llama-tts is not on PATH" in capsys.readouterr().err
