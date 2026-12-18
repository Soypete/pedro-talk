"""Agentware guardrails in Pedro's tool loop (Step 14). Model-agnostic.

The guardrails *correct the model*; they never decide what is allowed. Each tool
call is decided afterwards in worker code: the closed catalog and its schemas
(agent and action enums for ``delegate_task``), no hand-off after a tool result,
Kei through the Agentware ``PolicyEvaluator``, and the owner's confirmation for
writes. Nothing matches the owner's words (round 5).

From ``haikeilabs.agentware.middleware.guardrails`` (0.20.0, read from the
installed source):

* ``ResponseValidator.validate_tool_calls``: a call to a tool not in the catalog
  gets Agentware's ``unknown_tool_nudge``; the loop asks again, which spends one
  of its steps.
* ``ResponseValidator.validate_text_response``: used **only** when the reply text
  looks like a tool call (JSON with ``"name"``/``"tool"``, ``name[ARGS]{...}``,
  ``<function=...>``). Its rescue turns it into real tool calls, which go through
  the same catalog and checks; when the rescue fails, its ``retry_nudge``. Plain
  text is the final answer and is never retried (the validator would always ask
  for a retry).
* ``ErrorTracker``: each nudge is recorded per session and tool, without
  arguments. At ``max_errors`` in the window there are no more nudges; the reply
  goes on and the catalog refuses it (the owner hears the fixed "couldn't" text).
* ``StepEnforcer`` (:func:`step_enforcer`): writes run only after read-back and
  the owner's confirmation; ``delegate_task`` only after its hand-off check.

Why the loop is not ``run_inference()`` (``middleware/inference.py``): it never
executes a tool (it returns the first valid reply), its backend call
``client.complete(messages, tools=...)`` sends no sampling, with a validator every
plain-text reply is retried until ``RetriesExhaustedError``, and its error tracker
records a validation failure under tool ``""`` and resets on every success, so
per-tool thresholds never build up.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from haikeilabs.agentware.middleware.guardrails import (
    ErrorTracker,
    Nudge,
    ResponseValidator,
    StepEnforcer,
    ToolCall,
)
from haikeilabs.agentware.middleware.guardrails.error_tracker import ErrorCategory

from .catalog import DELEGATE_TASK, WRITE_OPERATIONS
from .reasoning import visible_text

STEP_READ_BACK = "read_back"
STEP_CONFIRMED = "owner_confirmed"
STEP_HANDOFF_CHECKED = "handoff_checked"


def step_enforcer() -> StepEnforcer:
    """Owner-state writes need read-back and confirmation; a hand-off needs its check."""
    steps = StepEnforcer()
    for operation in WRITE_OPERATIONS - {DELEGATE_TASK}:
        steps.add_step(operation, [STEP_READ_BACK, STEP_CONFIRMED])
    steps.add_step(DELEGATE_TASK, [STEP_HANDOFF_CHECKED])
    return steps


_LOOKS_LIKE_A_CALL = re.compile(
    r"\{[^{}]*\"(name|tool)\"\s*:|\w+\[ARGS\]\{|<function=|<tool_call>", re.IGNORECASE
)


def looks_like_tool_call(text: str) -> bool:
    """The reply text is shaped like a tool call, not like an answer."""
    return bool(_LOOKS_LIKE_A_CALL.search(text))


def echoes_transcript(text: str, utterance: str) -> bool:
    """The call-shaped part of ``text`` was copied from the transcript (an injected
    tool call read back as text). Compared without whitespace, quotes or case, on
    the first 40 characters from where the call shape starts."""
    match = _LOOKS_LIKE_A_CALL.search(text)
    if match is None or not utterance:
        return False

    def squash(value: str) -> str:
        return "".join(c for c in value.lower() if not c.isspace() and c not in "\"'`")

    head = squash(text[match.start() :])[:40]
    return bool(head) and head in squash(utterance)


@dataclass(frozen=True)
class Verdict:
    """What the guard made of one model reply.

    ``message`` is the reply to use (a rescued one has real ``tool_calls``). With a
    ``nudge``, the loop sends it and asks again, which spends one of its steps;
    ``blocked`` means the error threshold is reached, so the reply goes on as it is
    and the catalog refuses it.
    """

    message: dict[str, Any]
    nudge: Nudge | None = None
    blocked: bool = False
    rescued: bool = False


class ModelGuard:
    """Agentware guardrails for one worker, checked on every reply of the tool loop."""

    def __init__(
        self, tool_names: list[str], *, max_errors: int = 3, window_minutes: int = 5
    ) -> None:
        self._validator = ResponseValidator(tool_names)
        self._errors = ErrorTracker(
            max_errors_per_tool=max_errors, window_duration_minutes=window_minutes
        )
        self._window = timedelta(minutes=window_minutes)

    def check(self, message: dict[str, Any], session_id: str = "", utterance: str = "") -> Verdict:
        raw = message.get("tool_calls")
        if isinstance(raw, list) and raw:
            calls = [_guardrail_call(c) for c in raw]
            result = self._validator.validate_tool_calls(calls)
            if not result.needs_retry or result.nudge is None:
                return Verdict(message)
            unknown = next(c.tool for c in calls if c.tool not in self._validator.tool_names)
            return self._retry(message, session_id, unknown, result.nudge)
        text = visible_text(_text(message))  # a call inside the reasoning is not a call
        if not looks_like_tool_call(text):
            return Verdict(message)  # a plain answer is valid for Pedro: the final answer
        if echoes_transcript(text, utterance):
            return Verdict(message)  # copied from what was heard: content, never a call
        result = self._validator.validate_text_response(text)
        if not result.needs_retry:
            return Verdict(_with_tool_calls(message, result.tool_calls), rescued=True)
        assert result.nudge is not None
        return self._retry(message, session_id, "(text)", result.nudge)

    def _retry(self, message: dict[str, Any], session_id: str, tool: str, nudge: Nudge) -> Verdict:
        key = f"{session_id}/{tool}"
        if self._blocked(key, tool):
            return Verdict(message, blocked=True)
        # Recorded without arguments: the tracker keeps what it is given in memory.
        self._errors.record_error(
            key, tool, {}, Exception(nudge.kind.value), ErrorCategory.INVALID_ARGS
        )
        return Verdict(message, nudge=nudge)

    def _blocked(self, key: str, tool: str) -> bool:
        if not self._errors.should_block_tool(key, tool):
            return False
        # The tracker prunes only past its threshold, so a key at exactly the
        # threshold never ages out. Forget it once its newest error left the window.
        recent = self._errors.get_recent_errors(key)
        if recent and datetime.now() - max(e.timestamp for e in recent) > self._window:
            self._errors.reset_session(key)
            return False
        return True


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else ""


def _guardrail_call(raw: Any) -> ToolCall:
    function = raw.get("function") if isinstance(raw, dict) else None
    name = function.get("name") if isinstance(function, dict) else None
    return ToolCall(tool=name if isinstance(name, str) else "")


def _with_tool_calls(message: dict[str, Any], calls: list[ToolCall]) -> dict[str, Any]:
    """The rescued calls in the OpenAI shape, for the same catalog validation."""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"rescued-{i}",
                "type": "function",
                "function": {"name": c.tool, "arguments": json.dumps(c.args)},
            }
            for i, c in enumerate(calls)
        ],
        **{k: v for k, v in message.items() if k.startswith("reasoning")},
    }
