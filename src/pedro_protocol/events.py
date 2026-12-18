"""The v3 event schema and its strict JSON Lines codec.

v2 (Step 06) adds ``Outcome.NEEDS_CONFIRMATION``. v3 (Step 14) adds
``Outcome.STARTED``: a ``delegate_task`` to an agent that runs without read-back
answers its utterance **twice** -- first an ``AgentResult`` with outcome
``started`` (a fixed "On it, I asked the <agent> agent."), later exactly one more
``AgentResult`` with the same ``session_id``, ``utterance_seq`` and
``correlation_id``, operation ``delegate_task``, outcome ``executed`` or
``failed`` and a worker-written text. Every other utterance still gets exactly
one result. An older reader would refuse the new value, so older lines are
refused here too: both ends must run the same step.

Four additions keep v3, because nothing written before them changes:
``AgentResult.pending_id`` is left out of the line when there is none, and
``Notification``, ``RequestTaken`` and ``RequestHandedOver`` are new events that a
reader which does not know them refuses.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

SCHEMA_VERSION = 3
"""The only schema version this code writes or reads."""

MAX_LINE_BYTES = 16 * 1024
"""Longest accepted line, newline included."""

MAX_UTTERANCE_TEXT_BYTES = 4 * 1024
"""Longest accepted utterance text, in UTF-8 bytes."""

MAX_SESSION_ID_BYTES = 64

MAX_EARLIER = 32
"""Longest list of earlier utterances."""


class DecodeError(ValueError):
    """A line that is not a valid v3 event. The message never repeats the line."""


class EncodeError(ValueError):
    """An event that breaks a protocol limit."""


class SttSource(StrEnum):
    """Which speech-to-text engine produced the text."""

    FIXTURE = "fixture"
    LFM3_AUDIO = "lfm3_audio"
    """LFM3-Audio on a loopback ``/v1/audio/transcriptions`` endpoint (Step 04a)."""


@dataclass(frozen=True, slots=True)
class UserUtterance:
    """One finished phrase the user said, as heard by speech-to-text.

    The text is untrusted: it is whatever the microphone picked up.
    """

    session_id: str
    seq: int
    started_ms: int
    ended_ms: int
    text: str
    source: SttSource
    unheard: tuple[int, ...] = ()
    """Earlier utterances of the session whose answer has not begun to play. Only a bridge with
    ``routing.one_voice`` fills it."""

    TYPE = "user_utterance"

    def check_limits(self) -> None:
        """Raise ``ValueError`` when a field breaks a protocol limit."""
        if len(self.text.encode()) > MAX_UTTERANCE_TEXT_BYTES:
            raise ValueError("text longer than MAX_UTTERANCE_TEXT_BYTES")
        if self.seq < 1:
            raise ValueError("seq starts at 1")
        if self.started_ms < 0 or self.ended_ms < self.started_ms:
            raise ValueError("timings must satisfy 0 <= started_ms <= ended_ms")
        _check_earlier(self.unheard, self.seq)
        if not 1 <= len(self.session_id.encode()) <= MAX_SESSION_ID_BYTES:
            raise ValueError("session_id must be 1 to 64 bytes")

    def to_wire(self) -> dict[str, Any]:
        return {
            "type": self.TYPE,
            "session_id": self.session_id,
            "seq": self.seq,
            "started_ms": self.started_ms,
            "ended_ms": self.ended_ms,
            "text": self.text,
            "source": self.source.value,
            **({"unheard": [*self.unheard]} if self.unheard else {}),
        }

    @classmethod
    def from_wire(cls, obj: dict[str, Any]) -> UserUtterance:
        unheard = _ints(obj, "unheard")
        keys = ("type", "session_id", "seq", "started_ms", "ended_ms", "text", "source")
        _exact_keys(obj, (*keys, "unheard") if "unheard" in obj else keys)
        try:
            source = SttSource(_str(obj, "source"))
        except ValueError as exc:
            raise DecodeError("unknown source") from exc
        return cls(
            session_id=_str(obj, "session_id"),
            seq=_int(obj, "seq"),
            started_ms=_int(obj, "started_ms"),
            ended_ms=_int(obj, "ended_ms"),
            text=_str(obj, "text"),
            source=source,
            unheard=unheard,
        )


MAX_RESULT_TEXT_BYTES = 512
"""Longest result text. It is spoken aloud, so it stays short."""

MAX_NAME_BYTES = 64

_PENDING_ID = re.compile(r"p-[0-9a-f]{8}")


class Outcome(StrEnum):
    """What the worker did with one utterance."""

    EXECUTED = "executed"
    DENIED = "denied"
    INVALID_PROPOSAL = "invalid_proposal"
    NO_ACTION = "no_action"
    FAILED = "failed"
    NEEDS_CONFIRMATION = "needs_confirmation"
    """A write Kei allowed, held until the owner confirms it out of band (Step 06)."""
    STARTED = "started"
    """A background agent was asked; its final result for the same utterance follows (v3)."""


@dataclass(frozen=True, slots=True)
class AgentResult:
    """The worker's answer to one ``UserUtterance``, for the bridge to speak (Step 07).

    It carries no tool arguments: only the operation name, the outcome and a short
    text that the worker wrote or checked. Only the worker sets ``pending_id``, and
    only on a change it holds, so no text can stand in for one.
    """

    session_id: str
    utterance_seq: int
    correlation_id: str
    operation: str | None
    outcome: Outcome
    text: str
    pending_id: str | None = None
    """The held change this result asks the owner to confirm (``needs_confirmation`` only)."""

    TYPE = "agent_result"

    def check_limits(self) -> None:
        if not 1 <= len(self.session_id.encode()) <= MAX_SESSION_ID_BYTES:
            raise ValueError("session_id must be 1 to 64 bytes")
        if self.utterance_seq < 1:
            raise ValueError("utterance_seq starts at 1")
        if not 1 <= len(self.correlation_id.encode()) <= MAX_NAME_BYTES:
            raise ValueError("correlation_id must be 1 to 64 bytes")
        if self.operation is not None and not 1 <= len(self.operation.encode()) <= MAX_NAME_BYTES:
            raise ValueError("operation must be 1 to 64 bytes")
        if len(self.text.encode()) > MAX_RESULT_TEXT_BYTES:
            raise ValueError("text longer than MAX_RESULT_TEXT_BYTES")
        if self.pending_id is not None and (
            self.outcome is not Outcome.NEEDS_CONFIRMATION
            or not _PENDING_ID.fullmatch(self.pending_id)
        ):
            raise ValueError("pending_id must be a held change's id, with needs_confirmation")

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "type": self.TYPE,
            "session_id": self.session_id,
            "utterance_seq": self.utterance_seq,
            "correlation_id": self.correlation_id,
            "operation": self.operation,
            "outcome": self.outcome.value,
            "text": self.text,
        }
        if self.pending_id is not None:
            wire["pending_id"] = self.pending_id
        return wire

    @classmethod
    def from_wire(cls, obj: dict[str, Any]) -> AgentResult:
        _exact_keys(
            obj,
            (
                "type",
                "session_id",
                "utterance_seq",
                "correlation_id",
                "operation",
                "outcome",
                "text",
                *(("pending_id",) if "pending_id" in obj else ()),
            ),
        )
        operation = obj["operation"]
        if operation is not None and not isinstance(operation, str):
            raise DecodeError("operation must be a string or null")
        try:
            outcome = Outcome(_str(obj, "outcome"))
        except ValueError as exc:
            raise DecodeError("unknown outcome") from exc
        return cls(
            session_id=_str(obj, "session_id"),
            utterance_seq=_int(obj, "utterance_seq"),
            correlation_id=_str(obj, "correlation_id"),
            operation=operation,
            outcome=outcome,
            text=_str(obj, "text"),
            pending_id=_str(obj, "pending_id") if "pending_id" in obj else None,
        )


class NotificationKind(StrEnum):
    REMINDER = "reminder"
    WORKFLOW = "workflow"


@dataclass(frozen=True, slots=True)
class Notification:
    """Something to say that answers no utterance: a reminder or a scheduled run is due.

    It travels on the result socket. It cannot ask for a confirmation: nobody asked
    for it, so there is nothing to approve.
    """

    notification_id: str
    """The fire's key (``wf-3@once``, ``wf-1@2026-12-06``). A repeat is the same fire."""
    correlation_id: str
    kind: NotificationKind
    text: str

    TYPE = "notification"

    def check_limits(self) -> None:
        if not 1 <= len(self.notification_id.encode()) <= MAX_NAME_BYTES:
            raise ValueError("notification_id must be 1 to 64 bytes")
        if not 1 <= len(self.correlation_id.encode()) <= MAX_NAME_BYTES:
            raise ValueError("correlation_id must be 1 to 64 bytes")
        if not 1 <= len(self.text.encode()) <= MAX_RESULT_TEXT_BYTES:
            raise ValueError("text must be 1 to MAX_RESULT_TEXT_BYTES bytes")

    def to_wire(self) -> dict[str, Any]:
        return {
            "type": self.TYPE,
            "notification_id": self.notification_id,
            "correlation_id": self.correlation_id,
            "kind": self.kind.value,
            "text": self.text,
        }

    @classmethod
    def from_wire(cls, obj: dict[str, Any]) -> Notification:
        _exact_keys(obj, ("type", "notification_id", "correlation_id", "kind", "text"))
        try:
            kind = NotificationKind(_str(obj, "kind"))
        except ValueError as exc:
            raise DecodeError("unknown kind") from exc
        return cls(
            notification_id=_str(obj, "notification_id"),
            correlation_id=_str(obj, "correlation_id"),
            kind=kind,
            text=_str(obj, "text"),
        )


