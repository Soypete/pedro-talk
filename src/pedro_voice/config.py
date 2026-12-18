"""Voice configuration: a JSON file the owner writes. No secrets in it.

It points at the worker's own config file, so the voice process and the
worker always agree on the sockets, the store and the brain. The brain is
chosen by which worker config the worker was started with (Qwen on pedrogpt,
or GLM on the Sparks); this file never names a model endpoint.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from pedro_bridge.vad import VadConfig

from .approval import MAX_WINDOW_S, MIN_WINDOW_S

MAX_CONFIG_BYTES = 16 * 1024


class ConfigError(ValueError):
    pass


class FrontEnd(StrEnum):
    LFM3 = "lfm3"
    """Default: LFM3-Audio for speech-to-text and text-to-speech, push-to-talk approval."""
    MOSHI = "moshi"
    """Optional full duplex. Not built in Step 09; the seam is here (see ``__main__``)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SttConfig(_Strict):
    """LFM3-Audio on ``llama serve``, loopback only (Step 04a's client checks it)."""

    url: str = "http://127.0.0.1:8080"
    model: Annotated[str, Field(min_length=1, max_length=128)] = "lfm3-audio-2b"
    timeout_s: Annotated[float, Field(gt=0, le=60)] = 10.0


def _gguf(value: Path) -> Path:
    value = value.expanduser()
    if not value.is_absolute() or value.suffix != ".gguf":
        raise ValueError("must be an absolute path to a .gguf file")
    return value


class TtsConfig(_Strict):
    """LFM3-Audio through ``llama-tts`` from the same llama.cpp build (Pedro Agent Step 01)."""

    binary: Path = Path("llama-tts")
    """An absolute path, or a bare name looked up on ``PATH`` at start."""
    model: Path
    mmproj: Path
    voice: Literal["male", "female"] = "male"
    timeout_s: Annotated[float, Field(gt=0, le=120)] = 60.0

    @field_validator("model", "mmproj", mode="after")
    @classmethod
    def _check_gguf(cls, value: Path) -> Path:
        return _gguf(value)

    @field_validator("binary", mode="after")
    @classmethod
    def _check_binary(cls, value: Path) -> Path:
        value = value.expanduser()
        if not value.is_absolute() and len(value.parts) != 1:
            raise ValueError("binary is an absolute path or a bare command name")
        return value


_KEY_NAMES = {"alt": "Option", "cmd": "Command", "ctrl": "Control", "shift": "Shift"}
_SIDES = {"l": "left ", "r": "right "}


def key_name(key: str) -> str:
    """What a person calls it, to be said aloud."""
    if key == "space":
        return "the space bar"
    base, _, side = key.partition("_")
    if base in _KEY_NAMES and side in ("", *_SIDES):
        return f"the {_SIDES.get(side, '')}{_KEY_NAMES[base]} key"
    if len(key) == 1 or re.fullmatch(r"f\d+", key):
        return f"the {key.upper()} key"
    return f"the {key.replace('_', ' ')} key"


class KeysConfig(_Strict):
    """Key names as pynput spells them (``alt_r``, ``f13``) or one character."""

    push_to_talk: Annotated[str, Field(pattern=r"^[a-z0-9_]{1,16}$")] = "alt_r"
    confirm: Annotated[str, Field(pattern=r"^[a-z0-9_]{1,16}$")] | None = None
    """Off by default: a global key listener sees this key in every app."""
    only_in: tuple[Annotated[str, Field(min_length=1, max_length=64)], ...] = ()
    """macOS: the talk key counts only while one of these apps is in front, by the name of the app
    (``Ghostty``; Pedro's face is ``python3``). Empty: in every app."""


class TimingConfig(_Strict):
    approval_window_s: Annotated[float, Field(ge=MIN_WINDOW_S, le=MAX_WINDOW_S)] = 10.0
    ack_after_s: Annotated[float, Field(gt=0, le=60)] = 1.5
    """No answer by then: say one short waiting phrase. Must be less than ``slow_after_s``."""
    slow_after_s: Annotated[float, Field(gt=0, le=60)] = 6.0
    """No answer from the brain by then: say "still working on it"."""
    still_every_s: Annotated[float, Field(ge=5, le=60)] = 20.0
    """After that, how often a long run gets another "still on it" phrase."""
    give_up_s: Annotated[float, Field(gt=0, le=180)] = 100.0
    """No answer by then: say so and do nothing. Must exceed the worker's model timeout and
    the assistant's 90 s deadline, so the worker always answers first."""
    pause_wait_max_s: Annotated[float, Field(gt=0, le=30)] = 10.0
    """Longest Pedro waits for the owner to stop talking before speaking a result."""

    @model_validator(mode="after")
    def _order(self) -> TimingConfig:
        if self.ack_after_s >= self.slow_after_s:
            raise ValueError("ack_after_s must be less than slow_after_s")
        if self.give_up_s <= self.slow_after_s:
            raise ValueError("give_up_s must be greater than slow_after_s")
        return self


class VadSettings(_Strict):
    threshold_dbfs: Annotated[float, Field(ge=-100, le=0)] = -45.0
    silence_gap_ms: Annotated[int, Field(ge=100, le=5000)] = 700

    def to_vad(self) -> VadConfig:
        return VadConfig(threshold_dbfs=self.threshold_dbfs, silence_gap_ms=self.silence_gap_ms)


class VoiceConfig(_Strict):
    input_device: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    output_device: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    worker_config: Path
    front_end: FrontEnd = FrontEnd.LFM3
    stt: SttConfig = SttConfig()
    tts: TtsConfig | None = None
    """Required to run live; ``--check`` works without it."""
    keys: KeysConfig = KeysConfig()
    timing: TimingConfig = TimingConfig()
    vad: VadSettings = VadSettings()
    requests_need_push_to_talk: bool = True
    """Only speech with the talk key held makes a request, so a TV or a guest cannot.
    False: open-mic speech makes requests too. An approval always needs the key."""

    @field_validator("worker_config", mode="after")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return value.expanduser()

    @classmethod
    def load(cls, path: Path) -> VoiceConfig:
        raw = path.read_bytes()
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigError("config file larger than 16 KiB")
        try:
            config = cls.model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ConfigError(f"invalid config: {_summary(exc)}") from exc
        if not config.worker_config.is_absolute():
            config = config.model_copy(
                update={"worker_config": (path.parent / config.worker_config).resolve()}
            )
        return config


def _summary(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first["loc"])
        return f"{loc}: {first['msg']}" if loc else first["msg"]
    return type(exc).__name__
