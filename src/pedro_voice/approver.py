"""Read a held proposal back, take the owner's answer, and run it at most once.

The one approval path for both voice front ends: the LFM3 loop
(``pedro_voice.loop``) and the Moshi bridge's result voice
(``pedro_bridge.result_voice``). It joins the pieces that decide:

* :class:`ApprovalGate`: only a push-to-talk yes (or the confirm key) inside the
  window approves, once;
* :class:`Confirmation`: Step 06's store and confirm path, which validates the
  held call again and runs exactly that one.

A held **hand-off** (``delegate_task``) is stricter than the owner's own reminders
and workflows: no, silence, an unheard read-back and an unclear answer all delete
it, so nothing can send it later. An unclear answer is not treated as a new request.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pedro_protocol import AgentResult
from pedro_worker.catalog import DELEGATE_TASK

from .approval import Answer, ApprovalGate, Heard, Refusal, Verdict, VerdictKind, classify
from .confirmation import Confirmation, ReadBack
from .conversation import ConversationLog, Turn
from .speech import MAX_SPOKEN_CHARS

logger = logging.getLogger(__name__)

TEXT_EXPIRED = "That request has expired, so I did nothing."
TALK_KEY = "the talk key"


def need_key_text(talk_key: str) -> str:
    return f"Hold {talk_key} while you say yes. Nothing has changed yet."


TEXT_NEED_PTT = need_key_text(TALK_KEY)
TEXT_WINDOW_CLOSED = "I didn't hear a yes in time, so nothing was changed."
TEXT_DECLINED = "Okay, I won't do that."
TEXT_UNHEARD = "I couldn't finish reading that back, so I did nothing."
TEXT_UNCLEAR = "I didn't hear a clear yes, so I sent nothing."
TEXT_CONFIRM_ERROR = "Something went wrong with that request."


_FINAL = frozenset(
    {
        "expired",
        "unheard",
        "unclear",
        "window_closed",
        "cancelled",
        "declined",
        "error",
        "ran",
        "replaced",
    }
)
"""Log events after which nothing more happens to a held change."""


class Say(Protocol):
    def __call__(self, text: str, *, on_played: Callable[[bool], None] | None = None) -> None:
        """Queue ``text``. ``on_played`` hears once whether it played to the end."""
        ...


class SayChange(Protocol):
    """The same, and it can read a change back in two parts."""

    def __call__(
        self,
        text: str,
        *,
        on_played: Callable[[bool], None] | None = None,
        how: How | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class How:
    """The second part of a read-back: how to answer. The talk key cuts it short.

    With it, ``on_played`` is only about the first part, the change, and comes before this one is
    said. It is false if the talk key was down when the change ended: that phrase began before the
    owner had heard everything."""

    text: str
    on_over: Callable[[], None]
    """It was said, cut short, or could not be said. Not called if the change was not heard."""
    wanted: Callable[[], bool]
    """False once there is nothing left to answer. Then neither part is said."""


def instruction(talk_key: str, *, confirm_key: bool) -> str:
    return f"Hold {talk_key} and say yes{', or press the confirm key' if confirm_key else ''}."


def read_back_text(
    back: ReadBack, *, confirm_key: bool, talk_key: str = TALK_KEY, again: bool = False
) -> tuple[str, str]:
    """The change, and how to approve it."""
    how = instruction(talk_key, confirm_key=confirm_key)
    offer = f"Once more. {back.offer}" if again else back.offer
    room = MAX_SPOKEN_CHARS - len(how) - 1
    if len(offer) > room:  # the worker refuses long hand-offs
        offer = offer[: room - 3] + "..."
    return offer, how


class ApprovalCounters(Protocol):
    read_backs: int
    confirms_executed: int
    confirms_not_executed: int
    declines: int
    unclear_answers: int
    refused_no_window: int
    refused_no_push_to_talk: int
    refused_outside_window: int
    windows_expired: int


class Approver:
    def __init__(
        self,
        gate: ApprovalGate,
        confirmation: Confirmation,
        say: SayChange,
        counters: ApprovalCounters,
        *,
        clock: Callable[[], float],
        confirm_key: bool = False,
        ignore_open_mic: bool = False,
        log: ConversationLog | None = None,
        talk_key: str = TALK_KEY,
    ) -> None:
        self._talk_key = talk_key
        self.gate = gate
        self.confirmation = confirmation
        self._say = say
        self._counters = counters
        self._clock = clock
        self._confirm_key = confirm_key
        self._ignore_open_mic = ignore_open_mic
        self._hand_off: str | None = None
        """The pending id being read back or waiting, when it is a hand-off."""
        self._reading: str | None = None
        self._hinted: str | None = None
        self._runs: set[asyncio.Task[None]] = set()
        self._log = log or ConversationLog()
        self._turns: dict[str, Turn] = {}
        """The request that each unfinished change came from, for the log."""

    @property
    def running(self) -> bool:
        """An approved request is still running (an agent is working)."""
        return bool(self._runs)

    @property
    def waiting(self) -> bool:
        """A change is being read back, or waits for its answer."""
        return self._reading is not None or self.gate.pending is not None

    @property
    def turn(self) -> Turn:
        """The request whose change waits for an answer, for the log."""
        return self._turns.get(self._reading or self.gate.pending or "", Turn())

    def read_back(self, result: AgentResult) -> None:
        """Read the held proposal back from the store; the window opens when the change has
        played. If it was cut short, it is read once more.

        Which one is the worker's typed ``pending_id``. The result's text is never read
        for it: an assistant may have written that text."""
        back = None
        if result.pending_id is not None:
            back = self.confirmation.read_back(result.pending_id)
        if back is None or back.operation != result.operation:
            self._note(result.pending_id, "expired", TEXT_EXPIRED)
            return
        self._counters.read_backs += 1
        self._turns[back.pending_id] = self._log.turn
        older = self._reading or self.gate.pending
        if older is not None and older != back.pending_id:
            self._note(older, "replaced")
        self.gate.close()  # an older window must not stay open while a new write is read
        self._reading = back.pending_id
        self._hand_off = back.pending_id if back.operation == DELEGATE_TASK else None
        self._read(back)

    def _read(self, back: ReadBack, *, again: bool = False) -> None:
        pending_id = back.pending_id

        def played(ok: bool) -> None:
            if self._reading != back.pending_id:
                return  # cancelled, or replaced by a newer read-back
            if not ok and not again:
                self._note(pending_id, "cut_short")
                if (held := self.confirmation.read_back(pending_id)) is not None:
                    self._read(held, again=True)
                    return
            self._reading = None
            if ok:
                self.gate.open(back.pending_id, now=self._clock())
                self._hinted = None
                self._note(back.pending_id, "window_opened", window_s=self.gate.window_s)
            else:
                self._drop_hand_off(back.pending_id)
                self._note(back.pending_id, "unheard", TEXT_UNHEARD)

        change, how = read_back_text(
            back, confirm_key=self._confirm_key, talk_key=self._talk_key, again=again
        )
        self._note(
            pending_id, "read_back", change, on_played=played, operation=back.operation,
            how=How(
                how,
                on_over=lambda: self.gate.extend(pending_id, now=self._clock()),
                wanted=lambda: pending_id in (self._reading, self.gate.pending),
            ),
        )  # fmt: skip

    async def heard(self, heard: Heard) -> bool:
        """``True``: the phrase was an answer and is dealt with. ``False``: a new request."""
        verdict = self.gate.on_heard(heard)
        if self._reading is not None and classify(heard.text) is Answer.NO:
            verdict = Verdict(VerdictKind.DECLINE, self._reading)  # it need not be read to the end
            self._reading = None
        if verdict.kind is not VerdictKind.NOT_AN_ANSWER:
            await self._apply(verdict, heard)
            return True
        pending_id = verdict.pending_id
        if pending_id is None or pending_id != self._hand_off or not self.gate.covers(heard):
            return False
        if self._ignore_open_mic and not heard.push_to_talk:
            return False
        self.gate.close()
        self._drop_hand_off(pending_id)
        self._counters.unclear_answers += 1
        self._note(pending_id, "unclear", TEXT_UNCLEAR, heard=heard.text)
        return True

    async def confirm_key(self, at: float) -> None:
        await self._apply(self.gate.on_confirm_key(at=at))

    def tick(self) -> None:
        pending_id = self.gate.expire(now=self._clock())
        if pending_id is not None:
            self._drop_hand_off(pending_id)
            self._counters.windows_expired += 1
            self._note(pending_id, "window_closed", TEXT_WINDOW_CLOSED)

    def cancel(self) -> None:
        """The conversation ended: forget the window, and delete a held hand-off."""
        pending_id = self._reading or self.gate.pending
        if pending_id is not None:
            self._note(pending_id, "cancelled")
        self._reading = None
        self.gate.close()
        if self._hand_off is not None:
            self._drop_hand_off(self._hand_off)

    async def aclose(self) -> None:
        self.cancel()
        runs = list(self._runs)
        for run in runs:
            run.cancel()
        for run in runs:
            with contextlib.suppress(asyncio.CancelledError):
                await run

    def _drop_hand_off(self, pending_id: str) -> None:
        if pending_id == self._hand_off:
            self._hand_off = None
            self.confirmation.decline(pending_id)

    def _note(
        self,
        pending_id: str | None,
        event: str,
        text: str | None = None,
        *,
        on_played: Callable[[bool], None] | None = None,
        how: How | None = None,
        **fields: Any,
    ) -> None:
        """Log one step of an approval and say ``text``, both under its own request."""
        turn = self._turns.get(pending_id or "", self._log.turn)
        with self._log.about(turn):
            logged = f"{text} {how.text}" if how else text
            self._log.record("approval", event=event, pending_id=pending_id, text=logged, **fields)
            if text is not None:
                self._say(text, on_played=on_played, how=how)
        if event in _FINAL and pending_id is not None:
            self._turns.pop(pending_id, None)

    async def _apply(self, verdict: Verdict, heard: Heard | None = None) -> None:
        """``heard`` is the spoken answer; without one it was the confirm key."""
        pending_id = verdict.pending_id
        said: dict[str, Any] = {"by": "confirm_key"}
        if heard is not None:
            said = {"by": "talk_key" if heard.push_to_talk else "open_mic", "heard": heard.text}
        if verdict.kind is VerdictKind.REFUSED and verdict.refusal is not None:
            said["refusal"] = verdict.refusal.value
        if verdict.kind is VerdictKind.CONFIRM and pending_id is not None:
            self._hand_off = None
            self._note(pending_id, "approved", **said)
            await self._start(pending_id)
        elif verdict.kind is VerdictKind.DECLINE and pending_id is not None:
            self._hand_off = None
            self.confirmation.decline(pending_id)
            self._counters.declines += 1
            self._note(pending_id, "declined", TEXT_DECLINED, **said)
        elif verdict.refusal is Refusal.NO_WINDOW:
            self._counters.refused_no_window += 1  # a stray yes with nothing pending: silent
            if said["by"] != "open_mic":  # not for Pedro, so not in the log
                self._note(None, "refused", **said)
        elif verdict.refusal is Refusal.NO_PUSH_TO_TALK:
            self._counters.refused_no_push_to_talk += 1
            hint = None
            if self._hinted != pending_id:  # once per window, however often the TV says yes
                self._hinted = pending_id
                hint = need_key_text(self._talk_key)
            self._note(pending_id, "refused", hint, **said)
        elif verdict.refusal is Refusal.OUTSIDE_WINDOW:
            self._counters.refused_outside_window += 1
            self._note(pending_id, "refused", **said)
            if self.gate.pending is None:
                if pending_id is not None:
                    self._drop_hand_off(pending_id)
                self._note(pending_id, "window_closed", TEXT_WINDOW_CLOSED)

    async def _start(self, pending_id: str) -> None:
        """Run the confirmation. Returns when it is done or, for a hand-off, as soon as
        it is being sent: the agent can take minutes, and the owner must still be heard."""
        sending = asyncio.Event()
        run = asyncio.create_task(self._confirm(pending_id, sending))
        self._runs.add(run)
        run.add_done_callback(self._runs.discard)
        waiter = asyncio.create_task(sending.wait())
        try:
            await asyncio.wait({run, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()

    async def _confirm(self, pending_id: str, sending: asyncio.Event) -> None:
        def on_sending(text: str) -> None:
            self._note(pending_id, "sending", text)
            sending.set()

        try:
            outcome = await self.confirmation.confirm(pending_id, on_sending=on_sending)
        except Exception as exc:  # one failed approval must not stop the voice
            logger.warning("confirmation failed (%s)", type(exc).__name__)
            self._counters.confirms_not_executed += 1
            self._note(pending_id, "error", TEXT_CONFIRM_ERROR, error=type(exc).__name__)
            return
        if outcome.executed:
            self._counters.confirms_executed += 1
        else:
            self._counters.confirms_not_executed += 1
        self._note(pending_id, "ran", outcome.text, executed=outcome.executed)
