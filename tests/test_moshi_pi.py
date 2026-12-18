"""Moshi while Pi reads the email: silent about the request, and back for new small talk."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

import pedro_bridge.result_voice as rv
from pedro_bridge.moshi import PedroState
from pedro_bridge.moshi_sound import Gate
from pedro_bridge.result_voice import TEXT_LOOKING, TEXT_OUTAGE, ResultVoice, first_sentence
from pedro_protocol import AgentResult, Outcome, RequestHandedOver, RequestTaken
from pedro_voice.speech import PhraseCache
from pedro_worker.config import AssistantConfig, RoutingConfig
from pedro_worker.send_or_drop import ASK_ASSISTANT
from pedro_worker.worker import TEXT_ONLY_EMAIL

from .helpers import eventually
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_first_sentence import ANSWER, HEAD, REST, SlowRest
from .test_moshi_log import opened
from .test_moshi_result_voice import FakeSpeaker, FakeTts
from .test_moshi_waits import DOWN, DROPPED, Session
from .worker_fakes import config

SAID = (Outcome.EXECUTED, "Ada wrote.")


@contextlib.asynccontextmanager
async def session(
    root: Path,
    speaker: Any = None,
    tts: Any = None,
    *,
    pi: bool = True,
    deadline_s: float = 95.0,
    **routing: Any,
) -> AsyncIterator[Session]:
    assistant = AssistantConfig(openshell_config=root / "o.json", deadline_s=deadline_s)
    worker = config(root).model_copy(
        update={"routing": RoutingConfig(send_or_drop=True, **routing),
                "assistant": assistant if pi else None}
    )  # fmt: skip
    voice = ResultVoice(worker, tts or FakeTts(), speaker or Speaker(), None)
    voice.session_start(SESSION)
    voice.start()

    async def quiet() -> None:
        while True:
            voice.activity(SESSION, False)
            await asyncio.sleep(0.1)

    listening = asyncio.create_task(quiet())
    try:
        yield Session(voice)
    finally:
        listening.cancel()
        await voice.close()


def take(s: Session, *, own_words: bool = False) -> int:
    seq = s.say()
    s.voice.taken(RequestTaken(SESSION, seq, own_words))
    return seq


# How long the bridge waits ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pi", "own_words", "wait_s"), [(True, False, 125), (True, True, 30), (False, False, 30)]
)
async def test_the_wait_follows_pis_deadline_only_for_a_job_in_this_mode(
    root: Path, pi: bool, own_words: bool, wait_s: int
) -> None:
    async with session(root, pi=pi) as s:
        key = (SESSION, take(s, own_words=own_words))
        assert s.voice._taken[key] - time.monotonic() == pytest.approx(wait_s, abs=1)


async def test_a_late_answer_is_spoken_also_with_a_long_deadline(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rv, "MAX_AGE_S", 0.1)  # shorter than the deadline, as with 600 s
    speaker = Speaker()
    async with session(root, speaker) as s:
        seq = take(s)
        await asyncio.sleep(0.5)
        s.result(seq, *SAID)
        await eventually(lambda: speaker.spoken == [SAID[1]])


async def test_after_the_wait_the_owner_is_told(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rv, "WORKER_GRACE_S", -10.0)  # cancels the model's budget of 10 s
    speaker = Speaker()
    async with session(root, speaker, deadline_s=0.2) as s:
        take(s)
        await eventually(lambda: speaker.spoken == [TEXT_OUTAGE])


# Moshi meanwhile ------------------------------------------------------------------------------


async def test_moshi_is_silent_until_the_owner_chats(root: Path) -> None:
    async with session(root) as s:
        mail = take(s)
        await asyncio.sleep(0.4)
        assert s.voice.moshi_gate() is Gate.SHUT  # nothing about the email is ever played
        chat = s.say()
        assert s.voice.moshi_gate() is Gate.HELD  # its reply to the chat begins now
        assert s.voice.moshi_state() is PedroState.MUTED
        s.result(chat, *DROPPED)
        assert s.voice.moshi_gate() is Gate.OPEN
        assert s.voice.moshi_state() is PedroState.NORMAL
        since = s.voice.moshi_since
        assert since is not None
        assert since > time.monotonic() - 1.2  # only what it began to say after this phrase
        s.result(mail, *SAID)
        assert s.voice.moshi_gate() is Gate.SHUT  # no word between the answer and its sound


async def test_moshi_goes_quiet_again_after_the_chat(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rv, "CHAT_S", 0.2)
    async with session(root) as s:
        take(s)
        s.result(s.say(), *DROPPED)
        assert s.voice.moshi_gate() is Gate.OPEN
        await asyncio.sleep(0.3)
        assert s.voice.moshi_gate() is Gate.SHUT
        s.result(s.say(), *DROPPED)
        assert s.voice.moshi_gate() is Gate.OPEN


async def test_a_question_meanwhile_is_pedros_and_moshi_stays_quiet(root: Path) -> None:
    speaker = FakeSpeaker()
    async with session(root, speaker) as s:
        take(s)
        question = take(s, own_words=True)
        assert s.voice.moshi_gate() is Gate.SHUT
        s.result(question, Outcome.EXECUTED, "Five meters.")
        await asyncio.wait_for(speaker.started.wait(), 1)
        speaker.release.set()
        await eventually(lambda: not s.voice.ducking)
        assert s.voice.moshi_gate() is Gate.SHUT
        assert speaker.spoken == ["Five meters."]


async def test_a_sound_without_words_does_not_bring_moshi_back(root: Path) -> None:
    async with session(root) as s:
        take(s)
        s.voice.activity(SESSION, True, speaking=True, talking=True)
        s.voice.activity(SESSION, False)
        s.voice.phrase_ended(SESSION, 9000, time.monotonic())
        s.voice.phrase_settled(SESSION, 9000)
        assert s.voice.moshi_gate() is Gate.SHUT


async def test_in_the_other_modes_an_open_request_still_shuts_moshi(root: Path) -> None:
    async with session(root, pi=False) as s:
        take(s)
        chat = s.say()
        assert s.voice.moshi_gate() is Gate.SHUT
        s.result(chat, *DROPPED)
        assert s.voice.moshi_gate() is Gate.SHUT


async def test_a_phrase_without_a_decision_does_not_wait_for_pi(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker decides while Pi works. So no decision means that the model is down."""
    monkeypatch.setattr(rv, "DECISION_GRACE_S", 0.1)
    speaker = Speaker()
    async with session(root, speaker, decision_s=0.1, reply_budget_s=0.3) as s:
        mail = take(s)
        await asyncio.sleep(0.4)
        s.say()
        await eventually(lambda: speaker.spoken == [TEXT_OUTAGE])
        s.result(mail, *SAID)
        await eventually(lambda: speaker.spoken == [TEXT_OUTAGE, SAID[1]])


