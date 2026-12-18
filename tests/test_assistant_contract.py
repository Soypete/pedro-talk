"""The sandbox contract: the worker's request to run-task, and run-task's result.

``fixtures/assistant/`` is shared with the Go ``run-task``: the same good lines must
decode there and the same bad lines must be refused with the same error code.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pedro_agents.contract import (
    MAX_LINE_BYTES,
    AssistantRequest,
    AssistantResult,
    ContractError,
    decode_request,
    decode_result,
    encode_request,
    encode_result,
)
from pedro_protocol import MAX_RESULT_TEXT_BYTES
from pedro_worker.catalog import WRITE_OPERATIONS, validate_arguments

FIXTURES = Path(__file__).parent.parent / "fixtures" / "assistant"


def good(kind: str) -> list[bytes]:
    return (FIXTURES / f"{kind}.good.jsonl").read_bytes().splitlines(keepends=True)


def bad(kind: str) -> list[Any]:
    lines = (FIXTURES / f"{kind}.bad.jsonl").read_text().splitlines()
    return [pytest.param(case, id=case["name"]) for case in map(json.loads, lines)]


def correlation_id(line: bytes) -> str:
    value = json.loads(line)["correlation_id"]
    assert isinstance(value, str)
    return value


def result_line(**overrides: object) -> bytes:
    return json.dumps({**json.loads(good("result")[0]), **overrides}).encode()


@pytest.mark.parametrize("line", good("request"))
def test_good_requests_decode_and_round_trip(line: bytes) -> None:
    request = decode_request(line)
    assert isinstance(request, AssistantRequest)
    assert encode_request(request) == line  # the worker writes exactly these bytes
    assert decode_request(line.removesuffix(b"\n")) == request


@pytest.mark.parametrize("line", good("result"))
def test_good_results_decode_and_round_trip(line: bytes) -> None:
    result = decode_result(line, correlation_id(line))
    assert isinstance(result, AssistantResult)
    assert decode_result(encode_result(result), result.correlation_id) == result


@pytest.mark.parametrize("case", bad("request"))
def test_bad_requests_are_refused(case: dict[str, str]) -> None:
    with pytest.raises(ContractError) as refused:
        decode_request(case["line"].encode())
    assert refused.value.code == case["error"]


@pytest.mark.parametrize("case", bad("result"))
def test_bad_results_are_refused(case: dict[str, str]) -> None:
    with pytest.raises(ContractError) as refused:
        decode_result(case["line"].encode(), "0123456789abcdef")
    assert refused.value.code == case["error"]


def test_a_result_for_another_request_is_refused() -> None:
    with pytest.raises(ContractError) as refused:
        decode_result(good("result")[0], "fedcba9876543210")
    assert refused.value.code == "wrong_correlation_id"


def test_lines_that_a_text_fixture_cannot_hold_are_refused() -> None:
    first = good("result")[0]
    for line, code in (
        (first.replace(b"recording", b"\xff"), "not_json"),
        (b"[" * 10_000, "not_json"),
        (result_line(reason=float("nan")), "not_json"),
        (b" " * (MAX_LINE_BYTES + 1), "line_too_long"),
    ):
        with pytest.raises(ContractError) as refused:
            decode_result(line, "0123456789abcdef")
        assert refused.value.code == code


def test_an_error_never_repeats_the_content() -> None:
    with pytest.raises(ContractError) as refused:
        decode_result(result_line(say="secret\nsecret"), "0123456789abcdef")
    shown = refused.value
    assert "secret" not in f"{shown!s}{shown!r}"
    assert shown.__cause__ is None
    assert shown.__context__ is None
    request = decode_request(good("request")[0])
    with pytest.raises(ValidationError) as invalid:
        AssistantRequest(
            correlation_id=request.correlation_id, task="secret\n", context=request.context
        )
    assert "secret" not in str(invalid.value)


def test_every_proposal_is_one_the_worker_catalog_accepts() -> None:
    """The worker checks a proposal against its catalog again; the two must not drift."""
    seen = set()
    for line in good("result"):
        proposal = decode_result(line, correlation_id(line)).proposal
        if proposal is None:
            continue
        arguments = proposal.arguments.model_dump(exclude_none=True)
        assert validate_arguments(proposal.operation, arguments).operation == proposal.operation
        seen.add(proposal.operation)
    assert seen == WRITE_OPERATIONS - {"delegate_task"}


def test_whatever_may_be_said_fits_the_voice_protocol() -> None:
    longest = max(
        (json.loads(line)["say"] for line in good("result")), key=lambda s: len(s.encode())
    )
    assert len(longest.encode()) == MAX_RESULT_TEXT_BYTES
