"""The voice loop: microphone → phrases → speech-to-text → worker → spoken result.

1. A finished phrase is transcribed on this Mac (LFM3-Audio, loopback).
2. A yes or a no goes to the approval gate (``pedro_voice.approver``). While a
   hand-off waits for its yes, any other phrase is an unclear answer: nothing is
   sent to the agent. Otherwise it is a request: it goes to the worker as a
   ``UserUtterance``. Only the face shows that at once.
3. The worker asks the brain (remote, text only) and answers with an
   ``AgentResult``. Pedro speaks it at the next pause in the owner's speech.
4. A held write (``needs_confirmation``) is read back from the stored
   proposal. The approval window opens only once the read-back has played to
   the end, and only push-to-talk or the confirm key can approve it.
5. No answer yet: one short waiting phrase after ``ack_after_s`` (``ACK_PHRASES``,
   in turn), "still working on it" after ``slow_after_s`` and another such phrase
   every ``still_every_s`` (``SLOW_PHRASES``), and "I didn't get an
   answer in time, so I did nothing" after ``give_up_s``. A quicker answer is
   spoken on its own. There is no fallback brain.
6. A due reminder or scheduled run arrives as a ``Notification`` and is spoken at
   the next pause, but never during an approval (``pedro_voice.notices``).

Spoken results are worker text or sanitized no-tool model answers; writes still
use the read-back from ``offer_text()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from pedro_bridge.vad import Pcm
from pedro_face.feed import Publisher
from pedro_protocol import (
    MAX_UTTERANCE_TEXT_BYTES,
    AgentResult,
    EncodeError,
    Notification,
    Outcome,
    UserUtterance,
)

from .approval import ApprovalGate, Heard
from .approver import (
    TALK_KEY,
    TEXT_CONFIRM_ERROR,
    TEXT_DECLINED,
    TEXT_EXPIRED,
    TEXT_NEED_PTT,
    TEXT_UNCLEAR,
    TEXT_UNHEARD,
    TEXT_WINDOW_CLOSED,
    Approver,
    How,
    read_back_text,
)
from .capture import Phrase, Segmenter
from .config import TimingConfig
from .confirmation import Confirmation
from .conversation import VOICE, ConversationLog, Turn
from .devices import Keys, Microphone, Speaker
from .link import WorkerLink
from .notices import Notices
from .speech import Synthesizer, Transcriber, clean_for_speech

logger = logging.getLogger(__name__)

__all__ = [
    "ACK_PHRASES",
    "SLOW_PHRASES",
    "TEXT_ACK",
    "TEXT_DECLINED",
    "TEXT_EXPIRED",
    "TEXT_GAVE_UP",
    "TEXT_NEED_PTT",
    "TEXT_NO_ACTION",
    "TEXT_SLOW",
    "TEXT_UNCLEAR",
    "TEXT_UNHEARD",
    "TEXT_WINDOW_CLOSED",
    "TEXT_WORKER_DOWN",
    "VoiceCounters",
    "VoiceLoop",
    "read_back_text",
]

TEXT_ACK = "Let me see."
"""The first waiting phrase, and the only one Moshi mode says."""
ACK_PHRASES = (TEXT_ACK, "One sec.", "Hmm, let me think.", "Give me a moment.")
"""Said in this order, one per slow request, so the same one never plays twice in a row."""
TEXT_SLOW = "Still working on it."
SLOW_PHRASES = (TEXT_SLOW, "This one's taking a bit.", "Still on it.", "I'm not done yet.")
"""Said in this order during one long run, the first after ``slow_after_s``."""
TEXT_GAVE_UP = "I didn't get an answer in time, so I did nothing."
TEXT_WORKER_DOWN = "I can't take requests right now, so I did nothing."
TEXT_NO_ACTION = "I didn't find anything to do for that."

FIXED_PHRASES = (
    *ACK_PHRASES,
    *SLOW_PHRASES,
    TEXT_GAVE_UP,
    TEXT_WORKER_DOWN,
    TEXT_EXPIRED,
    TEXT_NEED_PTT,
    TEXT_WINDOW_CLOSED,
    TEXT_DECLINED,
    TEXT_UNHEARD,
    TEXT_UNCLEAR,
    TEXT_CONFIRM_ERROR,
    TEXT_NO_ACTION,
)
"""Synthesized once at start, so a waiting phrase plays without waiting on TTS."""

PHRASE_QUEUE = 8
TICK_S = 0.1
PAUSE_POLL_S = 0.05


@dataclass
class VoiceCounters:
    phrases: int = 0
    push_to_talk_phrases: int = 0
    phrases_dropped: int = 0
    empty_transcripts: int = 0
    requests_sent: int = 0
    requests_unsent: int = 0
    requests_ignored: int = 0
    results: int = 0
    results_late: int = 0
    notifications: int = 0
    slow_notices: int = 0
    gave_up: int = 0
    read_backs: int = 0
    confirms_executed: int = 0
    confirms_not_executed: int = 0
    declines: int = 0
    unclear_answers: int = 0
    refused_no_window: int = 0
    refused_no_push_to_talk: int = 0
    refused_outside_window: int = 0
    windows_expired: int = 0
    tts_failures: int = 0
    barge_ins: int = 0


@dataclass
class _InFlight:
    sent_at: float
    ack_said: bool = False
    slow_said: int = 0
    slow_at: float = 0.0
    """When the last "still working on it" phrase was said."""
    delegate_correlation: str | None = None


@dataclass
class _Say:
    text: str
    on_played: Callable[[bool], None] | None = None
    waiting_on: int | None = None
    """A waiting phrase for this request: not said once the request is answered."""
    turn: Turn = field(default_factory=Turn)
    queued_at: float = 0.0
    how: How | None = None


@dataclass
class VoiceLoop:
    link: WorkerLink
    confirmation: Confirmation
    transcriber: Transcriber
    tts: Synthesizer
    speaker: Speaker
    keys: Keys
    segmenter: Segmenter
    gate: ApprovalGate
    timing: TimingConfig
    brain_host: str
    face: Publisher | None = None
    confirm_key: bool = False
    talk_key: str = TALK_KEY
    requests_need_push_to_talk: bool = True
    clock: Callable[[], float] = time.monotonic
    session_id: str = field(default_factory=lambda: f"voice-{secrets.token_hex(4)}")
    counters: VoiceCounters = field(default_factory=VoiceCounters)
    log: ConversationLog = field(default_factory=ConversationLog)

    def __post_init__(self) -> None:
        self._speech: asyncio.Queue[_Say] = asyncio.Queue()
        self._phrases: asyncio.Queue[Phrase] = asyncio.Queue(maxsize=PHRASE_QUEUE)
        self._in_flight: dict[int, _InFlight] = {}
        self._seq = 0
        self._acks = itertools.cycle(ACK_PHRASES)
        self._t0 = self.clock()
        self.approver = Approver(
            self.gate,
            self.confirmation,
            self.say,
            self.counters,
            clock=self.clock,
            confirm_key=self.confirm_key,
            talk_key=self.talk_key,
            ignore_open_mic=self.requests_need_push_to_talk,
            log=self.log,
        )
        self.notices = Notices(self.say, waiting=lambda: self.approver.waiting, log=self.log)

    # Running ---------------------------------------------------------------------------

    async def run(self, mic: Microphone, stop: asyncio.Event) -> None:
        tasks = [
            asyncio.create_task(self._capture(mic)),
            asyncio.create_task(self._transcribe_loop()),
            asyncio.create_task(self._results_loop()),
            asyncio.create_task(self._speak_loop()),
            asyncio.create_task(self._tick_loop()),
        ]
        try:
            await stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await self.approver.aclose()

    async def _capture(self, mic: Microphone) -> None:
        async for pcm, at in mic.frames():
            await self.feed(pcm, at)

    async def feed(self, pcm: Pcm, at: float) -> None:
        """One microphone block. Push-to-talk going down stops Pedro mid-sentence."""
        held = self.keys.held
        if held and self.speaker.playing:
            self.speaker.stop()
            self.counters.barge_ins += 1
        for phrase in self.segmenter.feed(pcm, at_s=at, ptt=held, muted=self.speaker.playing):
            self.counters.phrases += 1
            self.counters.push_to_talk_phrases += phrase.push_to_talk
            try:
                self._phrases.put_nowait(phrase)
            except asyncio.QueueFull:
                self.counters.phrases_dropped += 1

        if self.face:
            self.face.offer("listening", self.segmenter.busy or held)

    async def _transcribe_loop(self) -> None:
        while True:
            await self.transcribe_next()

    async def transcribe_next(self) -> None:
        phrase = await self._phrases.get()
        t0 = self.clock()
        text = await self.transcriber.transcribe(phrase.pcm)
        stt_ms = _between(t0, self.clock())
        if not text:
            self.counters.empty_transcripts += 1
            return
        heard = Heard(text, phrase.started_s, phrase.ended_s, phrase.push_to_talk)
        await self.handle_heard(heard, stt_ms=stt_ms)

    async def _results_loop(self) -> None:
        async for event in self.link.events():
            if isinstance(event, Notification):
                self.handle_notification(event)
            elif isinstance(event, AgentResult):
                await self.handle_result(event)

    async def _tick_loop(self) -> None:
        while True:
            await self.tick()
            await asyncio.sleep(TICK_S)

    # Decisions -------------------------------------------------------------------------

    async def handle_heard(self, heard: Heard, *, stt_ms: int | None = None) -> None:
        if not await self.approver.heard(heard):
            await self._request(heard, stt_ms)

    async def _request(self, heard: Heard, stt_ms: int | None) -> None:
        if self.requests_need_push_to_talk and not heard.push_to_talk:
            self.counters.requests_ignored += 1
            return
        self._seq += 1
        started = self._ms(heard.started_s)
        utterance = UserUtterance(
            session_id=self.session_id,
            seq=self._seq,
            started_ms=started,
            ended_ms=max(started, self._ms(heard.ended_s)),
            text=_cap(heard.text),
            source=self.transcriber.source,
        )
        try:
            sent = await self.link.send(utterance)
        except EncodeError:
            sent = False
        with self.log.about(self._turn(utterance.seq)):
            self.log.record(
                "heard", speaker="owner", text=heard.text,
                push_to_talk=heard.push_to_talk, sent=sent,
                started_ms=utterance.started_ms, ended_ms=utterance.ended_ms, stt_ms=stt_ms,
            )  # fmt: skip
            if not sent:
                self.counters.requests_unsent += 1
                self.say(TEXT_WORKER_DOWN)
                return
        self.counters.requests_sent += 1
        self._in_flight[self._seq] = _InFlight(self.clock())

    async def handle_result(self, result: AgentResult) -> None:
        flight = self._accept(result)
        with self.log.about(Turn(result.correlation_id, result.session_id, result.utterance_seq)):
            self.log.record(
                "result", outcome=result.outcome.value, operation=result.operation,
                pending_id=result.pending_id, text=result.text, dropped=flight is None,
                answered_ms=None if flight is None else _between(flight.sent_at, self.clock()),
            )  # fmt: skip
            if flight is None:
                self.counters.results_late += 1
                return
            self.counters.results += 1
            if result.outcome is Outcome.NEEDS_CONFIRMATION:
                self.approver.read_back(result)
                return
            text = result.text or (TEXT_NO_ACTION if result.outcome is Outcome.NO_ACTION else "")
            if text:
                self.say(text)

    def _accept(self, result: AgentResult) -> _InFlight | None:
        """The request that ``result`` answers. ``None``: already given up on (the owner was
        told nothing was done), not ours, or not the answer this hand-off may have."""
        flight = self._in_flight.get(result.utterance_seq)
        if flight is None or result.session_id != self.session_id:
            return None
        if result.outcome is Outcome.STARTED:
            if flight.delegate_correlation is not None or result.operation != "delegate_task":
                return None
            flight.delegate_correlation = result.correlation_id
            return flight
        if flight.delegate_correlation is not None and (
            result.correlation_id != flight.delegate_correlation
            or result.operation != "delegate_task"
            or result.outcome not in (Outcome.EXECUTED, Outcome.FAILED)
        ):
            return None
        del self._in_flight[result.utterance_seq]
        return flight

    def handle_notification(self, notification: Notification) -> None:
        if self.notices.receive(notification):
            self.counters.notifications += 1

    async def tick(self) -> None:
        now = self.clock()
        if self.face:
            self.face.offer("checking", bool(self._in_flight) or self.approver.running)
        self.approver.tick()
        for seq, flight in list(self._in_flight.items()):
            if flight.delegate_correlation is not None:
                continue  # The worker owns the delegate timeout and sends its final outcome.
            age = now - flight.sent_at
            if age >= self.timing.give_up_s:
                del self._in_flight[seq]
                self.counters.gave_up += 1
                logger.warning("no answer from the brain on %s; gave up", self.brain_host)
                with self.log.about(self._turn(seq)):
                    self.say(TEXT_GAVE_UP)
            elif self._slow_again(flight, now):
                phrase = SLOW_PHRASES[flight.slow_said % len(SLOW_PHRASES)]
                flight.ack_said = True
                flight.slow_said += 1
                flight.slow_at = now
                self.counters.slow_notices += 1
                self._say_waiting(phrase, seq)
            elif age >= self.timing.ack_after_s and not flight.ack_said:
                flight.ack_said = True
                self._say_waiting(next(self._acks), seq)
        for at in self.keys.take_confirm_presses():
            await self.approver.confirm_key(at)
        self.notices.release()

    def _slow_again(self, flight: _InFlight, now: float) -> bool:
        if not flight.slow_said:
            return now - flight.sent_at >= self.timing.slow_after_s
        return now - flight.slow_at >= self.timing.still_every_s

    # Speaking ------------------------------------------------------------------------------

    def say(
        self,
        text: str,
        *,
        on_played: Callable[[bool], None] | None = None,
        how: How | None = None,
    ) -> None:
        self._speech.put_nowait(
            _Say(text, on_played, turn=self.log.turn, queued_at=self.clock(), how=how)
        )

    def _say_waiting(self, text: str, seq: int) -> None:
        self._speech.put_nowait(
            _Say(text, waiting_on=seq, turn=self._turn(seq), queued_at=self.clock())
        )

    async def _speak_loop(self) -> None:
        while True:
            item = await self._speech.get()
            try:
                await self._speak(item)
            finally:
                self._speech.task_done()

    async def flush_speech(self) -> None:
        """Speak everything queued, in order (the test seam; ``run`` uses ``_speak_loop``)."""
        while not self._speech.empty():
            item = self._speech.get_nowait()
            try:
                await self._speak(item)
            finally:
                self._speech.task_done()

    async def _speak(self, item: _Say) -> None:
        waited = 0.0
        while (self.segmenter.busy or self.keys.held) and waited < self.timing.pause_wait_max_s:
            await asyncio.sleep(PAUSE_POLL_S)  # speak at a pause, not over the owner
            waited += PAUSE_POLL_S
        if item.waiting_on is not None and item.waiting_on not in self._in_flight:
            return
        if item.how is not None and not item.how.wanted():
            return
        times = [self.clock()]
        ok, error = False, None
        try:
            wav = await self.tts.synthesize(item.text)
            times.append(self.clock())
        except Exception as exc:
            error = type(exc).__name__
            self.counters.tts_failures += 1
            logger.warning("text-to-speech failed: %s", error)
        else:
            if self.face:
                self.face.offer("wav", wav)
            try:
                ok = await self.speaker.play(wav)
            except Exception as exc:
                error = type(exc).__name__
                logger.warning("playback failed (%s); continuing", error)
            finally:
                if self.face:
                    self.face.offer("stop", None)
        if item.how is not None:
            ok = ok and not self.keys.held
        self._log_spoken(item, ok, error, times)
        if item.on_played is not None:
            item.on_played(ok)
        if item.how is not None and ok:  # ``feed`` stops it when the talk key goes down
            over = item.how.on_over
            await self._speak(_Say(item.how.text, lambda _: over(), None, item.turn, self.clock()))

    def _log_spoken(self, item: _Say, ok: bool, error: str | None, times: list[float]) -> None:
        """``times``: when speech synthesis started and, if it worked, ended."""
        times = [item.queued_at, *times, self.clock()]
        waited, tts, *play = (_between(a, b) for a, b in itertools.pairwise(times))
        with self.log.about(item.turn):
            self.log.record(
                "spoken", speaker="pedro", voice=VOICE, text=clean_for_speech(item.text),
                played=ok, error=error,
                waited_ms=waited, tts_ms=tts, play_ms=play[0] if play else None,
            )  # fmt: skip

    def _turn(self, seq: int) -> Turn:
        """A request whose result, and so its correlation id, has not arrived."""
        return Turn(session_id=self.session_id, seq=seq)

    def _ms(self, at: float) -> int:
        return max(0, int((at - self._t0) * 1000))


def _between(start: float, end: float) -> int:
    return round((end - start) * 1000)


def _cap(text: str) -> str:
    raw = text.encode()
    if len(raw) <= MAX_UTTERANCE_TEXT_BYTES:
        return text
    return raw[:MAX_UTTERANCE_TEXT_BYTES].decode(errors="ignore")
