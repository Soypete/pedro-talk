"""Save a post that the assistant drafted. Nothing here publishes it."""

from __future__ import annotations

import os
import unicodedata
from datetime import datetime
from pathlib import Path

from pedro_agents.contract import Draft
from pedro_protocol.ipc import ensure_private_dir

PLATFORMS = {"linkedin": "LinkedIn", "bluesky": "Bluesky"}
LIMITS = {"linkedin": 3000, "bluesky": 300}
_JOINER = "‍"


class DraftTooLong(ValueError):
    pass


def length(draft: Draft) -> int:
    """As the platform counts: code points for LinkedIn, visible characters for Bluesky."""
    return _visible_characters(draft.text) if draft.platform == "bluesky" else len(draft.text)


def _visible_characters(text: str) -> int:
    """Combining marks, skin tones, joined emoji and the second half of a flag count with
    the character before them."""
    count, joined, flag = 0, False, False
    for ch in text:
        if ch == _JOINER:
            joined = True
            continue
        half_flag = "\U0001f1e6" <= ch <= "\U0001f1ff"
        part = (
            unicodedata.category(ch)[0] == "M"
            or "\U0001f3fb" <= ch <= "\U0001f3ff"
            or (joined and unicodedata.category(ch) == "So")
            or (half_flag and flag)
        )
        flag = half_flag and not flag
        joined = False
        count += not part
    return count


def save(draft: Draft, directory: Path, correlation_id: str, now: datetime) -> Path:
    """Write the draft to a new ``0600`` file. Raises ``DraftTooLong`` or ``OSError``."""
    if length(draft) > LIMITS[draft.platform]:
        raise DraftTooLong
    ensure_private_dir(directory)
    path = directory / f"{now:%Y-%m-%d}-{correlation_id}.{draft.platform}.txt"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with open(os.open(path, flags, 0o600), "w", encoding="utf-8") as out:
        out.write(draft.text + "\n")
    return path
