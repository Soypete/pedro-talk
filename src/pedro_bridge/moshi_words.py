"""Moshi's words for the conversation log, put together from the pieces its server sends.

The server sends a piece of text about when it sends the sound for it, so the times are right to
a few tenths of a second. "heard" means that the bridge passed the sound on to the client.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from pedro_voice.conversation import ConversationLog, Turn

PAUSE_S = 1.0
"""Moshi said nothing for this long: the next word starts a new line."""
MAX_CHARS = 400

HEARD, HELD, MUTED = "heard", "held", "muted"
"""What became of the sound. Held: kept back until it was not wanted any more."""


class MoshiWords:
    """One session. ``clock`` and ``wall`` are the same moment on two clocks."""

    def __init__(
        self,
        log: ConversationLog,
        session_id: str,
        *,
        clock: Callable[[], float],
        wall: Callable[[], datetime],
        show: Callable[[str], None] | None = None,
    ) -> None:
        self._show = show
        self._log = log
        self._turn = Turn(session_id=session_id)
        self._clock, self._wall = clock, wall
        self._text = ""
        self._fate = HEARD
        self._start = self._end = 0.0

    def said(self, piece: str, fate: str, at: float | None = None) -> None:
        at = self._clock() if at is None else at
        if self._text and (fate != self._fate or at - self._end > PAUSE_S):
            self.flush()
        if not self._text:
            self._start, self._fate = at, fate
        self._text += piece
        self._end = at
        if len(self._text) >= MAX_CHARS:
            self.flush()

    def tick(self) -> None:
        if self._text and self._clock() - self._end > PAUSE_S:
            self.flush()

    def flush(self) -> None:
        text, self._text = self._text.strip(), ""
        if not text:
            return
        if self._show is not None and self._fate == HEARD:
            self._show(text)
        now, wall = self._clock(), self._wall()
        with self._log.about(self._turn):
            self._log.record(
                "moshi", speaker="moshi", text=text, heard=self._fate,
                started=at_wall(self._start, now, wall), ended=at_wall(self._end, now, wall),
            )  # fmt: skip


def at_wall(at: float, now: float, wall: datetime) -> str:
    """The time of day of a moment on the monotonic clock."""
    return (wall - timedelta(seconds=now - at)).isoformat(timespec="milliseconds")
