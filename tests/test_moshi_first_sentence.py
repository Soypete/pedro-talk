"""The first sentence of an answer is said while the rest is made."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from pedro_bridge.moshi import PedroState
from pedro_bridge.result_voice import TEXT_NO_REST, first_sentence
from pedro_protocol import Outcome, RequestTaken
from pedro_voice.speech import PhraseCache

from .helpers import eventually
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_log import opened
from .test_moshi_result_voice import FakeTts
from .test_moshi_waits import Session, session

HEAD = "Wash the rice until the water is clear."
REST = "Then cook it for eighteen minutes. Shall I go on?"
ANSWER = f"{HEAD} {REST}"


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        (ANSWER, (HEAD, REST)),
        ("Ten.", ("Ten.", "")),
        (f"Sure. {ANSWER}", (f"Sure. {HEAD}", REST)),  # a short start takes the next with it
        (f"{HEAD} Enjoy!", (f"{HEAD} Enjoy!", "")),
        (
            "It is 3.5 million years old, says the book.",
            ("It is 3.5 million years old, says the book.", ""),
        ),
    ],
)
def test_where_an_answer_is_split(text: str, parts: tuple[str, str]) -> None:
    assert first_sentence(text) == parts


def answered(s: Session, text: str = ANSWER) -> None:
    seq = s.say()
    s.voice.taken(RequestTaken(SESSION, seq))
    s.result(seq, Outcome.EXECUTED, text)


class SlowRest(FakeTts):
    def __init__(self) -> None:
        super().__init__()
        self.go = asyncio.Event()

    async def synthesize(self, text: str) -> bytes:
        if text == REST:
            await self.go.wait()
            if self.fails:
                self.fails -= 1
                raise OSError("no speech")
        return await super().synthesize(text)

    fails = 0


async def test_both_parts_are_said_as_one_answer(root: Path) -> None:
    speaker, tts = Speaker(), SlowRest()
    async with session(root, speaker, tts) as s:
        s.voice.log, path = opened(root)
        answered(s)
        await eventually(lambda: speaker.spoken == [HEAD])  # before the rest is ready
        assert s.voice.moshi_state() is PedroState.SPEAKING  # Moshi does not come in between
        tts.go.set()
        await eventually(lambda: speaker.spoken == [HEAD, REST])
        await eventually(lambda: "voice_spoken" in path.read_text())
        [said] = [json.loads(x) for x in path.read_text().splitlines()]
    assert (said["text"], said["played"]) == (ANSWER, True)


async def test_an_owner_who_speaks_in_between_is_not_talked_over(root: Path) -> None:
    speaker, tts = Speaker(), SlowRest()
    async with session(root, speaker, tts) as s:
        answered(s)
        await eventually(lambda: speaker.spoken == [HEAD])
        s.voice.activity(SESSION, True, speaking=True, talking=True)
        tts.go.set()
        await eventually(lambda: not s.voice.ducking)
        assert speaker.spoken == [HEAD]


async def test_the_rest_is_tried_once_more(root: Path) -> None:
    speaker, tts = Speaker(), SlowRest()
    tts.fails = 1
    tts.go.set()
    async with session(root, speaker, tts) as s:
        answered(s)
        await eventually(lambda: speaker.spoken == [HEAD, REST])


async def test_the_owner_is_told_when_the_rest_cannot_be_made(root: Path) -> None:
    speaker, tts = Speaker(), SlowRest()
    tts.fails = 2
    async with session(root, speaker, tts) as s:
        s.voice.log, path = opened(root)
        answered(s)
        await eventually(lambda: speaker.spoken == [HEAD])
        tts.go.set()
        await eventually(lambda: speaker.spoken == [HEAD, TEXT_NO_REST])
        await eventually(lambda: s.voice.moshi_state() is PedroState.MUTED)
        s.voice.phrase_ended(SESSION)
        assert s.voice.moshi_state() is PedroState.NORMAL
        [said] = [json.loads(x) for x in path.read_text().splitlines()]
    assert (said["played"], said["error"]) == (False, "OSError")  # not the whole answer


async def test_that_sentence_needs_no_speech_server_when_it_is_needed(root: Path) -> None:
    inner = FakeTts()
    async with session(root, None, PhraseCache(inner)) as s:
        await eventually(lambda: TEXT_NO_REST in inner.asked)
        assert await s.voice.tts.synthesize(TEXT_NO_REST) == TEXT_NO_REST.encode()
    assert inner.asked.count(TEXT_NO_REST) == 1
