"""The push-to-talk approval gate (owner decision, 2026-11-20).

A write that Kei allows is held in Step 06's store. Pedro reads it back, and
then this gate decides whether the owner approved it. The rule:

* A spoken **yes** confirms only when the phrase was captured **while the owner
  held push-to-talk**, and it started after the change had been read in full and
  finished before the window closed (default 10 s after Pedro has said how to answer).
* Pressing the **confirm key** inside the window also confirms.
* Anything else refuses: a yes on the open microphone (a TV, another person,
  Pedro's own voice), a yes that arrives only as text, a late yes, a yes when
  nothing is pending, or a yes buried in a longer sentence.
* A **no** declines, with or without push-to-talk, because declining is the
  fail-closed direction.

``Heard.push_to_talk`` is set by the capture code from the key state, never
from the transcript. This module is pure logic on a monotonic clock in
seconds; it does not run the write. A ``CONFIRM`` verdict is handed to Step
06's confirmation path, which asks Kei again before it runs anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import StrEnum

from pedro_worker.store import PENDING_ID

MIN_WINDOW_S = 3.0
MAX_WINDOW_S = 30.0
"""Kept well under the store's 120 s pending lifetime."""

AFFIRMATIVES = frozenset({"yes", "yes please", "confirm", "yes confirm", "approve", "yes approve"})
NEGATIVES = frozenset({"no", "no thanks", "cancel", "stop", "don't", "do not", "no cancel"})

_NOT_WORD = re.compile(r"[^a-z' ]+")


class Answer(StrEnum):
    YES = "yes"
    NO = "no"
    OTHER = "other"


def classify(text: str) -> Answer:
    """An exact, closed match after lowercasing and dropping punctuation."""
    words = " ".join(_NOT_WORD.sub(" ", text.lower()).split())
    if words in AFFIRMATIVES:
        return Answer.YES
    if words in NEGATIVES:
        return Answer.NO
    return Answer.OTHER


@dataclass(frozen=True, slots=True)
class Heard:
    """One transcribed phrase from the microphone, timed on the monotonic clock."""

    text: str
    started_s: float
    ended_s: float
    push_to_talk: bool
    """True only when the capture code saw the key held for the whole phrase."""


class VerdictKind(StrEnum):
    CONFIRM = "confirm"
    DECLINE = "decline"
    REFUSED = "refused"
    NOT_AN_ANSWER = "not_an_answer"
    """Not a yes or a no: a new request, or an unclear answer to a hand-off."""


class Refusal(StrEnum):
    """Why an approval was refused. A closed set, safe to log and count."""

    NO_WINDOW = "no_window"
    NO_PUSH_TO_TALK = "no_push_to_talk"
    OUTSIDE_WINDOW = "outside_window"


@dataclass(frozen=True, slots=True)
class Verdict:
    kind: VerdictKind
    pending_id: str | None
    refusal: Refusal | None = None


@dataclass(frozen=True, slots=True)
class _Window:
    pending_id: str
    opens_at: float
    closes_at: float

    def contains(self, start: float, end: float) -> bool:
        return self.opens_at <= start and end <= self.closes_at


class ApprovalGate:
    """At most one open window, like the store's at most one pending write."""

    def __init__(self, *, window_s: float) -> None:
        if not MIN_WINDOW_S <= window_s <= MAX_WINDOW_S:
            raise ValueError(f"window_s must be {MIN_WINDOW_S:g} to {MAX_WINDOW_S:g} seconds")
        self._window_s = window_s
        self._open: _Window | None = None

    @property
    def window_s(self) -> float:
        return self._window_s

    @property
    def pending(self) -> str | None:
        return None if self._open is None else self._open.pending_id

    def open(self, pending_id: str, *, now: float) -> None:
        """Open the window when the change has been played in full. Replaces any other."""
        if not PENDING_ID.fullmatch(pending_id):
            raise ValueError("not a pending id")
        self._open = _Window(pending_id, now, now + self._window_s)

    def extend(self, pending_id: str, *, now: float) -> None:
        """Its time counts from here. Does nothing when it was used or closed meanwhile."""
        if self._open is not None and self._open.pending_id == pending_id:
            self._open = replace(self._open, closes_at=now + self._window_s)

    def covers(self, heard: Heard) -> bool:
        """The whole phrase was spoken inside the open window."""
        return self._open is not None and self._open.contains(heard.started_s, heard.ended_s)

    def close(self) -> None:
        self._open = None

    def expire(self, *, now: float) -> str | None:
        """Close a window whose time is up. Returns its pending id, once."""
        if self._open is not None and now > self._open.closes_at:
            pending_id, self._open = self._open.pending_id, None
            return pending_id
        return None

    def on_heard(self, heard: Heard) -> Verdict:
        answer = classify(heard.text)
        if answer is Answer.OTHER:
            return Verdict(VerdictKind.NOT_AN_ANSWER, self.pending)
        window = self._open
        if window is None:
            return Verdict(VerdictKind.REFUSED, None, Refusal.NO_WINDOW)
        if answer is Answer.NO:
            self._open = None
            return Verdict(VerdictKind.DECLINE, window.pending_id)
        if heard.ended_s > window.closes_at:
            self._open = None
            return Verdict(VerdictKind.REFUSED, window.pending_id, Refusal.OUTSIDE_WINDOW)
        if not window.contains(heard.started_s, heard.ended_s):
            return Verdict(VerdictKind.REFUSED, window.pending_id, Refusal.OUTSIDE_WINDOW)
        if not heard.push_to_talk:
            return Verdict(VerdictKind.REFUSED, window.pending_id, Refusal.NO_PUSH_TO_TALK)
        self._open = None
        return Verdict(VerdictKind.CONFIRM, window.pending_id)

    def on_confirm_key(self, *, at: float) -> Verdict:
        window = self._open
        if window is None:
            return Verdict(VerdictKind.REFUSED, None, Refusal.NO_WINDOW)
        self._open = None
        if not window.contains(at, at):
            return Verdict(VerdictKind.REFUSED, window.pending_id, Refusal.OUTSIDE_WINDOW)
        return Verdict(VerdictKind.CONFIRM, window.pending_id)
