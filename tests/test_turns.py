"""With one voice, Pedro answers the last thing said: one answer to phrases that belong together."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from pedro_bridge.result_voice import ResultVoice
from pedro_protocol import AgentResult, DecodeError, Outcome, RequestTaken, decode_line, encode_line
from pedro_worker.answers import Exchange, Kind
from pedro_worker.config import ModelConfig
from pedro_worker.send_or_drop import Choice, build_choice_request
from pedro_worker.worker import Worker

from .helpers import eventually
from .test_assistant_worker import FakeDriver
from .test_email_to_assistant import HAND_OVER, SAID, WORDS, make
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_result_voice import FakeSpeaker, FakeTts
from .test_moshi_waits import DROPPED, Session, session
from .test_send_or_drop import SentModel
from .test_tool_loop import EMAIL, calls, text, worker
from .worker_fakes import utterance

CHAT, ANSWER, JOB, DROP = Choice.CHAT, Choice.ANSWER, Choice.JOB, Choice.DROP


def test_the_events_carry_it_and_old_lines_still_work() -> None:
    plain, some = utterance(), replace(utterance(seq=4), unheard=(2, 3))
    taken = RequestTaken("s", 4, own_words=True, replaces=(2, 3))
    for event in (plain, some, RequestTaken("s", 1), taken):
        assert decode_line(encode_line(event)) == event
    assert b"unheard" not in encode_line(plain)
    assert b"replaces" not in encode_line(RequestTaken("s", 1))


@pytest.mark.parametrize("bad", ["[0]", "[4]", '["2"]', "[true]", "2", str([1] * 40)])
def test_a_bad_list_is_refused(bad: str) -> None:
    line = encode_line(replace(utterance(seq=4), unheard=(2,))).replace(b"[2]", bad.encode())
    with pytest.raises(DecodeError):
        decode_line(line)


# The worker -----------------------------------------------------------------------------------


class Talker:
    """Phrases for a worker with one voice."""

    def __init__(self, root: Path, *replies: str | dict[str, Any]) -> None:
        self.model = SentModel(*(text(r) if isinstance(r, str) else r for r in replies))
        self.worker: Worker
        self.worker, _ = worker(root, self.model, send_or_drop=True, one_voice=True)
        self.transcripts: list[str] = []
        ask = self.model.answer

        async def answer(said: str, *rest: Any) -> dict[str, Any]:
            self.transcripts.append(said)
            return await ask(said, *rest)

        self.model.answer = answer  # type: ignore[method-assign, assignment]
        self.seq = 0

    async def say(self, words: str, choice: Choice, *unheard: int) -> AgentResult:
        self.seq += 1
        self.model.choice = choice
        said = replace(utterance(words, seq=self.seq), unheard=unheard)
        return await self.worker.handle(said)

    def replaced(self) -> list[tuple[int, ...]]:
        box = self.worker.outbox
        events = [box.get_nowait() for _ in range(box.qsize())]
        return [e.replaces for e in events if isinstance(e, RequestTaken)]


async def test_phrases_before_the_answer_get_one_answer_to_all(root: Path) -> None:
    t = Talker(root, "Hello!", "Hello! I'm well.", "Hello! Well. About two meters.")
    await t.say("hello there", CHAT)
    await t.say("how are you", CHAT, 1)
    await t.say("how deep is a pool", ANSWER, 1, 2)
    assert t.transcripts[1:] == [
        "hello there. how are you", "hello there. how are you. how deep is a pool",
    ]  # fmt: skip
    assert t.replaced() == [(), (1,), (2,)]
    assert t.model.recent == [(), (), ()]  # nothing that was not heard


async def test_what_was_heard_is_history_and_is_not_asked_again(root: Path) -> None:
    t = Talker(root, "Two meters.", "Four meters.")
    await t.say("how deep is a pool", ANSWER)
    await t.say("and for diving", ANSWER)
    assert t.transcripts == ["how deep is a pool", "and for diving"]
    assert t.model.recent[1] == (Exchange("how deep is a pool", "Two meters."),)
    assert t.replaced() == [(), ()]


async def test_small_talk_after_a_question_still_answers_the_question(root: Path) -> None:
    t = Talker(root, "Two meters.", "Two meters, and thanks!")
    await t.say("how deep is a pool", ANSWER)
    await t.say("you are the best", CHAT, 1)
    assert "small talk" not in t.model.notes[1]


async def test_a_phrase_that_is_not_for_pedro_replaces_nothing(root: Path) -> None:
    t = Talker(root, "Two meters.", "Four meters.")
    await t.say("how deep is a pool", ANSWER)
    await t.say("Tim, your shoes", DROP, 1)
    assert t.replaced() == [()]
    await t.say("and for diving", ANSWER)  # the first answer played in between
    assert t.model.recent[1] == (Exchange("how deep is a pool", "Two meters."),)


async def test_a_job_replaces_small_talk_and_leaves_a_question(root: Path) -> None:
    t = Talker(root, "Hello!", "Two meters.", calls(EMAIL), text("Two emails."))
    await t.say("hello there", CHAT)
    await t.say("how deep is a pool", ANSWER)  # the greeting was heard
    await t.say("thanks a lot", DROP, 2)
    await t.say("any mail", JOB, 2)
    assert t.replaced()[-1] == ()
    t = Talker(root, "Hello!", calls(EMAIL), text("Two emails."), "Sure.")
    await t.say("hello there", CHAT)
    await t.say("any mail", JOB, 1)
    assert t.replaced() == [(), (1,)]
    await t.say("what is a lobster", ANSWER)
    assert t.model.recent[-1] == ()  # the greeting was never answered


async def test_the_choice_knows_what_is_still_open(root: Path) -> None:
    t = Talker(root, "Two meters.", "Four.")
    await t.say("how deep is a pool", ANSWER)
    await t.say("the one for diving", ANSWER, 1)
    assert t.model.last[1] == Exchange("how deep is a pool", "")
    body = build_choice_request(
        ModelConfig(), "the one for diving", t.model.last[1], one_voice=True
    )
    assert body["messages"][-1]["content"] == (
        "Owner said before: how deep is a pool\nPedro has not answered yet.\n"
        "Heard now: the one for diving"
    )


async def test_the_choice_knows_the_email_request_while_pi_works(root: Path) -> None:
    driver = FakeDriver({"say": SAID})
    driver.go.clear()
    model = SentModel(calls(HAND_OVER), text("I hope so too."))
    w = make(root, model, driver, one_voice=True)
    mail = asyncio.create_task(w.handle(utterance(WORDS)))
    await eventually(lambda: len(driver.requests) == 1)
    model.choice = CHAT
    await w.handle(replace(utterance("fingers crossed", seq=2), unheard=(1,)))
    assert model.last[1] == Exchange(WORDS, "")
    assert model.recent == [()]
    driver.go.set()
    assert (await mail).text == SAID


async def test_a_phrase_from_long_ago_is_not_answered_again(root: Path) -> None:
    t = Talker(root, "Two meters.", "Four.")
    await t.say("how deep is a pool", ANSWER)
    w = t.worker
    before = w.now()
    w.now = lambda: before.replace(year=before.year + 1)
    await t.say("what is a lobster", ANSWER, 1)
    assert t.transcripts[-1] == "what is a lobster"


def test_the_kinds() -> None:
    assert [k.value for k in Kind] == ["chat", "question", "job", "web"]


# The bridge -----------------------------------------------------------------------------------


def take(s: Session, seq: int, *replaces: int, own_words: bool = True) -> None:
    s.voice.taken(RequestTaken(SESSION, seq, own_words=own_words, replaces=replaces))


def answer(s: Session, seq: int, words: str) -> None:
    s.result(seq, Outcome.EXECUTED, words)


class Slow(FakeTts):
    """Speech that is made when the test says so."""

    def __init__(self) -> None:
        super().__init__()
        self.go = asyncio.Event()

    async def synthesize(self, text: str) -> bytes:
        if text.startswith("Old"):
            await self.go.wait()
        return await super().synthesize(text)


async def test_an_old_answer_is_not_played_after_a_newer_phrase(root: Path) -> None:
    speaker, tts = Speaker(), Slow()
    async with session(root, speaker, tts, one_voice=True) as s:
        first = s.say()
        take(s, first)
        answer(s, first, "Old answer.")
        second = s.say()  # before the first one could start
        tts.go.set()
        await asyncio.sleep(0.2)
        assert speaker.spoken == []  # nobody has decided about the second phrase
        take(s, second, first)
        answer(s, second, "New answer.")
        await eventually(lambda: speaker.spoken == ["New answer."])
        third = s.say()
        take(s, third)
        answer(s, third, "Third.")
        await eventually(lambda: speaker.spoken == ["New answer.", "Third."])


async def test_a_waiting_answer_plays_when_the_newer_phrase_is_for_nobody(root: Path) -> None:
    speaker, tts = Speaker(), Slow()
    async with session(root, speaker, tts, one_voice=True) as s:
        first = s.say()
        take(s, first)
        answer(s, first, "Old answer.")
        second = s.say()
        tts.go.set()
        await asyncio.sleep(0.2)
        s.result(second, *DROPPED)
        await eventually(lambda: speaker.spoken == ["Old answer."])


async def test_the_bridge_never_drops_the_answer_to_a_job(root: Path) -> None:
    speaker, tts = Speaker(), Slow()
    async with session(root, speaker, tts, one_voice=True) as s:
        first = s.say()
        take(s, first, own_words=False)
        answer(s, first, "Old mail.")
        second = s.say()
        take(s, second, first)  # a worker that is wrong
        answer(s, second, "New answer.")
        tts.go.set()
        await eventually(lambda: sorted(speaker.spoken) == ["New answer.", "Old mail."])


async def test_the_worker_hears_what_was_not_played(root: Path) -> None:
    speaker = FakeSpeaker()
    voice: ResultVoice
    async with session(root, speaker, one_voice=True) as s:
        voice = s.voice
        assert voice.unheard(SESSION, 1) == ()
        first = s.say()
        assert voice.unheard(SESSION, 2) == (1,)
        take(s, first)
        answer(s, first, "Hello.")
        await asyncio.wait_for(speaker.started.wait(), 2)
        assert voice.unheard(SESSION, 3) == (2,)  # the first one has begun
        speaker.release.set()
        voice.session_start("another")
        assert voice.unheard("another", 1) == ()


async def test_with_moshi_nothing_is_said_about_it(root: Path) -> None:
    async with session(root) as s:
        s.voice.unheard(SESSION, 1)
        assert s.voice.unheard(SESSION, 2) == ()


async def test_the_reply_to_a_newer_question_comes_before_pis_answer(root: Path) -> None:
    speaker = Speaker()
    async with session(root, speaker, one_voice=True) as s:
        s.voice._pi_s = 90.0
        mail, question = s.say(), s.say()
        take(s, mail, own_words=False)
        take(s, question)
        answer(s, mail, "The florist wrote.")
        await asyncio.sleep(0.3)
        assert speaker.spoken == []
        answer(s, question, "Ten legs.")
        await eventually(lambda: speaker.spoken == ["Ten legs.", "The florist wrote."])


async def test_pis_answer_does_not_wait_for_ever(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("pedro_bridge.result_voice.NEWER_FIRST_S", 0.3)
    speaker = Speaker()
    async with session(root, speaker, one_voice=True) as s:
        s.voice._pi_s = 90.0
        mail, question = s.say(), s.say()
        take(s, mail, own_words=False)
        take(s, question)
        answer(s, mail, "The florist wrote.")
        await eventually(lambda: speaker.spoken == ["The florist wrote."])
