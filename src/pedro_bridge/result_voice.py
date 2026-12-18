"""Optional Moshi result voice, independent of WebSocket forwarding.

With ``approval``, a held proposal is read back and approved here exactly as in the
LFM3 loop: the same :class:`~pedro_voice.approver.Approver`, talk key and store.
Moshi's own conversation never approves anything.

Moshi is already talking, so this voice only adds what Moshi cannot know: tool
results, read-backs, refusals and hand-off notices. It says nothing while waiting (no
"Let me see."), except one line while Pi reads the email (below). It says nothing for a
``no_action`` result (chat and stray sounds are Moshi's), and nothing when the worker's
model call failed, because that transcript may have been chat too; that failure is logged
instead.

A due reminder is spoken the same way, at a pause and with Moshi ducked, or at once when
no session is open. The worker counts it as delivered when it is written to a connected
front end, so this voice is connected only while its speech works.

Moshi hears the request too and would answer it as well. So it is muted from the moment the
worker says that it has taken the request (``RequestTaken``) until the answer has been
spoken, stays muted for a while after that (``pedro_bridge.mute``), and from a read-back
until the approval is over. Every mute has a time limit. A taken request always ends in
something spoken: ``TEXT_LOST`` when the worker has nothing to say, is too slow or is gone.
A reminder answers no request, so it does not start the mute, and it waits for the answer.

With ``routing.send_or_drop`` Moshi is also held while the owner talks and until the decision
about the phrase (``pedro_bridge.hold``).

With an assistant too, an email request can be open for a minute or more while Pi reads
(``WorkerConfig.email_to_assistant``). The worker goes on with new phrases meanwhile. So Moshi
may answer one that is left to it, and is quiet again ``CHAT_S`` later. Nothing that it began to
say before that phrase is played, so never its own answer to the email request. What it chats
about is its own choice, as always.

With ``routing.one_voice`` there is no Moshi at all, and Pedro's is the only voice. The worker
takes small talk too. Everything here stays the same, except that Moshi counts as muted all the
time, and ``TEXT_DOWN`` takes the place of ``TEXT_OUTAGE``.

With one voice, an answer in the model's own words must still be the current one when it starts.
Such an answer waits while a newer phrase is undecided. If the worker answers that phrase together
with the older ones, it names them (``RequestTaken.replaces``), and their answers are not played.
For that, each phrase says which answers have not begun (``unheard``). Nothing else is ever dropped
this way. The answer of Pi comes after the reply to a newer phrase, because it takes long.

When the worker says that Pi has begun (``RequestHandedOver``), Pedro says ``TEXT_LOOKING``, once,
or for the web ``TEXT_LOOKING_UP``.
It is not the answer: the request stays open, and no mute starts or ends. It is skipped rather than
said late: when the owner says more, when the answer is there, or after ``LOOKING_S``.

When there is none, because the model or the worker is
down, Pedro says so once (``TEXT_OUTAGE``), and Moshi chats on. That request is never run or
answered later. The next decision that works ends the outage.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace

import numpy as np

from pedro_face.feed import Publisher
from pedro_protocol import (
    MAX_EARLIER,
    AgentResult,
    Notification,
    Outcome,
    RequestHandedOver,
    RequestTaken,
    UserUtterance,
)
from pedro_voice.approval import ApprovalGate, Heard
from pedro_voice.approver import TALK_KEY, Approver, How, instruction
from pedro_voice.confirmation import Confirmation
from pedro_voice.conversation import VOICE, ConversationLog, Turn
from pedro_voice.devices import Keys, Speaker, decode_wav, resample
from pedro_voice.link import SocketLink
from pedro_voice.loop import VoiceCounters
from pedro_voice.notices import Notices
from pedro_voice.speech import PhraseCache, Synthesizer
from pedro_worker.config import WorkerConfig
from pedro_worker.transcript import utc_now
from pedro_worker.worker import TEXT_MODEL_DOWN

from .hold import Hold
from .moshi import PedroState, Who, pedro_line
from .moshi_sound import Gate, MoshiSound
from .moshi_words import at_wall
from .mute import Mute
from .relay import MESSAGE, MoshiEar
from .stt import Transcript
from .timings import DECISION_GRACE_S, OUTAGE_REPEAT_S, RELAY_WAIT_S
from .vad import SAMPLE_RATE, Pcm

logger = logging.getLogger(__name__)
MAX_PENDING = 32
MAX_AGE_S = 180.0
DELEGATE_MAX_AGE_S = 300.0  # Worker deadline 180 s, plus grace for delivery and cleanup.
ACTIVITY_STALE_S = 1.0
QUEUE_SIZE = 16
ANSWER_WAIT_S = 30.0
"""How long an answer waits for a pause."""
WORKER_GRACE_S = 20.0
"""A taken request is given up this long after the worker's own limit for the model
(``reply_budget_s``), which does not count slow mail or a slow policy check."""
CHAT_S = 15.0
"""While Pi works, Moshi may talk this long after small talk."""
KEY_POLL_S = 0.02
"""How often the talk key is looked at while Pedro says how to answer a read-back."""
NEWER_FIRST_S = 12.0
"""With one voice, the longest that Pi's answer waits for the reply to a newer phrase."""
TEXT_LOOKING = "Let me look at your email."
TEXT_LOOKING_UP = "Let me look that up."
"""The same for the web."""
LOOKING_S = 2.0
"""How long that line may wait for something else that is being said."""
TEXT_OUTAGE = "Oh, looks like our agent is down. I can only chat for now."
MAX_LINES = 100
"""Lines for a client that does not take them."""
TEXT_DOWN = "Oh, looks like our agent is down."
"""The same without Moshi: then nobody can chat."""
TEXT_LOST = "Sorry, I lost that one. Could you say it again?"
TEXT_NO_REST = "Sorry, there was more to that answer, but I can't say it right now."
FIRST_CHARS = 30
"""The first part of an answer is at least this long, about 2 s of speech, and so is the rest."""
SPEECH_CHECK = "Reminder."
"""Synthesized, not played, to find out whether speech works."""


