"""Moshi's sound waits while the owner talks and until somebody decided who answers.

Moshi hears everything and often replies before the 0.7 s of quiet that end a phrase. So the
hold starts with the owner's speech, not at the end of the phrase. Every wait has a limit by
the clock alone, so nothing can hold Moshi for good.
"""

from __future__ import annotations

from collections.abc import Callable

from .timings import HEAR_S, MIC_LOST_S

LATE_S = 0.5
"""How long after a limit the hold stays, for whoever looks at ``late`` and acts on it."""


class Hold:
    """A phrase is known by its ``ended_ms`` in the session, which only grows."""

    def __init__(self, clock: Callable[[], float], *, decision_s: float) -> None:
        self._clock = clock
        self._decision_s = decision_s
        self.clear()

    def clear(self) -> None:
        self._talking_until = self._until = -1.0
        self.phrase: int | None = None
        """The last phrase that nobody has decided about yet."""
        self.since: float | None = None
        """When the owner stopped talking. Moshi's reply comes after this."""

    @property
    def active(self) -> bool:
        return self._clock() < self._talking_until or self.waiting

    @property
    def waiting(self) -> bool:
        return self.phrase is not None and self._clock() < self._until + LATE_S

    @property
    def late(self) -> bool:
        return self.phrase is not None and self._clock() >= self._until

    def talking(self, talking: bool) -> None:
        self._talking_until = self._clock() + MIC_LOST_S if talking else -1.0

    def ended(self, phrase: int, *, at: float) -> None:
        self._talking_until = -1.0
        self.phrase, self.since = phrase, at
        self._until = self._clock() + HEAR_S

    def asked(self) -> None:
        """The worker has the last phrase, or got its hands free for it."""
        self._until = self._clock() + self._decision_s

    def settled(self, phrase: int) -> None:
        """Decided, or nothing to decide. An older phrase does not release a newer one."""
        if self.phrase is not None and phrase >= self.phrase:
            self.phrase = None
