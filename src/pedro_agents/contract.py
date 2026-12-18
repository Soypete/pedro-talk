"""The contract between the worker on the Mac and ``run-task`` in the sandbox.

One request line goes in on stdin and one result line comes out on stdout. The Go
``run-task`` implements the same rules; ``fixtures/assistant/`` (and its README) holds
the good and bad lines both sides must agree on.

A result is **untrusted data**. It can propose one change, but nothing in it can hold
or approve one: the pending id and the owner's yes never enter the sandbox.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from typing import Annotated, Any, Literal, NoReturn

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError

REQUEST_SCHEMA = "pedro.assistant-request/v1"
RESULT_SCHEMA = "pedro.assistant-result/v1"

MAX_LINE_BYTES = 64 * 1024
"""Longest request or result line, newline included."""
MAX_TASK_CHARS = 2000
MAX_SAY_CHARS = 500
MAX_SAY_BYTES = 512
"""The voice protocol's ``MAX_RESULT_TEXT_BYTES``: what is said always fits."""
MAX_REMINDER_CHARS = 120
MAX_DRAFT_CHARS = 4000
"""Above every platform's limit: the worker checks the platform's own limit."""
MAX_HISTORY = 3
MAX_ACTIVE = 20

ErrorCode = Literal[
    "line_too_long",
    "not_json",
    "bad_schema",
    "wrong_keys",
    "bad_value",
    "bad_combination",
    "wrong_correlation_id",
]


class ContractError(ValueError):
    """A line that breaks the contract. It carries a fixed code, never the content."""

    def __init__(self, code: ErrorCode) -> None:
        super().__init__(code)
        self.code: ErrorCode = code


# Text ------------------------------------------------------------------------------------

_HIDDEN = frozenset({"Cc", "Cf", "Cs", "Co", "Zl", "Zp", "Zs"})
"""Control, format (bidi, zero-width), surrogate, private-use and every separator."""


def _visible(text: str, allowed: str) -> str:
    if not text.strip(" \n"):
        raise ValueError("blank")
    for ch in text:
        if ch not in allowed and (ch == "�" or unicodedata.category(ch) in _HIDDEN):
            raise ValueError("hidden_character")
    return text


def _one_line(text: str) -> str:
    return _visible(text, " ")


def _draft_text(text: str) -> str:
    return _visible(text, " \n‍")  # a zero-width joiner is part of many emoji


def _no_url(text: str) -> str:
    if "://" in text:
        raise ValueError("url")
    return text


def _speakable(text: str) -> str:
    if len(text.encode()) > MAX_SAY_BYTES:
        raise ValueError("too_many_bytes")
    return text


_TIMESTAMP = re.compile(
    r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"[+-](0[0-9]|1[0-4]):[0-5][0-9]"
)


def _timestamp(text: str) -> str:
    if not _TIMESTAMP.fullmatch(text):
        raise ValueError("timestamp")
    datetime.fromisoformat(text)  # refuses February 30
    return text


