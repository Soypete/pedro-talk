"""How long Moshi stays muted after Pedro has answered a request.

Moshi heard the request too, has no tools, and would make up its own answer. So it stays
muted until the owner has said something new. Its sound comes back when that phrase ends,
not when it starts: the client turns the mic off while there is sound, which would cut the
owner off.

``ResultVoice`` mutes Moshi before the answer, from the moment the worker takes the request.
"""

from __future__ import annotations

from collections.abc import Callable

from .timings import QUIET_AFTER_ANSWER_S


class Mute:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._until = self._latest = -1.0

    @property
    def active(self) -> bool:
        return self._clock() < self._until

    def spoke(self) -> None:
        """Pedro spoke about a request."""
        now = self._clock()
        self._until, self._latest = now + QUIET_AFTER_ANSWER_S, now + 2 * QUIET_AFTER_ANSWER_S

    def phrase_started(self) -> None:
        if self.active:
            self._until = min(self._clock() + QUIET_AFTER_ANSWER_S, self._latest)

    def phrase_ended(self) -> None:
        self.clear()

    def clear(self) -> None:
        self._until = -1.0
