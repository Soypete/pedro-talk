"""A metadata-only audit: enough to reconstruct a decision, no payloads.

Agentware's ``AuditedToolClient`` keeps the raw arguments in
``AuditRecord.args``; this worker does not use it for that reason. Each
record here holds a SHA-256 digest of the arguments (Agentware's
``tool_args_digest``), never the arguments, the transcript, or model output.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from pedro_protocol.ipc import ensure_private_dir


@dataclass(frozen=True)
class AuditEntry:
    ts: str
    correlation_id: str
    session_id: str
    utterance_seq: int
    subject: str
    """A pseudonym: the first 16 hex digits of SHA-256 of the user id."""
    operation: str | None
    args_digest: str | None
    decision: str
    """``allow``, ``deny`` or ``not_asked`` (Kei was never consulted)."""
    reason_class: str
    rule: str
    outcome: str
    model_ms: int | None
    policy_ms: int | None
    reasoning_chars: int | None = None
    """Length of the model's reasoning; ``None`` when the model was not reached."""
    reasoning_digest: str | None = None
    """SHA-256 hex of the reasoning text. The text itself is never recorded."""
    agent: str | None = None
    """``delegate_task`` only: the registry agent name (validated against the registry)."""
    run_id: str | None = None
    """``delegate_task`` only: the background run (``r-`` + 12 hex), once one was submitted."""
    step: int | None = None
    """Per-call entries of the tool loop (Step 14): the model step (1-based). ``None`` on
    the one per-utterance entry, which shares the ``correlation_id``."""
    call_index: int | None = None
    """Per-call entries: the call's position in its model turn (0-based)."""


def pseudonym(user_id: str) -> str:
    return hashlib.sha256(user_id.encode()).hexdigest()[:16] if user_id else ""


class AuditLog:
    """Keeps entries in memory and, when given a path, appends them to a ``0600`` file."""

    def __init__(self, path: Path | None = None) -> None:
        self.entries: list[AuditEntry] = []
        self._path = path
        if path is not None:
            ensure_private_dir(path.parent)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            os.chmod(path, 0o600)

    def record(self, entry: AuditEntry) -> None:
        self.entries.append(entry)
        if self._path is None:
            return
        line = json.dumps(asdict(entry), separators=(",", ":")) + "\n"
        fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)


def event_entry(
    *,
    session_id: str,
    subject: str,
    operation: str | None,
    args_digest: str | None,
    decision: str,
    reason: str,
    rule: str,
    outcome: str,
    policy_ms: int | None = None,
    correlation_id: str | None = None,
) -> AuditEntry:
    """An entry for something no utterance started: a confirmation or a scheduled fire.

    ``session_id`` names it (``confirm-p-…``, ``fire-wf-…@…``); ``utterance_seq`` is 0.
    """
    return AuditEntry(
        ts=datetime.now(UTC).isoformat(timespec="milliseconds"),
        correlation_id=correlation_id or uuid.uuid4().hex[:16],
        session_id=session_id,
        utterance_seq=0,
        subject=pseudonym(subject),
        operation=operation,
        args_digest=args_digest,
        decision=decision,
        reason_class=reason,
        rule=rule,
        outcome=outcome,
        model_ms=None,
        policy_ms=policy_ms,
    )