@dataclass(frozen=True, slots=True)
class RequestTaken:
    """The worker is going to answer this utterance, so Moshi should be quiet.

    It travels on the result socket, before the utterance's ``AgentResult``. Only
    ``routing.send_or_drop`` writes it.
    """

    session_id: str
    utterance_seq: int
    own_words: bool = False
    """The answer comes from a call without tools, so nothing of the owner's is in it."""
    replaces: tuple[int, ...] = ()
    """Earlier utterances whose answers must not be played any more: this one covers them."""

    TYPE = "request_taken"

    def check_limits(self) -> None:
        if not 1 <= len(self.session_id.encode()) <= MAX_SESSION_ID_BYTES:
            raise ValueError("session_id must be 1 to 64 bytes")
        if self.utterance_seq < 1:
            raise ValueError("utterance_seq starts at 1")
        _check_earlier(self.replaces, self.utterance_seq)

    def to_wire(self) -> dict[str, Any]:
        return {
            "type": self.TYPE,
            "session_id": self.session_id,
            "utterance_seq": self.utterance_seq,
            "own_words": self.own_words,
            **({"replaces": [*self.replaces]} if self.replaces else {}),
        }

    @classmethod
    def from_wire(cls, obj: dict[str, Any]) -> RequestTaken:
        replaces = _ints(obj, "replaces")
        keys = ("type", "session_id", "utterance_seq", "own_words")
        _exact_keys(obj, (*keys, "replaces") if "replaces" in obj else keys)
        own_words = obj["own_words"]
        if not isinstance(own_words, bool):
            raise DecodeError("own_words must be true or false")
        return cls(_str(obj, "session_id"), _int(obj, "utterance_seq"), own_words, replaces)


