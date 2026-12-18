"""Reasoning discipline: validate it, measure it, digest it, drop it.

Agentware's ``ReasoningAdapter`` checks the assistant message and fails
closed on a malformed reasoning field or unbalanced thinking tags. Pedro keeps
only the reasoning's length and SHA-256 digest for the audit. The text is
never spoken, never logged, and never put back into a prompt.
"""

from __future__ import annotations

import hashlib
import sys
from dataclasses import dataclass
from typing import Any

from haikeilabs.agentware.reasoning import (
    REASONING_TAG_PAIRS,
    ContextTree,
    ReasoningAdapter,
    ReasoningError,
    ReasoningOptions,
    UnbalancedThinkingError,
)
from haikeilabs.agentware.reasoning.adapter import KNOWN_REASONING_FIELDS, split_thinking_tags

__all__ = [
    "ReasoningError",
    "ReasoningSummary",
    "UnbalancedThinkingError",
    "examine",
    "print_reasoning",
    "reasoning_text",
    "split_reasoning",
    "visible_text",
]

_ADAPTER = ReasoningAdapter(ReasoningOptions(implicit_open=True))


@dataclass(frozen=True)
class ReasoningSummary:
    chars: int
    digest: str | None
    """SHA-256 hex of the reasoning text; ``None`` when there was none."""
    tree: ContextTree
    """Agentware's bounded node summaries, for ``--debug-reasoning`` only."""


def split_reasoning(content: str) -> tuple[str, str]:
    """``(visible text, reasoning)`` of one reply. Raises ``UnbalancedThinkingError``.

    ``implicit_open``: one closing think tag with no opening one ends the reasoning
    (qwen3.8-27b with thinking off: answer, stray close, answer again). A second stray
    close, or an opening tag that never closes, is an error.
    """
    clean, reasoning, error = split_thinking_tags(content, implicit_open=True)
    if error is not None:
        raise error
    # Agentware 0.20.0 misses a stray close that comes before a balanced block, and
    # returns the reasoning and the tag as clean text.
    if any(close.lower() in clean.lower() for _, close in REASONING_TAG_PAIRS):
        raise UnbalancedThinkingError
    return clean, reasoning


def visible_text(content: str) -> str:
    """What may be spoken or read as a tool call; nothing when the tags are unbalanced."""
    try:
        return split_reasoning(content)[0]
    except UnbalancedThinkingError:
        return ""


def examine(message: dict[str, Any], model: str = "") -> ReasoningSummary:
    """Validate ``message`` and summarise its reasoning. Raises ``ReasoningError``."""
    _, tree = _ADAPTER.parse(message, model, "openai-compatible")
    if isinstance(content := message.get("content"), str):
        split_reasoning(content)
    text = _reasoning_text(message)
    if not text:
        return ReasoningSummary(0, None, tree)
    return ReasoningSummary(len(text), hashlib.sha256(text.encode()).hexdigest(), tree)


def _reasoning_text(message: dict[str, Any]) -> str:
    """The same text the adapter found: a native field first, else thinking tags.

    Only called after ``parse`` succeeded, so the shapes are already checked.
    """
    for name in KNOWN_REASONING_FIELDS:
        value = message.get(name)
        if isinstance(value, str) and value:
            return value
    content = message.get("content")
    if isinstance(content, str):
        return split_reasoning(content)[1]
    return ""


def print_reasoning(summary: ReasoningSummary) -> None:
    """``--debug-reasoning``: Agentware's bounded node summaries, to stderr only.

    For the livestream. Never the raw text, never stdout, never the audit file.
    """
    nodes = summary.tree.nodes
    digest = (summary.digest or "")[:12]
    lines = [f"reasoning: {summary.chars} chars, sha256 {digest}, {len(nodes)} nodes"]
    lines += [f"  {node.kind.value}: {node.summary}" for node in nodes]
    print("\n".join(lines), file=sys.stderr, flush=True)


def reasoning_text(message: dict[str, Any]) -> str:
    """The reasoning text of ``message``, for the development transcript only."""
    return _reasoning_text(message)