async def test_moshi_may_chat_when_the_model_is_down_and_pi_still_works(root: Path) -> None:
    speaker = Speaker()
    async with session(root, speaker) as s:
        take(s)
        s.result(s.say(), *DOWN)
        await eventually(lambda: speaker.spoken == [TEXT_OUTAGE])
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)  # as the line says


# An answer in two parts --------------------------------------------------------------------------


async def test_pis_answer_in_two_parts_ends_an_open_chat(root: Path) -> None:
    speaker, tts = Speaker(), SlowRest()
    async with session(root, speaker, tts) as s:
        mail = take(s)
        s.result(s.say(), *DROPPED)
        assert s.voice.moshi_gate() is Gate.OPEN
        s.voice.result(AgentResult(SESSION, mail, "c-1", ASK_ASSISTANT, Outcome.EXECUTED, ANSWER))
        assert s.voice.moshi_gate() is Gate.SHUT
        await eventually(lambda: speaker.spoken == [HEAD])
        assert s.voice.moshi_gate() is Gate.SHUT  # also between the parts
        tts.go.set()
        await eventually(lambda: speaker.spoken == [HEAD, REST])
        await eventually(lambda: not s.voice.ducking)
        assert s.voice.moshi_gate() is Gate.SHUT  # the chat from before does not go on


def test_what_was_not_done_is_split_off_whole() -> None:
    text = f"Ada says that the mic check moved to four. {TEXT_ONLY_EMAIL}"
    assert first_sentence(text) == ("Ada says that the mic check moved to four.", TEXT_ONLY_EMAIL)


# The short line while Pi works -------------------------------------------------------------------


def hand_over(s: Session, seq: int) -> None:
    s.voice.handed_over(RequestHandedOver(SESSION, seq))


async def quiet_for(s: Session) -> None:
    """The owner has been quiet long enough, and the voice has had time to speak."""
    await asyncio.sleep(0.4)
    assert not s.voice.ducking