Key = tuple[str, int]
"""A session and the number of an utterance in it."""


@dataclass(slots=True)
class Pending:
    since: float
    correlation: str | None = None
    phrase: int = 0
    """Its ``ended_ms``, as ``Hold`` knows it."""

    def expired(self, now: float) -> bool:
        limit = DELEGATE_MAX_AGE_S if self.correlation is not None else MAX_AGE_S
        return now - self.since >= limit


def _answer_expiry() -> float:
    return time.monotonic() + ANSWER_WAIT_S


@dataclass(frozen=True, slots=True)
class Speech:
    session: str | None
    """``None``: a reminder, which belongs to no session."""
    text: str
    expires_at: float = field(default_factory=_answer_expiry)
    on_played: Callable[[bool], None] | None = None
    request: Key | None = None
    """The taken request that this answers."""
    turn: Turn = field(default_factory=Turn)
    written_by: str = "fixed"
    """``worker``: the worker's ``answer`` entry says which model wrote it."""
    mutes: bool = True
    """Moshi stays quiet for a while after it."""
    relay: bool = False
    """Moshi may tell it to the owner."""
    while_open: Key | None = None
    """Only said while nothing else has happened since this request."""
    how: How | None = None
    """This is a change that is read back, and this is how to answer."""


@dataclass(frozen=True, slots=True)
class Approval:
    """What the LFM3 loop approves with, for the Moshi front end."""

    gate: ApprovalGate
    confirmation: Confirmation
    keys: Keys
    confirm_key: bool = False
    talk_key: str = TALK_KEY
    """Its name, as Pedro says it."""


