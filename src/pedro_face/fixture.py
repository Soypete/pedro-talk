"""Validate a bounded synthetic animation timeline."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

STATES = frozenset({"idle", "listening", "checking", "talking", "confused", "broken"})


@dataclass(frozen=True, slots=True)
class Frame:
    at_ms: int
    state: str
    level: float


def load_fixture(path: Path) -> tuple[Frame, ...]:
    if path.stat().st_size > 65536:
        raise ValueError("fixture exceeds 65536 bytes")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not 2 <= len(data) <= 1000:
        raise ValueError("fixture must contain 2 to 1000 frames")
    frames: list[Frame] = []
    for item in data:
        if not isinstance(item, dict) or set(item) != {"at_ms", "state", "level"}:
            raise ValueError("invalid frame fields")
        at, state, level = item["at_ms"], item["state"], item["level"]
        if type(at) is not int or not 0 <= at <= 600000:
            raise ValueError("invalid frame time")
        if not isinstance(state, str) or state not in STATES:
            raise ValueError("invalid state")
        if type(level) not in (int, float) or not math.isfinite(level) or not 0 <= level <= 1:
            raise ValueError("invalid level")
        if state != "talking" and level != 0:
            raise ValueError("level requires talking")
        if (not frames and at != 0) or (frames and at <= frames[-1].at_ms):
            raise ValueError("frame times must start at zero and increase")
        frames.append(Frame(at, state, float(level)))
    return tuple(frames)


def frame_at(frames: tuple[Frame, ...], elapsed_ms: int) -> Frame:
    """Loop the timeline; the last frame lasts one second."""
    position = max(0, elapsed_ms) % (frames[-1].at_ms + 1000)
    return next(frame for frame in reversed(frames) if frame.at_ms <= position)