async def test_the_line_is_said_once_and_the_request_stays_open(root: Path) -> None:
    speaker = FakeSpeaker()
    async with session(root, speaker) as s:
        s.voice.log, path = opened(root)
        mail = take(s)
        until = s.voice._taken[SESSION, mail]
        await asyncio.sleep(0.15)
        hand_over(s, mail)
        await asyncio.wait_for(speaker.started.wait(), 1)
        assert s.voice.moshi_state() is PedroState.SPEAKING
        speaker.release.set()
        await eventually(lambda: not s.voice.ducking)
        hand_over(s, mail)
        await quiet_for(s)
        assert speaker.spoken == [TEXT_LOOKING]
        assert s.voice._taken[SESSION, mail] == until  # the long wait goes on
        assert not s.voice.mute.active
        assert s.voice.moshi_gate() is Gate.SHUT
        chat = s.say()
        s.result(chat, *DROPPED)
        assert s.voice.moshi_gate() is Gate.OPEN  # small talk as before
        s.result(mail, *SAID)
        await eventually(lambda: speaker.spoken == [TEXT_LOOKING, SAID[1]])
        await eventually(lambda: s.voice.mute.active)
        log = [json.loads(x) for x in path.read_text().splitlines()]
    line = log[0]
    assert (line["text"], line["written_by"], line["played"]) == (TEXT_LOOKING, "fixed", True)
    assert (line["session_id"], line["seq"]) == (SESSION, mail)
    assert line["started"] <= line["ended"]


async def test_the_answer_waits_for_the_end_of_the_line(root: Path) -> None:
    speaker = FakeSpeaker()
    async with session(root, speaker) as s:
        mail = take(s)
        await asyncio.sleep(0.15)
        hand_over(s, mail)
        await asyncio.wait_for(speaker.started.wait(), 1)
        s.result(mail, *SAID)
        await asyncio.sleep(0.2)
        assert speaker.spoken == [TEXT_LOOKING]
        speaker.release.set()
        await eventually(lambda: speaker.spoken == [TEXT_LOOKING, SAID[1]])


async def test_no_line_when_the_answer_is_there(root: Path) -> None:
    speaker = Speaker()
    async with session(root, speaker) as s:
        mail = take(s)
        hand_over(s, mail)
        s.result(mail, *SAID)
        await eventually(lambda: speaker.spoken == [SAID[1]])
        hand_over(s, mail)
        await quiet_for(s)
        assert speaker.spoken == [SAID[1]]


async def test_no_line_while_or_after_the_owner_says_more(root: Path) -> None:
    speaker = Speaker()
    async with session(root, speaker) as s:
        mail = take(s)
        s.voice.activity(SESSION, True, speaking=True, talking=True)
        hand_over(s, mail)
        await asyncio.sleep(0.05)
        s.result(s.say(), *DROPPED)
        await quiet_for(s)
        assert speaker.spoken == []
        assert s.voice.moshi_gate() is Gate.OPEN


async def test_no_line_behind_something_long(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rv, "LOOKING_S", 0.2)
    speaker = FakeSpeaker()
    async with session(root, speaker) as s:
        mail = take(s)
        s.voice._say("A long sentence.")
        await asyncio.wait_for(speaker.started.wait(), 1)
        hand_over(s, mail)
        await asyncio.sleep(0.3)
        speaker.release.set()
        await quiet_for(s)
        assert TEXT_LOOKING not in speaker.spoken


@pytest.mark.parametrize("seq", [7, None])
async def test_only_an_open_request_gets_the_line(root: Path, seq: int | None) -> None:
    speaker = Speaker()
    async with session(root, speaker, pi=seq is not None) as s:
        hand_over(s, seq or take(s))  # an unknown one, or the mode without Pi
        await quiet_for(s)
        assert speaker.spoken == []


class NoLine(FakeTts):
    async def synthesize(self, text: str) -> bytes:
        if text == TEXT_LOOKING:
            self.asked.append(text)
            raise OSError("no speech")
        return await super().synthesize(text)


@pytest.mark.parametrize("cached", [True, False])
async def test_a_line_that_cannot_be_made_changes_nothing(root: Path, cached: bool) -> None:
    speaker, tts = Speaker(), NoLine()
    async with session(root, speaker, PhraseCache(tts) if cached else tts) as s:
        await eventually(lambda: s.voice._reading is not None)  # connected without it
        mail = take(s)
        await asyncio.sleep(0.15)
        hand_over(s, mail)
        await quiet_for(s)
        assert tts.asked.count(TEXT_LOOKING) >= 1
        assert s.voice.moshi_gate() is Gate.SHUT
        s.result(mail, *SAID)
        await eventually(lambda: speaker.spoken == [SAID[1]])


@pytest.mark.parametrize("pi", [True, False])
async def test_the_line_is_made_at_the_start_and_only_with_pi(root: Path, pi: bool) -> None:
    tts = FakeTts()
    async with session(root, None, PhraseCache(tts), pi=pi) as s:
        await eventually(lambda: s.voice._reading is not None)
        assert tts.asked.count(TEXT_LOOKING) == int(pi)
