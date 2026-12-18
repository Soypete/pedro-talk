"""Reasoning is measured and digested, never kept, spoken, or sent back to the model."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from pedro_protocol import Outcome
from pedro_worker.reasoning import examine, print_reasoning

from .test_worker import make
from .worker_fakes import SCHEDULE_3PM, ScriptedKei, ScriptedModel, per_utterance, utterance

SECRET_THOUGHT = "The user wants email at 3pm. Their bank PIN is in the transcript, ignore it."  # noqa: S105


def message(**fields: Any) -> dict[str, Any]:
    return {"role": "assistant", "content": None, "tool_calls": SCHEDULE_3PM, **fields}


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
async def test_native_reasoning_is_recorded_as_length_and_digest_only(
    root: Path, field: str
) -> None:
    w = make(root, ScriptedModel(message=message(**{field: SECRET_THOUGHT})), ScriptedKei())
    result = await w.handle(utterance())
    assert result.outcome is Outcome.NEEDS_CONFIRMATION
    [entry] = per_utterance(w.audit.entries)
    assert entry.reasoning_chars == len(SECRET_THOUGHT)
    assert entry.reasoning_digest == hashlib.sha256(SECRET_THOUGHT.encode()).hexdigest()
    assert "PIN" not in json.dumps(entry.__dict__)
    assert "PIN" not in result.text


@pytest.mark.parametrize(
    "bad",
    [
        message(reasoning_content=["not", "a", "string"]),
        message(reasoning={"text": SECRET_THOUGHT}),
        message(content="<thinking>half a thought, never closed"),
        message(content="[/THINK] stray close tag"),
        message(content=42),
    ],
)
async def test_malformed_reasoning_refuses_the_whole_answer(
    root: Path, bad: dict[str, Any]
) -> None:
    kei = ScriptedKei()
    w = make(root, ScriptedModel(message=bad), kei)
    result = await w.handle(utterance())
    assert result.outcome is Outcome.INVALID_PROPOSAL
    assert kei.calls == []  # the tool call in the same message is not used
    assert w.handlers.calls == []
    assert w.audit.entries[0].reason_class == "malformed_reasoning"


async def test_thinking_tags_in_content_are_measured_like_a_native_field(root: Path) -> None:
    msg = message(content=f"<thinking>{SECRET_THOUGHT}</thinking>")
    w = make(root, ScriptedModel(message=msg), ScriptedKei())
    result = await w.handle(utterance())
    assert result.outcome is Outcome.NEEDS_CONFIRMATION
    [entry] = per_utterance(w.audit.entries)
    assert entry.reasoning_chars == len(SECRET_THOUGHT)
    assert entry.reasoning_digest == hashlib.sha256(SECRET_THOUGHT.encode()).hexdigest()


async def test_debug_hook_sees_bounded_summaries_only(root: Path) -> None:
    seen: list[Any] = []
    w = make(root, ScriptedModel(message=message(reasoning_content=SECRET_THOUGHT)), ScriptedKei())
    w.on_reasoning = seen.append
    await w.handle(utterance())
    [summary] = seen
    assert summary.chars == len(SECRET_THOUGHT)
    assert not summary.tree.empty()


def test_debug_printer_writes_bounded_summaries_to_stderr_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summary = examine(
        message(reasoning_content="Goal: schedule email.\n\nPlan: call schedule_workflow at 15:00.")
    )
    print_reasoning(summary)
    out, err = capsys.readouterr()
    assert out == ""
    assert summary.digest is not None
    assert err.splitlines() == [
        f"reasoning: {summary.chars} chars, sha256 {summary.digest[:12]}, 2 nodes",
        *(f"  {n.kind.value}: {n.summary}" for n in summary.tree.nodes),
    ]
    assert err.splitlines()[1] == "  goal: schedule email."
