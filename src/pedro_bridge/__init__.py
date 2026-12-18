"""pedro-bridge: a pass-through proxy between a Moshi client and moshi-backend.

It forwards every message unchanged, copies the user's audio to a
speech-to-text engine, and writes each finished phrase as a ``UserUtterance``
line on an owner-only Unix socket. It forwards first and copies second: a
copy that cannot be queued is dropped and counted, never waited for.
"""

from .asr import AsrClient, AsrEndpoint, AsrError, AsrFailure
from .config import BridgeConfig, ConfigError, Upstream
from .counters import Counters
from .proxy import UPSTREAM_ENDED, UPSTREAM_UNAVAILABLE, Bridge
from .stt import (
    AudioChunk,
    FixtureLine,
    FixtureScript,
    LfmStt,
    LfmSttFactory,
    NoStt,
    Stt,
    SttDecodeError,
    SttFactory,
    Transcript,
)
from .vad import EnergyVad, Segment, VadConfig

__all__ = [
    "UPSTREAM_ENDED",
    "UPSTREAM_UNAVAILABLE",
    "AsrClient",
    "AsrEndpoint",
    "AsrError",
    "AsrFailure",
    "AudioChunk",
    "Bridge",
    "BridgeConfig",
    "ConfigError",
    "Counters",
    "EnergyVad",
    "FixtureLine",
    "FixtureScript",
    "LfmStt",
    "LfmSttFactory",
    "NoStt",
    "Segment",
    "Stt",
    "SttDecodeError",
    "SttFactory",
    "Transcript",
    "Upstream",
    "VadConfig",
]
