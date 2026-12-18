"""function.arguments arrives as a JSON string (OpenAI, Qwen) or a parsed object (GLM)."""

from __future__ import annotations

from typing import Any

import pytest

from pedro_worker.catalog import MAX_ARGUMENTS_BYTES, ProposalError, parse_tool_calls


def raw_call(name: str, arguments: Any) -> list[dict[str, Any]]:
    """Arguments exactly as the server sent them: no json.dumps here."""
    return [{"id": "c1", "type": "function", "function": {"name": name, "arguments": arguments}}]


SCHEDULE = {"operation": "read_email_summary", "daily_at": "15:00"}


@pytest.mark.parametrize(
    "arguments", ['{"operation":"read_email_summary","daily_at":"15:00"}', SCHEDULE]
)
def test_a_string_and_an_object_give_the_same_proposal(arguments: Any) -> None:
    proposal = parse_tool_calls(raw_call("schedule_workflow", arguments))
    assert proposal is not None
    assert proposal.args_dict() == SCHEDULE


def test_an_object_obeys_the_same_byte_cap_as_a_string() -> None:
    padded = {
        "operation": "read_email_summary",
        "daily_at": "15:00",
        "x": "a" * MAX_ARGUMENTS_BYTES,
    }
    with pytest.raises(ProposalError, match="malformed_arguments"):
        parse_tool_calls(raw_call("schedule_workflow", padded))


@pytest.mark.parametrize("arguments", [None, 7, True, ["a"], b"{}", 1.5])
def test_anything_but_a_string_or_an_object_is_refused(arguments: Any) -> None:
    with pytest.raises(ProposalError, match="malformed_arguments"):
        parse_tool_calls(raw_call("list_workflows", arguments))


def test_an_object_with_extra_keys_is_still_refused() -> None:
    with pytest.raises(ProposalError, match="invalid_arguments"):
        parse_tool_calls(raw_call("list_workflows", {"user_id": "someone-else"}))