@dataclass(frozen=True, slots=True)
class RequestHandedOver:
    """The assistant in the sandbox has begun with this request, so its answer takes a while.

    It travels on the result socket, after the utterance's ``RequestTaken`` and before its
    ``AgentResult``, at most once. Only a worker whose email goes to the assistant writes it.
    """

    session_id: str
    utterance_seq: int
    web: bool = False
    """It is looking something up on the web, not in the owner's email."""

    TYPE = "request_handed_over"

    def check_limits(self) -> None:
        RequestTaken(self.session_id, self.utterance_seq).check_limits()

    def to_wire(self) -> dict[str, Any]:
        return {
            "type": self.TYPE,
            "session_id": self.session_id,
            "utterance_seq": self.utterance_seq,
            **({"web": True} if self.web else {}),
        }

    @classmethod
    def from_wire(cls, obj: dict[str, Any]) -> RequestHandedOver:
        keys = ("type", "session_id", "utterance_seq")
        _exact_keys(obj, (*keys, "web") if "web" in obj else keys)
        web = obj.get("web", False)
        if not isinstance(web, bool):
            raise DecodeError("web must be true or false")
        return cls(_str(obj, "session_id"), _int(obj, "utterance_seq"), web)


WorkerEvent = AgentResult | Notification | RequestTaken | RequestHandedOver
"""What the worker writes to the result socket."""

