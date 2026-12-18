"""The one cleanup for model-written text that Pedro says."""

from __future__ import annotations

import re
import unicodedata

from .guardrails import looks_like_tool_call
from .handlers import cap_spoken
from .reasoning import visible_text

_LINK = re.compile(
    r"(?:[a-z][a-z0-9+.-]*://)?(?:www\.)?((?:[a-z0-9-]+\.)+[a-z]{2,})"
    r"(?::\d+)?(?:[/?#]\S*?(?=[.,;:!?)\"']*(?:\s|$)))?",
    re.IGNORECASE,
)


def without_links(text: str) -> str:
    """Of a link, only the site's name is left."""
    return _LINK.sub(r"\1", text)


def spoken_answer(content: str) -> str:
    """Model text made safe to speak: reasoning removed (``visible_text``), control
    characters dropped, whitespace collapsed, and no tool-call-shaped text.
    Capped like every spoken result. Empty: there is nothing to say."""
    clean = visible_text(content)
    if looks_like_tool_call(clean):
        return ""
    clean = "".join(
        " " if c.isspace() else c for c in clean if c.isspace() or unicodedata.category(c)[0] != "C"
    )
    return cap_spoken(" ".join(clean.split()))