# Pydantic's regex engine anchors ``$`` at the very end, so no trailing newline passes.
CorrelationId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
"""Safe as a file name: the sandbox's conversation log is named after it."""
Task = Annotated[str, Field(max_length=MAX_TASK_CHARS), AfterValidator(_one_line)]
Say = Annotated[
    str,
    Field(max_length=MAX_SAY_CHARS),
    AfterValidator(_one_line),
    AfterValidator(_no_url),
    AfterValidator(_speakable),
]
ReminderText = Annotated[
    str, Field(max_length=MAX_REMINDER_CHARS), AfterValidator(_one_line), AfterValidator(_no_url)
]
DraftText = Annotated[str, Field(max_length=MAX_DRAFT_CHARS), AfterValidator(_draft_text)]
Timestamp = Annotated[str, AfterValidator(_timestamp)]
ClockTime = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
ItemId = Annotated[str, Field(pattern=r"^wf-[0-9]{1,6}$")]
TimeZone = Annotated[
    str, Field(max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*$")
]
Reason = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
ReadOperation = Literal["read_email_summary", "list_calendar_events"]


_COMBINATION: Literal["bad_combination"] = "bad_combination"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


# Request ---------------------------------------------------------------------------------


class Exchange(_Model):
    """One earlier request and what Pedro said back."""

    owner: Task
    pedro: Say


class ActiveReminder(_Model):
    id: ItemId
    kind: Literal["reminder"]
    fires_at: Timestamp
    text: ReminderText


class ActiveWorkflow(_Model):
    id: ItemId
    kind: Literal["workflow"]
    operation: ReadOperation
    daily_at: ClockTime


ActiveItem = Annotated[ActiveReminder | ActiveWorkflow, Field(discriminator="kind")]


class Context(_Model):
    now: Timestamp
    """The owner's local time."""
    time_zone: TimeZone
    history: Annotated[tuple[Exchange, ...], Field(max_length=MAX_HISTORY, strict=False)]
    """Oldest first. The worker drops exchanges that are too old."""
    active: Annotated[tuple[ActiveItem, ...], Field(max_length=MAX_ACTIVE, strict=False)]


class AssistantRequest(_Model):
    correlation_id: CorrelationId
    task: Task
    """The owner's words exactly as heard, or a scheduled workflow's fixed prompt."""
    context: Context


# Result ----------------------------------------------------------------------------------


class SetReminderArguments(_Model):
    """Exactly one of ``in_minutes`` and ``at``; ``null`` is the same as absent."""

    in_minutes: Annotated[int, Field(ge=1, le=10080)] | None = None
    at: ClockTime | None = None
    text: ReminderText

    @model_validator(mode="after")
    def _one_trigger(self) -> SetReminderArguments:
        if (self.in_minutes is None) == (self.at is None):
            raise PydanticCustomError(_COMBINATION, "exactly_one_trigger")
        return self


class ScheduleWorkflowArguments(_Model):
    operation: ReadOperation
    daily_at: ClockTime


class CancelWorkflowArguments(_Model):
    workflow_id: ItemId


class SetReminder(_Model):
    operation: Literal["set_reminder"]
    arguments: SetReminderArguments


class ScheduleWorkflow(_Model):
    operation: Literal["schedule_workflow"]
    arguments: ScheduleWorkflowArguments


class CancelWorkflow(_Model):
    operation: Literal["cancel_workflow"]
    arguments: CancelWorkflowArguments


Proposal = Annotated[
    SetReminder | ScheduleWorkflow | CancelWorkflow, Field(discriminator="operation")
]


class Draft(_Model):
    platform: Literal["linkedin", "bluesky"]
    text: DraftText


class AssistantResult(_Model):
    correlation_id: CorrelationId
    status: Literal["ok", "refused", "error"]
    say: Say
    """What Pedro says. Never spoken when there is a proposal: code writes that read-back."""
    reason: Reason | None
    """A fixed code for the log: ``null`` exactly when ``status`` is ``ok``."""
    proposal: Proposal | None
    draft: Draft | None

    @model_validator(mode="after")
    def _consistent(self) -> AssistantResult:
        if (self.status == "ok") != (self.reason is None):
            raise PydanticCustomError(_COMBINATION, "reason")
        if self.proposal is not None and self.draft is not None:
            raise PydanticCustomError(_COMBINATION, "proposal_and_draft")
        if self.status != "ok" and (self.proposal is not None or self.draft is not None):
            raise PydanticCustomError(_COMBINATION, "only_ok_carries_work")
        return self


# Codec -----------------------------------------------------------------------------------


def encode_request(request: AssistantRequest) -> bytes:
    return _encode(REQUEST_SCHEMA, request)


def decode_request(line: bytes) -> AssistantRequest:
    return _decode(line, REQUEST_SCHEMA, AssistantRequest)


def encode_result(result: AssistantResult) -> bytes:
    return _encode(RESULT_SCHEMA, result)


def decode_result(line: bytes, correlation_id: str) -> AssistantResult:
    """Decode ``run-task``'s answer to the request with ``correlation_id``."""
    result = _decode(line, RESULT_SCHEMA, AssistantResult)
    if result.correlation_id != correlation_id:
        raise ContractError("wrong_correlation_id")
    return result


def _encode(schema: str, model: _Model) -> bytes:
    body = {"schema": schema, **model.model_dump(mode="json")}
    line = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(line) > MAX_LINE_BYTES:
        raise ContractError("line_too_long")
    return line


def _decode[M: _Model](line: bytes, schema: str, model: type[M]) -> M:
    if len(line) > MAX_LINE_BYTES:
        raise ContractError("line_too_long")
    body = _parse(line)
    if body.pop("schema", None) != schema:
        raise ContractError("bad_schema")
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        kinds = {error["type"] for error in exc.errors(include_input=False)}
    # One code for the whole line, the most basic fault first.
    if kinds & _KEY_ERRORS:
        raise ContractError("wrong_keys")
    raise ContractError("bad_combination" if kinds == {_COMBINATION} else "bad_value")


_KEY_ERRORS = frozenset({"missing", "extra_forbidden", "union_tag_not_found"})


def _parse(line: bytes) -> dict[str, Any]:
    """One JSON object on one line: no repeated key, ``NaN`` or lone surrogate."""
    body = line.removesuffix(b"\n")
    try:
        if b"\n" in body or b"\r" in body:
            raise ValueError("more than one line")
        doc = json.loads(body.decode(), object_pairs_hook=_unique, parse_constant=_refuse)
        json.dumps(doc, ensure_ascii=False).encode()  # a lone surrogate cannot be encoded
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict):
        raise ContractError("not_json")
    return doc


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError("repeated key")
    return doc


def _refuse(_: str) -> NoReturn:
    raise ValueError("not a JSON number")