Event = UserUtterance | WorkerEvent
"""Every event type in schema v3. Utterances have one socket; the rest share the other."""

_DECODERS: dict[str, Callable[[dict[str, Any]], Event]] = {
    UserUtterance.TYPE: UserUtterance.from_wire,
    AgentResult.TYPE: AgentResult.from_wire,
    Notification.TYPE: Notification.from_wire,
    RequestTaken.TYPE: RequestTaken.from_wire,
    RequestHandedOver.TYPE: RequestHandedOver.from_wire,
}


def encode_line(event: Event) -> bytes:
    """Encode ``event`` as one UTF-8 JSON line ending in ``\\n``."""
    try:
        event.check_limits()
    except ValueError as exc:
        raise EncodeError(str(exc)) from exc
    body = {"schema_version": SCHEMA_VERSION, "event": event.to_wire()}
    line = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(line) > MAX_LINE_BYTES:
        raise EncodeError("line longer than MAX_LINE_BYTES")
    return line


def decode_line(line: bytes | str) -> Event:
    """Decode one line. Anything that is not exactly a v3 event raises ``DecodeError``."""
    raw = line.encode() if isinstance(line, str) else line
    if len(raw) > MAX_LINE_BYTES:
        raise DecodeError(f"line is {len(raw)} bytes, limit is {MAX_LINE_BYTES}")
    try:
        obj = json.loads(raw.removesuffix(b"\n"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DecodeError("not JSON") from exc
    if not isinstance(obj, dict):
        raise DecodeError("not a JSON object")
    version = obj.get("schema_version")
    if type(version) is not int:
        raise DecodeError("schema_version missing or not an integer")
    if version != SCHEMA_VERSION:
        raise DecodeError(f"unsupported schema_version {version}, accepts {SCHEMA_VERSION}")
    _exact_keys(obj, ("schema_version", "event"))
    event = obj["event"]
    if not isinstance(event, dict):
        raise DecodeError("event is not an object")
    decoder = _DECODERS.get(event.get("type"))  # type: ignore[arg-type]
    if decoder is None:
        raise DecodeError("unknown event type")
    decoded = decoder(event)
    try:
        decoded.check_limits()
    except ValueError as exc:
        raise DecodeError(f"event breaks a limit: {exc}") from exc
    return decoded


def _exact_keys(obj: dict[str, Any], keys: tuple[str, ...]) -> None:
    if set(obj) != set(keys):
        raise DecodeError("unexpected or missing fields")


def _ints(obj: dict[str, Any], key: str) -> tuple[int, ...]:
    """A list that may be missing."""
    value = obj.get(key, [])
    if not isinstance(value, list) or any(type(n) is not int for n in value):
        raise DecodeError(f"{key} must be a list of integers")
    return tuple(value)


def _check_earlier(seqs: tuple[int, ...], seq: int) -> None:
    if len(seqs) > MAX_EARLIER or any(not 1 <= n < seq for n in seqs):
        raise ValueError("a list of earlier utterances has at most 32, all before this one")


def _str(obj: dict[str, Any], key: str) -> str:
    value = obj[key]
    if not isinstance(value, str):
        raise DecodeError(f"{key} must be a string")
    return value


def _int(obj: dict[str, Any], key: str) -> int:
    value = obj[key]
    # bool is a subclass of int in Python; refuse it explicitly.
    if type(value) is not int:
        raise DecodeError(f"{key} must be an integer")
    return value
