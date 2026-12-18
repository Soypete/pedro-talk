"""The voice side of the conversation log for debugging (``AGENTS.md`` rule 5).

It records what was heard, what the worker answered, every approval step, and what
Pedro said and when. The entries go to the worker's own ``TranscriptLog``, in the same
``0600`` file, so there is one log, one format and one place that cleans what is written.

Every spoken line names its ``speaker``: ``owner``, ``pedro`` or, in Moshi mode, ``moshi``.
``summary`` turns the log into a readable conversation.

The worker makes the correlation id, so it is unknown until a result arrives. Until then
an entry has only ``session_id`` and ``seq``; the ``voice_result`` entry has all three.
Speech that is not for Pedro (the open microphone when requests need the talk key) is
never written.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pedro_worker.config import WorkerConfig
from pedro_worker.transcript import SAVED, TranscriptLog

logger = logging.getLogger(__name__)

VOICE = "lfm3"
"""The model that speaks everything Pedro says."""


@dataclass(frozen=True, slots=True)
class Turn:
    """The part of the conversation that an entry belongs to."""

    correlation_id: str = ""
    session_id: str = ""
    seq: int | None = None


class ConversationLog:
    """Writes nothing until it is opened."""

    def __init__(self) -> None:
        self._log: TranscriptLog | None = None
        self._turn = Turn()

    @classmethod
    def of(cls, worker: WorkerConfig) -> ConversationLog:
        """The worker's log when ``debug.conversation_log`` is on, else one that writes nothing."""
        log = cls()
        if worker.conversation_log is not None:
            log.open(worker.conversation_log)
            logger.warning(SAVED, worker.conversation_log.parent)
        return log

    def open(self, path: Path) -> None:
        self._log = TranscriptLog(path)

    @property
    def turn(self) -> Turn:
        return self._turn

    @contextlib.contextmanager
    def about(self, turn: Turn) -> Iterator[None]:
        """What is recorded or said inside belongs to ``turn``. Never ``await`` inside."""
        before, self._turn = self._turn, turn
        try:
            yield
        finally:
            self._turn = before

    def record(self, kind: str, **fields: Any) -> None:
        if self._log is None:
            return
        turn = self._turn
        try:
            self._log.record(
                turn.correlation_id,
                f"voice_{kind}",
                session_id=turn.session_id,
                seq=turn.seq,
                **fields,
            )
        except OSError as exc:  # a full disk must not stop the voice
            logger.warning("the conversation log was not written (%s)", type(exc).__name__)