class ResultVoice:
    """Accept only correlated worker text and play it when observed input is quiet."""

    def __init__(
        self,
        worker: WorkerConfig,
        tts: Synthesizer,
        speaker: Speaker,
        face: Publisher | None,
        approval: Approval | None = None,
        log: ConversationLog | None = None,
        *,
        through_moshi: bool = False,
    ) -> None:
        self.through_moshi = through_moshi
        """Moshi passes on answers in the model's own words (``relay``). Off: all are aloud."""
        self.ear: MoshiEar | None = None
        self.moshi: MoshiSound | None = None
        """Of the current session: what goes to Moshi, and what comes from it."""
        self._own_words: set[Key] = set()
        self._unheard: deque[int] = deque(maxlen=MAX_EARLIER)
        """Phrases of this session whose answer has not begun to play."""
        self._replaced: set[Key] = set()
        self._spare: asyncio.Task[bytes] | None = None
        """Speech made ahead: the rest of an answer, or an answer that Moshi may not pass on."""
        self._relay_since: float | None = None
        """Moshi has the message and has not begun to pass it on."""
        self._relayed_at: float | None = None
        """When the last message ended, until the owner says something new."""
        self.log = log or ConversationLog()
        self._lines: deque[bytes] = deque(maxlen=MAX_LINES)
        self._shows = worker.show_conversation
        self.link = SocketLink(worker)  # events() only; bridge owns the utterance socket
        self.link.on_lost = self._worker_gone
        self.tts = tts
        self.speaker = speaker
        self.face = face
        self.ducking = False
        self.mute = Mute(time.monotonic)
        routing = worker.routing
        self._holds = routing.send_or_drop
        self._alone = routing.one_voice
        self._text_outage = TEXT_DOWN if self._alone else TEXT_OUTAGE
        self._looking_lines = [TEXT_LOOKING]
        if routing.web_to_assistant:
            self._looking_lines.append(TEXT_LOOKING_UP)
        self.hold = Hold(time.monotonic, decision_s=routing.decision_s + DECISION_GRACE_S)
        self._outage_said = -math.inf
        """When the line about it was last said, or ``-inf`` while decisions work."""
        self._speaking = self._talking = False
        self._stop_requested = False
        self._stop_task: asyncio.Task[None] | None = None
        self._pending: dict[Key, Pending] = {}
        self._awaiting_delivery: set[Key] = set()
        self._early: dict[Key, list[AgentResult]] = {}
        self._taken: dict[Key, float] = {}
        """Requests that mute Moshi, each until this time at the latest."""
        self._take_s = worker.routing.reply_budget_s
        self._pi_s: float | None = None
        """How long Pi may take for a job, after the model has handed it over."""
        if worker.email_to_assistant and worker.assistant is not None:
            self._pi_s = worker.assistant.deadline_s
        self._at_pi: set[Key] = set()
        """Open requests that Pi has for sure: a later phrase has been decided."""
        self._looking: Key | None = None
        """The last request that got the line about Pi, or was too late for it."""
        self._chat_until = -math.inf
        self._queue: asyncio.Queue[Speech] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._session: str | None = None
        self._busy = True
        self._activity_at = 0.0
        self._activity_invalid = False
        self._tasks: list[asyncio.Task[None]] = []
        self._reading: asyncio.Task[None] | None = None
        self._retry_s = worker.reconnect_delay_s
        self._reminding = False
        self.notices = Notices(self._remind, waiting=self._hold_reminders, log=self.log)
        self.approval_counters = VoiceCounters()
        self._keys = None if approval is None else approval.keys
        self.approver: Approver | None = None
        self._how: list[str] = []
        """Made at startup, so that it follows the change without a gap."""
        if approval is not None:
            self._how = [instruction(approval.talk_key, confirm_key=approval.confirm_key)]
            self.approver = Approver(
                approval.gate, approval.confirmation, self._say, self.approval_counters,
                clock=time.monotonic, confirm_key=approval.confirm_key, log=self.log,
                talk_key=approval.talk_key,
            )  # fmt: skip

    def moshi_state(self) -> PedroState:
        """Moshi's audio is dropped in every state but ``NORMAL``."""
        if self.ducking:
            return PedroState.SPEAKING
        if self._approving and self.push_to_talk:
            return PedroState.LISTENING
        quiet = self._alone or self._approving or self._shut or self.mute.active
        if quiet or self.hold.active:
            return PedroState.MUTED  # the mic stays on
        return PedroState.NORMAL

    def moshi_gate(self) -> Gate:
        """The same, and whether its sound may still be played later."""
        if self._relay_since is not None and not self.ducking:
            return Gate.HELD
        if self.ducking or self._approving or self._shut or self.mute.active:
            return Gate.SHUT
        return Gate.HELD if self.hold.active else Gate.OPEN

    @property
    def moshi_since(self) -> float | None:
        """What Moshi began to say before this is not played after a hold."""
        return self._relayed_at if self._relayed_at is not None else self.hold.since

    @property
    def _working(self) -> bool:
        """A taken request has not been answered aloud yet. The clock alone ends it too."""
        now = time.monotonic()
        return any(until > now for until in self._taken.values())

    @property
    def _shut(self) -> bool:
        """An open request keeps Moshi quiet. While Pi has it, a new phrase is held like any
        other, and Moshi may answer small talk."""
        now = time.monotonic()
        still_open = {k for k, until in self._taken.items() if until > now}
        if not still_open or self._pi_s is None:
            return bool(still_open)
        if not still_open <= set(self._unanswered()) - self._own_words:
            return True  # something is about to be said
        chatting = still_open <= self._at_pi and now < self._chat_until
        return not (self.hold.active or chatting)

    @property
    def _approving(self) -> bool:
        return self.approver is not None and self.approver.waiting

    @property
    def push_to_talk(self) -> bool:
        return self._keys is not None and self._keys.held

    async def heard(self, transcript: Transcript, session_started: float) -> bool:
        """``True``: the phrase answered a read-back, so it is not a request."""
        if self.approver is None:
            return False
        ended_ms = transcript.ended_ms if transcript.arrived_ms is None else transcript.arrived_ms
        ended = session_started + ended_ms / 1000
        started = ended - (transcript.ended_ms - transcript.started_ms) / 1000
        return await self.approver.heard(
            Heard(transcript.text, started, ended, transcript.push_to_talk)
        )

    def show(self, who: Who, text: str, *, more: bool = False) -> None:
        """A line for the client's terminal, when it is heard."""
        if self._shows and self._session is not None:
            self._lines.append(pedro_line(who, text, more=more))

    def take_lines(self) -> list[bytes]:
        lines = [*self._lines]
        self._lines.clear()
        return lines

    def log_heard(
        self, transcript: Transcript, session: str, session_started: float, turn: Turn, stt_ms: int
    ) -> None:
        """``turn`` is a read-back's when the phrase answered one."""
        if session == self._session:
            self.show(Who.YOU, transcript.text)
        now, wall = time.monotonic(), utc_now()
        ended_ms = transcript.ended_ms if transcript.arrived_ms is None else transcript.arrived_ms
        ended = session_started + ended_ms / 1000
        started = ended - (transcript.ended_ms - transcript.started_ms) / 1000
        with self.log.about(turn if turn.correlation_id else replace(turn, session_id=session)):
            self.log.record(
                "heard", speaker="owner", text=transcript.text,
                push_to_talk=transcript.push_to_talk, stt_ms=stt_ms,
                started=at_wall(started, now, wall), ended=at_wall(ended, now, wall),
            )  # fmt: skip

    def _say(
        self,
        text: str,
        *,
        on_played: Callable[[bool], None] | None = None,
        how: How | None = None,
    ) -> None:
        if self._session is None:
            if on_played is not None:
                on_played(False)
            return
        self._offer(Speech(self._session, text, on_played=on_played, turn=self.log.turn, how=how))

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._speak()),
            asyncio.create_task(self.status()),
        ]

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._disconnect()
        if self.approver:
            await self.approver.aclose()
        self.ducking = False
        if self.face:
            self.face.offer("stop", None)
            self.face.offer("checking", False)

    def session_start(self, session: str) -> None:
        if self.approver:
            self.approver.cancel()
        self._session = session
        self._lines.clear()
        self.mute.clear()
        self.hold.clear()
        self._speaking = False
        self._busy = True
        self._activity_at = 0.0
        self._activity_invalid = False
        self._pending.clear()
        self._awaiting_delivery.clear()
        self._early.clear()
        self._taken.clear()
        self._own_words.clear()
        self._unheard.clear()
        self._replaced.clear()
        self._at_pi.clear()
        self._chat_until = -math.inf
        self._relay_since = self._relayed_at = None

    def session_end(self, session: str) -> None:
        if self._session == session:
            if self.approver:
                self.approver.cancel()  # a hand-off nobody answered is not sent later
            self._session = None
            self.ear = self.moshi = None
            self.hold.clear()
            self._pending.clear()
            self._awaiting_delivery.clear()
            self._early.clear()
            self._taken.clear()
            self._own_words.clear()
            self._unheard.clear()
            self._replaced.clear()
            self._at_pi.clear()
            self._busy = True
            self._interrupt()
            if self.face:
                self.face.offer("checking", False)

    def activity(
        self, session: str, busy: bool, *, speaking: bool = False, talking: bool = False
    ) -> None:
        """``speaking``: the owner is, or it was a click. ``talking``: it is long enough to be
        speech. ``busy`` is also true when that is not known yet."""
        if self._session != session:
            return
        self._talking = talking
        if self._holds:
            self.hold.talking(talking)
        if speaking and not self._speaking:
            self.mute.phrase_started()
        self._speaking = speaking
        if self._activity_invalid:
            return
        self._busy = busy
        self._activity_at = time.monotonic()
        if busy:
            self._interrupt()

    def phrase_ended(self, session: str, phrase: int = 0, at: float | None = None) -> None:
        """The owner said something new (or answered a read-back, which ends nothing yet).
        ``phrase`` is its ``ended_ms``, and ``at`` the time of its last sound."""
        if self._session != session:
            return
        self._relayed_at = None
        if self._holds and at is not None:
            self.hold.ended(phrase, at=at)
        if not self._approving:
            self.mute.phrase_ended()

    def phrase_settled(self, session: str, phrase: int) -> None:
        """Nobody has to decide about it: no words, or an answer to a read-back."""
        if self._session == session:
            self.hold.settled(phrase)

    def invalidate_activity(self) -> None:
        """Lost audio makes subsequent pause detection unreliable for this session."""
        self._activity_invalid = True
        self._busy = True
        self._interrupt()

    def _interrupt(self) -> None:
        if self.speaker.playing and not self._stop_requested:
            self._stop_requested = True
            self._stop_task = asyncio.create_task(self._stop_speaker())

    async def _stop_speaker(self) -> None:
        try:
            await asyncio.to_thread(self.speaker.stop)
        except Exception as exc:
            logger.warning("result voice stop failed (%s)", type(exc).__name__)

    def unheard(self, session: str, seq: int) -> tuple[int, ...]:
        """For the worker, when this phrase goes to it. Nothing begins until it is decided."""
        if not self._alone or session != self._session:
            return ()
        before = tuple(self._unheard)
        self._unheard.append(seq)
        return before

    def _heard(self, key: Key | None) -> None:
        """Its answer begins, or it needs none."""
        if key is not None and key[0] == self._session and key[1] in self._unheard:
            self._unheard.remove(key[1])

    def _replace(self, key: Key) -> None:
        if key in self._own_words:
            self._replaced.add(key)
            self._heard(key)
            self._pending.pop(key, None)
            self._taken.pop(key, None)
            self._own_words.discard(key)

    def _undecided_newer(self, item: Speech) -> bool:
        own = item.written_by == "worker" and item.request in self._own_words
        own = own or item.how is not None  # it may be a no
        return self._alone and own and self.hold.active

    async def _newer_first(self, item: Speech) -> Speech:
        """Pi's answer was asked for a while ago. What the owner said since then is answered
        first: otherwise this would sound like the reply to it."""
        key = item.request
        pis = self._alone and self._pi_s is not None and item.written_by == "worker"
        if not pis or key is None or key in self._own_words:
            return item
        until = time.monotonic() + NEWER_FIRST_S
        waited = False
        while time.monotonic() < until and not self._gone_away(item):
            now = time.monotonic()
            newer = any(k[1] > key[1] and self._taken.get(k, now) > now for k in self._own_words)
            if not newer and not self.hold.active:
                break
            waited = True
            if not self._queue.empty():
                await self._say_next(self._queue.get_nowait())
            else:
                await asyncio.sleep(0.05)
        return replace(item, expires_at=_answer_expiry()) if waited else item

    def reserve(self, utterance: UserUtterance) -> None:
        if self._session == utterance.session_id and len(self._pending) < MAX_PENDING:
            key = (utterance.session_id, utterance.seq)
            self._pending[key] = Pending(time.monotonic(), phrase=utterance.ended_ms)
            self._awaiting_delivery.add(key)
            if utterance.ended_ms == self.hold.phrase:
                self.hold.asked()

    def delivered(self, utterance: UserUtterance, sent: bool) -> None:
        key = (utterance.session_id, utterance.seq)
        if key not in self._awaiting_delivery:
            return
        self._awaiting_delivery.discard(key)
        early = self._early.pop(key, [])
        if not sent:
            self._undecided(key)
            return
        # No "Let me see.": Moshi is already answering out loud.
        for result in early:
            with self.log.about(Turn(result.correlation_id, *key)):
                self.result(result)

    def taken(self, event: RequestTaken) -> None:
        """The worker is going to answer, so Moshi must not."""
        key = (event.session_id, event.utterance_seq)
        if self._alone:
            for seq in event.replaces:
                self._replace((event.session_id, seq))
        if key in self._pending:
            wait_s = self._take_s + WORKER_GRACE_S
            if event.own_words:
                self._own_words.add(key)
            elif self._pi_s is not None:
                wait_s += self._pi_s
            self._taken[key] = time.monotonic() + wait_s
            self._earlier_at_pi(key)
            self._decided(key)

    def handed_over(self, event: RequestHandedOver) -> None:
        """Pi has begun with it, and that takes a while."""
        key = (event.session_id, event.utterance_seq)
        if self._pi_s is None or key == self._looking or key not in self._unanswered():
            return
        self._looking = key
        self._offer(
            Speech(
                key[0], TEXT_LOOKING_UP if event.web else TEXT_LOOKING,
                time.monotonic() + LOOKING_S,
                turn=Turn("", *key), mutes=False, while_open=key,
            )
        )  # fmt: skip

    def _still_looking(self, key: Key) -> bool:
        """No answer, and not a word from the owner since."""
        newer = key in self._at_pi or self.hold.active
        return key in self._unanswered() and self._pause() and not newer

    def _earlier_at_pi(self, key: Key) -> None:
        """The worker's model takes one phrase at a time. So when it has decided about this
        one, it has handed over every earlier one that is still open."""
        if self._pi_s is not None:
            self._at_pi = {k for k in self._unanswered() if k[1] < key[1]} - self._own_words

    def _let_chat(self, key: Key) -> None:
        self._earlier_at_pi(key)
        self._chat_until = time.monotonic() + CHAT_S

    def _with_model(self, key: Key) -> bool:
        """The worker's model may still be busy with this open request."""
        if self._pi_s is None or key in self._own_words:
            return True
        handed_over = self._taken[key] - self._pi_s - WORKER_GRACE_S
        return key not in self._at_pi and time.monotonic() < handed_over

    def _decided(self, key: Key) -> None:
        self._outage_said = -math.inf
        self.hold.settled(self._pending[key].phrase)

    def _undecided(self, key: Key) -> None:
        """Nobody will do or answer it, also not later. Say that once, and let Moshi chat."""
        pending = self._pending.pop(key, None)
        self._awaiting_delivery.discard(key)
        self._early.pop(key, None)
        self._taken.pop(key, None)
        self._heard(key)
        if pending is None or not self._holds:
            return
        self._let_chat(key)
        if time.monotonic() - self._outage_said >= OUTAGE_REPEAT_S:
            self._say_outage(key)
        self.hold.settled(pending.phrase)

    def _say_outage(self, key: Key) -> None:
        self._outage_said = time.monotonic()
        speech = Speech(key[0], self._text_outage, request=key, turn=Turn("", *key), mutes=False)
        self._taken[key] = speech.expires_at  # Moshi is quiet until it was said
        self._offer(speech)

    def _check_hold(self) -> None:
        """Too long without a decision."""
        if self.hold.phrase is None:
            return
        if any(self._with_model(k) for k in self._unanswered()):
            self.hold.asked()  # the worker does one thing at a time
        elif self.hold.late:
            waiting = [k for k, p in self._pending.items() if p.phrase == self.hold.phrase]
            logger.warning("no decision in time for a phrase; Moshi goes on")
            for key in waiting:
                self._undecided(key)
            self.hold.phrase = None  # without a transcript there was nothing to decide

    def _give_up(self, key: Key) -> None:
        """No result will come, or it comes too late to be spoken."""
        del self._pending[key]
        self._awaiting_delivery.discard(key)
        self._early.pop(key, None)
        if self._holds:
            self._say_outage(key)
        else:
            self._answer(key, TEXT_LOST)

    def _unanswered(self) -> list[Key]:
        """Taken, and without any result yet. (A started hand-off has had one.)"""
        return [k for k in self._taken if k in self._pending and not self._pending[k].correlation]

    def _worker_gone(self) -> None:
        for key in self._unanswered():
            logger.warning("the worker went away during a request")
            self._give_up(key)

    def _answer(self, key: Key, text: str, *, relay: bool = False) -> None:
        """Say it. For a taken request Moshi stays muted until then."""
        turn = self.log.turn if self.log.turn.session_id else Turn("", *key)
        by = "fixed" if text == TEXT_LOST else "worker"
        relay = relay and self.through_moshi
        speech = Speech(key[0], text, request=key, turn=turn, written_by=by, relay=relay)
        if key in self._taken:
            self._taken[key] = speech.expires_at
        self._offer(speech)

    def result(self, result: AgentResult) -> None:
        key = (result.session_id, result.utterance_seq)
        if key in self._awaiting_delivery:
            early = self._early.setdefault(key, [])
            if len(early) < 2:
                early.append(result)
            return
        pending = self._pending.get(key)
        now = time.monotonic()
        if pending is None:
            return
        if self._expired(key, pending, now):
            del self._pending[key]
            return
        if result.outcome is Outcome.STARTED:
            if pending.correlation is not None or result.operation != "delegate_task":
                return
            pending.correlation = result.correlation_id
            pending.since = now
        else:
            if pending.correlation is not None and (
                result.correlation_id != pending.correlation
                or result.operation != "delegate_task"
                or result.outcome not in (Outcome.EXECUTED, Outcome.FAILED)
            ):
                return
            del self._pending[key]
        if _model_call_failed(result) and self._holds:
            if key in self._taken:  # Moshi was muted for it, so something must be said
                self._say_outage(key)
            else:
                self._pending[key] = pending
                self._undecided(key)
            return
        if self._holds:
            self._outage_said = -math.inf
            self.hold.settled(pending.phrase)
        if key in self._taken:
            silent = result.outcome is Outcome.NO_ACTION or _model_call_failed(result)
            if silent or not result.text:
                self._answer(key, TEXT_LOST)
                return
        # Moshi handles small talk and stray sounds: no answer and no fallback here.
        if result.outcome is Outcome.NO_ACTION:
            self._heard(key)
            self._let_chat(key)
            return
        if _model_call_failed(result):
            # Chat or a request? We cannot tell, so do not talk over Moshi.
            logger.warning("worker model call failed for a transcript; staying silent")
            return
        if result.outcome is Outcome.NEEDS_CONFIRMATION and self.approver:
            self._heard(key)
            self.approver.read_back(result)
            if self._taken.pop(key, None) is not None:
                self.mute.spoke()  # also when it has expired, and is only said to have
            return
        # Without approval it stays held: the worker's text says how to confirm it.
        if result.text:
            relay = key in self._own_words and result.outcome is Outcome.EXECUTED
            self._answer(key, result.text, relay=relay and result.operation is None)

    def _expired(self, key: Key, pending: Pending, now: float) -> bool:
        """Pi's deadline can be longer than other requests are kept."""
        at_pi = self._pi_s is not None and self._taken.get(key, now) > now
        return pending.expired(now) and not at_pi

    def _offer(self, speech: Speech) -> None:
        try:
            self._queue.put_nowait(speech)
        except asyncio.QueueFull:
            if speech.request is not None:
                self._taken.pop(speech.request, None)
            if speech.on_played is not None:
                speech.on_played(False)

    def notification(self, notification: Notification) -> None:
        self.notices.receive(notification)

    def _hold_reminders(self) -> bool:
        """One at a time, so a full queue drops none, and never before an answer or during
        an approval."""
        busy = self._approving or self._working or self.hold.active
        return self._reminding or self._queue.full() or busy

    def _remind(self, text: str, *, on_played: Callable[[bool], None] | None = None) -> None:
        def played(ok: bool) -> None:
            self._reminding = False
            if on_played is not None:
                on_played(ok)

        self._reminding = True
        self._offer(Speech(None, text, math.inf, played, turn=self.log.turn, written_by="reminder"))

    async def _read(self) -> None:
        async for event in self.link.events():
            if isinstance(event, Notification):
                self.notification(event)
            elif isinstance(event, RequestTaken):
                self.taken(event)
            elif isinstance(event, RequestHandedOver):
                self.handed_over(event)
            else:
                turn = Turn(event.correlation_id, event.session_id, event.utterance_seq)
                with self.log.about(turn):
                    self.log.record(
                        "result", outcome=event.outcome.value, operation=event.operation,
                        pending_id=event.pending_id, text=event.text,
                    )  # fmt: skip
                    self.result(event)

    async def _disconnect(self) -> None:
        if self._reading is not None:
            self._reading.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reading
            self._reading = None

    async def _speech_works(self) -> bool:
        try:
            if isinstance(self.tts, PhraseCache):  # so that they need nobody when needed
                await self.tts.warm([self._text_outage, TEXT_NO_REST])
                with contextlib.suppress(Exception):
                    await self.tts.warm(self._how)
                if self._pi_s is not None:
                    with contextlib.suppress(Exception):  # Pedro can do without it
                        await self.tts.warm(self._looking_lines)
            await self.tts.synthesize(SPEECH_CHECK)
        except Exception:
            return False
        return True

    async def _connect(self) -> None:
        """Be connected to the worker exactly when speech works; wait until it does."""
        if not await self._speech_works():
            logger.warning("speech does not work; not connected to the worker until it does")
            await self._disconnect()
            while not await self._speech_works():  # noqa: ASYNC110 - polls a server
                await asyncio.sleep(self._retry_s)
        if self._reading is None:
            self._reading = asyncio.create_task(self._read())

    async def _synthesize(self, text: str) -> bytes:
        try:
            return await self.tts.synthesize(text)
        except Exception:
            await self._connect()
            return await self.tts.synthesize(text)

    async def _make_rest(self, text: str) -> bytes:
        try:
            return await self.tts.synthesize(text)
        except Exception:
            return await self.tts.synthesize(text)

    def _gone_away(self, item: Speech) -> bool:
        return item.session is not None and item.session != self._session

    def _gone(self, item: Speech) -> bool:
        late = item.while_open is not None and not self._still_looking(item.while_open)
        replaced = item.request in self._replaced and item.written_by == "worker"
        late = late or replaced or (item.how is not None and not item.how.wanted())
        return late or self._gone_away(item) or time.monotonic() >= item.expires_at

    def _pause(self) -> bool:
        fresh = time.monotonic() - self._activity_at <= ACTIVITY_STALE_S
        return self._session is None or (not self._busy and fresh)

    async def _answers_first(self) -> None:
        """A reminder can wait and an answer cannot, so say every answer until there is a
        pause with none left. The queue never holds a second reminder."""
        while True:
            if not self._queue.empty():
                await self._say_next(self._queue.get_nowait())
            elif self._pause() and not (self._approving or self._working or self.hold.active):
                return
            else:
                await asyncio.sleep(0.05)

    def _renew_answers(self) -> None:
        """What was queued while a reminder played gets its full time from now."""
        for _ in range(self._queue.qsize()):
            item = self._queue.get_nowait()
            if item.while_open is None:
                item = replace(item, expires_at=_answer_expiry())
            self._queue.put_nowait(item)

    async def _speak(self) -> None:
        await self._connect()
        while True:
            await self._say_next(await self._queue.get())

    async def _say_next(self, item: Speech) -> None:
        played, error, relayed = False, None, False
        started: float | None = None
        item = await self._newer_first(item)
        asked, tts_ms = time.monotonic(), 0
        try:
            if self._gone(item):
                return
            if item.relay and await self._relay(item):
                relayed = True
                return
            text, rest = item.text, ""
            if item.written_by == "worker" and item.on_played is None and self._spare is None:
                text, rest = first_sentence(item.text)
            if item.how is not None:
                self._spare = asyncio.create_task(self._make_rest(item.how.text))
                wav = await self._synthesize(text)
            elif item.while_open is not None:  # no second try: the answer must not wait for it
                async with asyncio.timeout(LOOKING_S):
                    wav = await self.tts.synthesize(text)
            else:
                wav = await (self._spare or self._synthesize(text))
            if rest:  # not ``_synthesize``: that one waits until speech works again
                self._spare = asyncio.create_task(self._make_rest(rest))
            tts_ms = round((time.monotonic() - asked) * 1000)
            if item.session is None:
                await self._answers_first()
            while not self._gone(item) and (  # noqa: ASYNC110 - freshness polling
                not self._pause()
                or self._undecided_newer(item)
                or (item.how is not None and self.push_to_talk)  # it would be cut short again
            ):
                await asyncio.sleep(0.05)
            if self._gone(item):
                return
            if self._stop_task is not None:
                await self._stop_task
                self._stop_task = None
            if self._gone(item):
                return
            self._heard(item.request)
            self._stop_requested = False
            self.ducking = True
            started = time.monotonic()
            try:
                self.show(Who.PEDRO, text)
                played = await self._play(item, wav)
                started = getattr(self.speaker, "started_at", None) or started
                if item.how is not None:
                    played = played and not self.push_to_talk
                    self._log_spoken(item, played, None, tts_ms, started)
                    if item.on_played is not None:
                        item.on_played(played)
                    if played:
                        await self._explain(item, item.how)
                    return
                if rest and played and self._spare is not None:
                    played = False  # until the rest has been said too
                    said = rest
                    try:
                        wav = await self._spare
                    except Exception as exc:
                        error = type(exc).__name__
                        logger.warning("the rest of an answer could not be made (%s)", error)
                        wav, said = await self.tts.synthesize(TEXT_NO_REST), TEXT_NO_REST
                    if not self._stop_requested and not self._busy and not self._gone_away(item):
                        self.show(Who.PEDRO, said, more=True)
                        played = await self._play(item, wav) and error is None
            finally:
                self.ducking = False
                if self.face:
                    self.face.offer("stop", None)
                if item.session is None:
                    self._renew_answers()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = type(exc).__name__
            logger.warning("result voice failed (%s)", error)
        finally:
            if self._spare is not None:
                self._spare.cancel()
                self._spare = None
            if item.request in self._replaced and started is None:
                error = "replaced by a newer answer"
            told = item.how is not None and started is not None and error is None
            if not relayed and not told:
                self._log_spoken(item, played, error, tts_ms, started)
            if item.request is not None:
                self._taken.pop(item.request, None)
                self._own_words.discard(item.request)
            if item.on_played is not None and not told:
                item.on_played(played)

    async def _explain(self, item: Speech, how: How) -> None:
        """Say how to answer, until the talk key goes down. The change itself has been heard, so
        nothing that goes wrong here may undo that."""
        played, error, started = False, None, None
        try:
            assert self._spare is not None
            wav = await self._spare
            if not self.push_to_talk and how.wanted() and not self._gone_away(item):
                self.show(Who.PEDRO, how.text, more=True)
                started = time.monotonic()
                playing = asyncio.create_task(self._play(item, wav))
                try:
                    while not playing.done():
                        if self.push_to_talk:
                            self._interrupt()
                        await asyncio.wait({playing}, timeout=KEY_POLL_S)
                    played = playing.result()
                finally:
                    playing.cancel()
        except Exception as exc:
            error = type(exc).__name__
            logger.warning("how to answer a read-back could not be said (%s)", error)
        finally:
            how.on_over()
        self._log_spoken(replace(item, text=how.text), played, error, 0, started)

    async def _play(self, item: Speech, wav: bytes) -> bool:
        if self.face:
            self.face.offer("wav", wav)
        played = await self.speaker.play(wav)
        if item.mutes and item.session is not None and item.session == self._session:
            self.mute.spoke()  # also when the owner cut it short; never for a reminder
        return played

    async def _relay(self, item: Speech) -> bool:
        """Have Moshi say it. ``False``: it did not begin to, so it must be said aloud."""
        ear, moshi = self.ear, self.moshi
        if ear is None or moshi is None:
            return False
        message = MESSAGE.format(answer=item.text)
        pcm = _speech_pcm(await self._synthesize(message))
        while not self._gone(item) and not self._pause():  # noqa: ASYNC110 - freshness polling
            await asyncio.sleep(0.05)
        if self._gone(item):
            return False
        began = time.monotonic()
        self._spare = asyncio.create_task(self._synthesize(item.text))
        telling = asyncio.create_task(ear.tell(pcm))
        end, outcome = None, "not told"
        try:
            while not telling.done() and not self._talking:
                await asyncio.wait({telling}, timeout=0.04)
            if not telling.done():
                outcome = "the owner spoke"
                return True  # as when an answer is cut short
            if (end := telling.result()) is None:
                return False
            self._relayed_at = self._relay_since = end
            outcome = "not passed on"
            while time.monotonic() < end + RELAY_WAIT_S:
                if item.session != self._session or self._talking:
                    outcome = "the owner spoke"
                    return True
                if moshi.began(end):
                    outcome = "Moshi began to speak"
                    return True
                await asyncio.sleep(0.04)
            return False
        finally:
            telling.cancel()
            self._relay_since = None
            now, wall = time.monotonic(), utc_now()
            with self.log.about(item.turn):
                self.log.record(
                    "private", speaker="pedro to moshi", voice=VOICE, text=message,
                    heard="private", outcome=outcome, started=at_wall(began, now, wall),
                    ended=at_wall(end or now, now, wall),
                )  # fmt: skip

    def _log_spoken(
        self,
        item: Speech,
        played: bool,
        error: str | None,
        tts_ms: int,
        started: float | None,
    ) -> None:
        """When the sound really started and stopped. ``played`` is false if it was cut short."""
        now, wall = time.monotonic(), utc_now()
        sound: dict[str, object] = {"play_ms": None}
        if started is not None:
            sound = {
                "started": at_wall(started, now, wall), "ended": at_wall(now, now, wall),
                "play_ms": round((now - started) * 1000),
            }  # fmt: skip
        with self.log.about(item.turn):
            self.log.record(
                "spoken", speaker="pedro", voice=VOICE, written_by=item.written_by,
                text=item.text, played=played, error=error,
                tts_ms=tts_ms, **sound,
            )  # fmt: skip

    async def status(self) -> None:
        """Keep every time limit, and refresh the face. An error must not end that: nothing would
        ever be given up or closed again, without a word."""
        while True:
            try:
                await self._tick()
            except Exception as exc:
                logger.error("a check of the result voice failed (%s)", type(exc).__name__)
            await asyncio.sleep(0.25)

    async def _tick(self) -> None:
        self._check_hold()
        now = time.monotonic()
        for key in self._unanswered():
            if self._taken[key] <= now:
                logger.warning("the worker took a request and did not answer in time")
                self._give_up(key)
        self._pending = {
            key: item for key, item in self._pending.items() if not self._expired(key, item, now)
        }
        running = False
        if self.approver and self._keys:
            self.approver.tick()
            for at in self._keys.take_confirm_presses():
                await self.approver.confirm_key(at)
            running = self.approver.running
            if self._approving:
                self.mute.spoke()  # no gap between the answer and the spoken outcome
        self.notices.release()
        if self.face:
            self.face.offer("checking", bool(self._pending) or running)


def first_sentence(text: str) -> tuple[str, str]:
    """The first sentence, and the rest. It is said while the rest is made, so it must be long
    enough for that: a short one takes the next one with it."""
    for end in re.finditer(r"[.!?](?=\s+[A-Z])", text):
        if end.end() >= FIRST_CHARS and len(text) - end.end() >= FIRST_CHARS:
            return text[: end.end()], text[end.end() :].strip()
    return text, ""


def _speech_pcm(wav: bytes) -> Pcm:
    samples, rate = decode_wav(wav)
    return np.asarray(resample(samples, rate, SAMPLE_RATE), dtype=np.float32)


def _model_call_failed(result: AgentResult) -> bool:
    """The worker's fixed answer when its model could not be reached (no operation chosen)."""
    return (
        result.outcome is Outcome.FAILED
        and result.operation is None
        and result.text == TEXT_MODEL_DOWN
    )
