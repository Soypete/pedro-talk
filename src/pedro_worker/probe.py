"""One live request with Pedro's real tools, reported as shapes and lengths only.

Answers the TOOLS-PLAN 3a unknowns per endpoint: does the server return native
``tool_calls``, are ``arguments`` a string or an object, and which reasoning
field (if any) carries the thinking. No content or reasoning text is reported.
"""

from __future__ import annotations

from typing import Any

import httpx
from haikeilabs.agentware.reasoning.adapter import KNOWN_REASONING_FIELDS, split_thinking_tags

from .catalog import ProposalError, parse_tool_calls
from .config import ModelConfig
from .model import OpenAICompatibleModel
from .reasoning import ReasoningError, examine


async def probe(
    config: ModelConfig, utterance: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """Send Pedro's request once. Raises ``ModelError`` when there is no chat answer."""
    model = OpenAICompatibleModel(config, transport=transport)
    try:
        message = await model.propose(utterance)
    finally:
        await model.aclose()
    return describe(message, config.model)


def describe(message: dict[str, Any], model: str = "") -> dict[str, Any]:
    calls = message.get("tool_calls")
    calls = calls if isinstance(calls, list) else []
    functions: list[dict[str, Any]] = [
        f for c in calls if isinstance(c, dict) and isinstance(f := c.get("function"), dict)
    ]
    content = message.get("content")
    return {
        "tool_calls": len(calls),
        "tool_names": [f.get("name") for f in functions],
        "arguments_type": _arguments_type(functions),
        "reasoning_fields": {
            name: len(value)
            for name in KNOWN_REASONING_FIELDS
            if isinstance(value := message.get(name), str) and value
        },
        "thinking_tags_in_content": isinstance(content, str)
        and bool(split_thinking_tags(content, implicit_open=True)[1]),
        "content_chars": len(content) if isinstance(content, str) else 0,
        "pedro_verdict": _verdict(message, model),
    }


def _arguments_type(functions: list[dict[str, Any]]) -> str | None:
    kinds = sorted({_kind(f.get("arguments")) for f in functions})
    return None if not kinds else "/".join(kinds)


def _kind(value: Any) -> str:
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _verdict(message: dict[str, Any], model: str) -> str:
    """What the worker would do with this message, before Kei."""
    try:
        examine(message, model)
    except ReasoningError:
        return "refused: malformed_reasoning"
    try:
        proposal = parse_tool_calls(message.get("tool_calls"))
    except ProposalError as exc:
        return f"refused: {exc.reason}"
    return "no tool call" if proposal is None else f"proposal: {proposal.operation}"
