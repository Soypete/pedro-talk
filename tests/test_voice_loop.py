"""The voice loop with fake audio, scripted speech and a real worker and store.

The worker is Step 08's ``Worker`` with a scripted model and a scripted Kei;
confirmation is Step 06's ``confirm_command`` on the worker's own store.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np
import pytest

from pedro_bridge.vad import Pcm, VadConfig
from pedro_protocol import (
    AgentResult,
    Outcome,
    SttSource,
    UserUtterance,
    WorkerEvent,
)
from pedro_voice.approval import ApprovalGate, Heard
from pedro_voice.capture import Segmenter
from pedro_voice.config import TimingConfig
from pedro_voice.confirmation import StoreConfirmation
from pedro_voice.loop import (
    SLOW_PHRASES,
    TEXT_ACK,
    TEXT_DECLINED,
    TEXT_EXPIRED,
    TEXT_GAVE_UP,
    TEXT_NEED_PTT,
    TEXT_SLOW,
    TEXT_UNHEARD,
    TEXT_WINDOW_CLOSED,
    TEXT_WORKER_DOWN,
    VoiceLoop,
)
from pedro_worker.confirm import TEXT_CONFIRM_DENIED
from pedro_worker.policy import build_evaluator
from pedro_worker.worker import TEXT_MODEL_DOWN, Worker

from .test_worker import make
from .voice_fakes import (
    BLOCK_S,
    FakeClock,
    FakeSpeaker,
    ScriptedKeys,
    ScriptedTranscriber,
    ScriptedTts,
    blocks,
    silence,
    tone,
    typed,
)
from .worker_fakes import SCHEDULE_3PM, ScriptedKei, ScriptedModel

EMAIL_3PM = "check my email every day at 3pm"
CREATED = "Saved as wf-1: your email summary every day at 15:00."
READ_BACK = (
    "I can set up a workflow that reads your email summary every day at 15:00.",
    "Hold the talk key and say yes.",
)


@dataclass
class FakeLink:
    """Hands each utterance to a real ``Worker`` (or drops it when ``down``)."""

    worker: Worker | None = None
    down: bool = False
    sent: list[UserUtterance] = field(default_factory=list)

    async def send(self, utterance: UserUtterance) -> bool:
        if self.down:
            return False
        self.sent.append(utterance)
        return True

    async def events(self) -> AsyncIterator[WorkerEvent]:
        await asyncio.Event().wait()
        yield  # type: ignore[misc]  # pragma: no cover


@dataclass
class Rig:
    loop: VoiceLoop
    link: FakeLink
    worker: Worker
    kei: ScriptedKei
    clock: FakeClock
    keys: ScriptedKeys
    speaker: FakeSpeaker
    tts: ScriptedTts
    stt: ScriptedTranscriber

    @property
    def said(self) -> list[str]:
        return self.speaker.played

    async def ask(
        self, text: str = "check my email every day at 3pm", *, ptt: bool = False
    ) -> None:
        """The owner makes a request; the worker answers; Pedro speaks."""
        start = self.clock.now
        await self.loop.handle_heard(Heard(text, start, start + 1.5, push_to_talk=ptt))
        await self.loop.flush_speech()
        if self.link.sent:
            result = await self.worker.handle(self.link.sent[-1])
            await self.loop.handle_result(result)
            await self.loop.flush_speech()

    async def hear(self, text: str, *, after: float = 1.0, length: float = 0.6, ptt: bool) -> None:
        start = self.clock.now + after
        self.clock.now = start + length
        await self.loop.handle_heard(Heard(text, start, start + length, push_to_talk=ptt))
        await self.loop.flush_speech()


def rig(
    root: Path,
    *,
    answer: object = SCHEDULE_3PM,
    model_fails: bool = False,
    tts: ScriptedTts | None = None,
    needs_ptt: bool = False,
    confirm_key: bool = False,
) -> Rig:
    kei = ScriptedKei()
    model = ScriptedModel(answer, fail=model_fails)
    worker = typed(make(root, model, kei))
    clock = FakeClock()
    keys = ScriptedKeys(clock)
    speaker = FakeSpeaker(clock)
    scripted_tts = tts or ScriptedTts()
    stt = ScriptedTranscriber([])
    link = FakeLink(worker)
    evaluator = build_evaluator(worker.config.kei, "pedro-realtime", client=kei)
    loop = VoiceLoop(
        link=link,
        confirmation=StoreConfirmation(worker.config, evaluator=evaluator),
        transcriber=_Source(stt),
        tts=scripted_tts,
        speaker=speaker,
        keys=keys,
        segmenter=Segmenter(VadConfig(silence_gap_ms=300)),
        gate=ApprovalGate(window_s=10.0),
        timing=TimingConfig(),
        brain_host="pedrogpt",
        confirm_key=confirm_key,
        requests_need_push_to_talk=needs_ptt,
        clock=clock,
        session_id="voice-test",
    )
    return Rig(loop, link, worker, kei, clock, keys, speaker, scripted_tts, stt)


@dataclass
class _Source:
    inner: ScriptedTranscriber

    @property
    def source(self) -> SttSource:
        return SttSource.FIXTURE

    async def transcribe(self, pcm: Pcm) -> str | None:
        return await self.inner.transcribe(pcm)


def kei_tools(r: Rig) -> list[str]:
    return [c["tool"] for c in r.kei.calls]


# Requests, the acknowledgement and the spoken result -------------------------------------------


async def test_a_request_is_sent_as_text_and_nothing_is_said_yet(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard("what's on my calendar", 1.0, 2.0, push_to_talk=False))
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said == []
    [sent] = r.link.sent
    assert (sent.session_id, sent.seq, sent.text) == ("voice-test", 1, "what's on my calendar")


async def wait(r: Rig, seconds: float) -> None:
    """The loop's own tick while the brain works. The speaker moves the clock too, so
    nothing is played until ``flush_speech``."""
    for _ in range(round(seconds * 10)):
        r.clock.now += 0.1
        await r.loop.tick()


JOKE = AgentResult("voice-test", 1, "c", None, Outcome.NO_ACTION, "A joke.")


async def test_an_answer_before_ack_after_s_is_the_only_thing_said(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard("tell a joke", 1.0, 2.0, push_to_talk=True))
    await wait(r, 1.4)
    await r.loop.handle_result(JOKE)
    await wait(r, 10)
    await r.loop.flush_speech()
    assert r.said == ["A joke."]


async def test_an_answer_after_ack_after_s_follows_one_waiting_phrase(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard("tell a joke", 1.0, 2.0, push_to_talk=True))
    await wait(r, 4.1)
    await r.loop.flush_speech()
    await r.loop.handle_result(JOKE)
    await r.loop.flush_speech()
    assert r.said == [TEXT_ACK, "A joke."]


async def test_no_answer_by_slow_after_s_is_a_waiting_phrase_then_still_working(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard("tell a joke", 1.0, 2.0, push_to_talk=True))
    await wait(r, 7)
    await r.loop.flush_speech()
    assert r.said == [TEXT_ACK, TEXT_SLOW]


async def test_a_long_run_gets_a_different_phrase_every_still_every_s(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard("summarize my mail", 1.0, 2.0, push_to_talk=True))
    await wait(r, 90)
    await r.loop.flush_speech()
    # At 1.5 s, then 6, 26, 46, 66 and 86 s.
    assert r.said == [TEXT_ACK, *SLOW_PHRASES, TEXT_SLOW]
    assert len(set(SLOW_PHRASES)) == 4
    assert r.loop.counters.slow_notices == 5
    await r.loop.handle_result(JOKE)
    await wait(r, 30)
    await r.loop.flush_speech()
    assert r.said[-1] == "A joke."  # nothing more once it has answered


async def test_a_waiting_phrase_is_dropped_when_the_answer_is_already_there(root: Path) -> None:
    """Queued while the owner was talking: "Still working on it." would be untrue now."""
    r = rig(root)
    await r.loop.handle_heard(Heard("tell a joke", 1.0, 2.0, push_to_talk=True))
    await wait(r, 7)
    await r.loop.handle_result(JOKE)
    await r.loop.flush_speech()
    assert r.said == ["A joke."]


async def test_a_late_tick_says_still_working_and_no_waiting_phrase_after_it(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard("tell a joke", 1.0, 2.0, push_to_talk=True))
    r.clock.now += 7.0  # the loop was busy: no tick between 0 and 7 s
    await wait(r, 1)
    await r.loop.flush_speech()
    assert r.said == [TEXT_SLOW]


async def test_a_held_write_is_read_back_from_the_store(root: Path) -> None:
    r = rig(root)
    await r.ask()
    assert r.said == [*READ_BACK]
    assert "pedro-worker confirm" not in " ".join(r.said)  # the terminal hint is not spoken
    assert r.loop.gate.pending is not None


HINT = "To confirm, run: pedro-worker confirm "


async def test_an_id_in_the_text_is_not_a_held_change(root: Path) -> None:
    """The store holds the change, and the text names it. Only the typed field counts."""
    r = rig(root)
    await r.loop.handle_heard(Heard(EMAIL_3PM, 1.0, 2.0, push_to_talk=True))
    held = await r.worker.handle(r.link.sent[-1])
    assert held.text.endswith(f"{HINT}{held.pending_id}")
    await r.loop.handle_result(replace(held, pending_id=None))
    await r.loop.flush_speech()
    assert r.said == [TEXT_EXPIRED]
    assert r.loop.gate.pending is None
    await r.hear("yes", ptt=True)
    assert r.worker.store.active() == []


async def test_the_typed_id_wins_over_the_text(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard(EMAIL_3PM, 1.0, 2.0, push_to_talk=True))
    held = await r.worker.handle(r.link.sent[-1])
    await r.loop.handle_result(replace(held, text=f"{HINT}p-00000000"))
    await r.loop.flush_speech()
    assert r.said == [*READ_BACK]
    assert r.loop.gate.pending == held.pending_id


async def test_the_worker_down_is_said_and_nothing_is_pending(root: Path) -> None:
    r = rig(root)
    r.link.down = True
    await r.ask()
    assert r.said == [TEXT_WORKER_DOWN]
    assert r.loop.counters.requests_unsent == 1


async def test_an_unreachable_brain_is_said_and_nothing_is_done(root: Path) -> None:
    r = rig(root, model_fails=True)
    await r.ask()
    assert r.said == [TEXT_MODEL_DOWN]
    assert r.worker.store.active() == []
    assert r.loop.gate.pending is None


async def test_a_slow_brain_gets_one_still_working_then_a_give_up(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard(EMAIL_3PM, 1.0, 2.0, push_to_talk=False))
    for _ in range(3):
        r.clock.now += 3.0
        await r.loop.tick()
    await r.loop.flush_speech()
    r.clock.now += 100.0
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said == [TEXT_ACK, TEXT_SLOW, TEXT_GAVE_UP]
    # The worker's answer arrives after Pedro said nothing was done: it is dropped.
    late = await r.worker.handle(r.link.sent[-1])
    await r.loop.handle_result(late)
    await r.loop.flush_speech()
    assert r.said[-1] == TEXT_GAVE_UP
    assert r.loop.gate.pending is None
    assert r.loop.counters.results_late == 1


# The one way a spoken yes approves ------------------------------------------------------------


async def test_yes_with_push_to_talk_confirms_through_step_06(root: Path) -> None:
    r = rig(root)
    await r.ask()
    await r.hear("yes", ptt=True)
    assert r.said[-1] == CREATED
    assert [i.id for i in r.worker.store.active()] == ["wf-1"]
    assert kei_tools(r) == ["schedule_workflow", "schedule_workflow"]  # Kei asked again


# Owner-listed refusals ----------------------------------------------------------------------


async def test_yes_without_push_to_talk_never_confirms(root: Path) -> None:
    r = rig(root)
    await r.ask()
    await r.hear("yes", ptt=False)
    assert r.said[-1] == TEXT_NEED_PTT
    assert r.worker.store.active() == []
    assert kei_tools(r) == ["schedule_workflow"]  # confirmation never ran
    await r.hear("yes", ptt=True)  # still open: the owner can do it properly
    assert r.said[-1] == CREATED


async def test_yes_from_transcript_text_never_confirms(root: Path) -> None:
    """A 'yes' that reaches the worker as text is just a request; nothing confirms it."""
    r = rig(root)
    await r.ask()
    r.worker.model = ScriptedModel(None)  # the brain proposes nothing for "yes"
    text_only = UserUtterance("voice-test", 99, 0, 10, "yes", SttSource.FIXTURE)
    result = await r.worker.handle(text_only)
    assert result.outcome is Outcome.NO_ACTION
    # The worker's own text says "confirm"; results never reach the gate.
    held = AgentResult("voice-test", 1, "c0", "schedule_workflow", Outcome.EXECUTED, "yes confirm")
    await r.loop.handle_result(held)
    assert r.worker.store.active() == []
    assert r.loop.counters.confirms_executed == 0


async def test_yes_after_the_window_never_confirms(root: Path) -> None:
    r = rig(root)
    await r.ask()
    r.clock.now += 10.5
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said[-1] == TEXT_WINDOW_CLOSED
    await r.hear("yes", ptt=True)
    assert r.said[-1] == TEXT_WINDOW_CLOSED  # nothing new said for a stray yes
    assert r.worker.store.active() == []
    assert r.loop.counters.refused_no_window == 1


async def test_tv_audio_saying_yes_never_confirms(root: Path) -> None:
    """Scripted TV: the sponsor read and two bare yeses on the open mic, through capture."""
    r = rig(root)
    await r.ask()
    r.stt.texts = ["Say yes to this offer today!", "yes", "yes"]
    tv = np.concatenate([tone(1.2), silence(0.6), tone(0.4), silence(0.6), tone(0.4), silence(0.6)])
    for block in blocks(tv):
        await r.loop.feed(block, r.clock.now)
        r.clock.now += BLOCK_S
    while not r.loop._phrases.empty():
        await r.loop.transcribe_next()
    await r.loop.flush_speech()
    assert r.loop.counters.push_to_talk_phrases == 0
    assert r.loop.counters.refused_no_push_to_talk == 2
    assert r.said.count(TEXT_NEED_PTT) == 1  # hinted once, not on every yes
    assert r.worker.store.active() == []
    # The sponsor sentence was not an answer, so it went to the brain as a request.
    assert [u.text for u in r.link.sent][-1] == "Say yes to this offer today!"


async def test_owner_push_to_talk_yes_over_the_tv_confirms(root: Path) -> None:
    r = rig(root)
    await r.ask()
    r.stt.texts = ["yes"]
    start = r.clock.now + 1.0
    r.keys.held_during = [(start, start + 0.8)]
    r.clock.now = start - 0.2
    for block in blocks(np.concatenate([tone(1.0), silence(0.4)])):
        await r.loop.feed(block, r.clock.now)
        r.clock.now += BLOCK_S
    await r.loop.transcribe_next()
    await r.loop.flush_speech()
    assert r.loop.counters.push_to_talk_phrases == 1
    assert r.said[-1] == CREATED


async def test_pedros_own_read_back_is_not_heard(root: Path) -> None:
    r = rig(root)
    r.speaker.playing = True  # the read-back is playing through the speaker
    for block in blocks(np.concatenate([tone(1.0), silence(1.0)])):
        await r.loop.feed(block, r.clock.now)
        r.clock.now += BLOCK_S
    assert r.loop.counters.phrases == 0


async def test_an_unheard_read_back_never_opens_the_window(root: Path) -> None:
    r = rig(root, tts=ScriptedTts(fail_on=lambda t: "I can set up" in t))
    await r.ask()
    assert r.loop.gate.pending is None
    assert r.said[-1] == TEXT_UNHEARD
    await r.hear("yes", ptt=True)
    assert r.worker.store.active() == []


class Press:
    """The talk key goes down while one of the sounds plays, and is up again after one look."""

    def __init__(self, speaker: FakeSpeaker, during: str) -> None:
        self.down, self.at = False, 0.0
        play = speaker.play

        async def pressed(wav: bytes) -> bool:
            ok = await play(wav)
            if wav.decode() != during or self.at:
                return ok
            self.down, self.at = True, speaker.clock.now - 0.1
            return during != READ_BACK[1]  # ``feed`` stops the instruction

        speaker.play = pressed  # type: ignore[method-assign]

    @property
    def held(self) -> bool:
        down, self.down = self.down, False
        return down

    def take_confirm_presses(self) -> list[float]:
        return []


@pytest.mark.parametrize("part", [0, 1])
async def test_a_press_before_the_change_is_read_voids_it_and_after_it_counts(
    root: Path, part: int
) -> None:
    r = rig(root)
    r.loop.keys = press = Press(r.speaker, READ_BACK[part])
    await r.ask()
    await r.loop.handle_heard(Heard("yes", press.at, r.clock.now + 0.3, push_to_talk=True))
    await r.loop.flush_speech()
    if part == 0:
        assert r.said == [READ_BACK[0], f"Once more. {READ_BACK[0]}", READ_BACK[1]]
        assert r.worker.store.active() == []
        assert r.loop.gate.pending is not None
    else:
        assert r.said == [*READ_BACK, CREATED]
        assert len(r.worker.store.active()) == 1


# Other answers --------------------------------------------------------------------------------


async def test_no_declines_and_deletes_the_pending_write(root: Path) -> None:
    r = rig(root)
    await r.ask()
    pid = r.loop.gate.pending
    assert pid is not None
    await r.hear("no", ptt=False)
    assert r.said[-1] == TEXT_DECLINED
    assert r.loop.confirmation.read_back(pid) is None
    assert r.worker.store.active() == []


async def test_kei_denying_at_confirm_time_is_said(root: Path) -> None:
    r = rig(root)
    await r.ask()
    r.kei.answer = {"decision": "deny", "reason": "permit removed"}
    await r.hear("yes", ptt=True)
    assert r.said[-1] == TEXT_CONFIRM_DENIED
    assert r.worker.store.active() == []


async def test_confirm_key_inside_the_window_confirms(root: Path) -> None:
    r = rig(root, confirm_key=True)
    await r.ask()
    assert "or press the confirm key" in r.said[-1]
    r.keys.confirm_presses = [r.clock.now + 2.0]
    r.clock.now += 2.0
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said[-1] == CREATED


async def test_confirm_key_after_the_window_does_nothing(root: Path) -> None:
    r = rig(root, confirm_key=True)
    await r.ask()
    r.keys.confirm_presses = [r.clock.now + 12.0]
    r.clock.now += 12.0
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.worker.store.active() == []
    assert r.said[-1] == TEXT_WINDOW_CLOSED


async def test_an_expired_pending_is_said_not_read_back(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard(EMAIL_3PM, 1.0, 2.0, push_to_talk=False))
    result = await r.worker.handle(r.link.sent[-1])
    pid = result.text.rsplit(" ", 1)[-1]
    r.worker.store.delete_pending(pid)
    await r.loop.handle_result(result)
    await r.loop.flush_speech()
    assert r.said == [TEXT_EXPIRED]
    assert r.loop.gate.pending is None


async def test_open_mic_speech_is_not_a_request_by_default(root: Path) -> None:
    assert VoiceLoop.requests_need_push_to_talk
    r = rig(root, needs_ptt=VoiceLoop.requests_need_push_to_talk)
    await r.loop.handle_heard(Heard("check my email", 1.0, 2.0, push_to_talk=False))
    assert r.link.sent == []
    await r.loop.handle_heard(Heard("check my email", 3.0, 4.0, push_to_talk=True))
    assert len(r.link.sent) == 1


async def test_push_to_talk_stops_pedro_mid_sentence(root: Path) -> None:
    r = rig(root)
    r.speaker.playing = True
    r.keys.held_during = [(r.clock.now, r.clock.now + 1.0)]
    await r.loop.feed(tone(BLOCK_S), r.clock.now)
    assert r.speaker.stopped == 1
    assert r.loop.counters.barge_ins == 1


async def test_delegate_started_and_final_after_170_seconds(root: Path) -> None:
    import queue

    from pedro_face.feed import Publisher

    r = rig(root)
    face = Publisher.__new__(Publisher)
    face.queue = queue.Queue(maxsize=32)
    r.loop.face = face
    await r.loop.handle_heard(Heard("ask the agent", r.clock.now, r.clock.now + 0.1, True))
    await r.loop.flush_speech()
    started = AgentResult(
        "voice-test",
        1,
        "delegate-c",
        "delegate_task",
        Outcome.STARTED,
        "On it, I asked the podcast-inbox agent.",
    )
    final = AgentResult(
        "voice-test",
        1,
        "delegate-c",
        "delegate_task",
        Outcome.EXECUTED,
        "The podcast-inbox agent finished with 1 result.",
    )
    await r.loop.handle_result(started)
    await r.loop.handle_result(
        AgentResult("other", 1, "delegate-c", "delegate_task", Outcome.EXECUTED, "bad")
    )
    await r.loop.handle_result(
        AgentResult("voice-test", 1, "wrong", "delegate_task", Outcome.EXECUTED, "bad")
    )
    await r.loop.handle_result(
        AgentResult(
            "voice-test", 1, "delegate-c", "delegate_task", Outcome.NEEDS_CONFIRMATION, "bad"
        )
    )
    r.clock.now += 170
    await r.loop.tick()
    assert ("checking", True) in list(face.queue.queue)
    assert r.loop.counters.gave_up == 0
    await r.loop.handle_result(final)
    await r.loop.handle_result(final)
    await r.loop.flush_speech()
    await r.loop.tick()
    assert ("checking", False) in list(face.queue.queue)
    assert r.said == [started.text, final.text]
    assert r.loop.counters.results_late == 4


async def test_no_tool_model_answer_is_spoken(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard("tell a joke", r.clock.now, r.clock.now + 0.2, True))
    await r.loop.flush_speech()
    await r.loop.handle_result(
        AgentResult("voice-test", 1, "c", None, Outcome.NO_ACTION, "A joke.")
    )
    await r.loop.flush_speech()
    assert r.said == ["A joke."]


async def test_playback_error_does_not_kill_speech_loop(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    r = rig(root)
    original = r.speaker.play
    count = 0

    async def flaky(wav: bytes) -> bool:
        nonlocal count
        count += 1
        if count == 1:
            raise OSError("synthetic device error")
        return await original(wav)

    r.speaker.play = flaky  # type: ignore[method-assign]
    r.loop.say("first")
    r.loop.say("second")
    await r.loop.flush_speech()
    assert r.said == ["second"]
    assert "playback" in caplog.text
