"""The bridge holds Moshi until the decision, and says once when there is none."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import pedro_bridge.hold as hold_module
import pedro_bridge.result_voice as rv
from pedro_bridge import Bridge
from pedro_bridge.counters import Counters
from pedro_bridge.moshi import PedroState, pedro_state
from pedro_bridge.moshi_sound import Gate
from pedro_bridge.result_voice import TEXT_OUTAGE, ResultVoice
from pedro_protocol import AgentResult, Outcome, RequestTaken
from pedro_voice.speech import PhraseCache
from pedro_worker.config import RoutingConfig
from pedro_worker.worker import TEXT_MODEL_DOWN

from .asr_fakes import ogg_pages, tone
from .helpers import eventually
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_result_voice import FakeSpeaker, FakeTts
from .worker_fakes import config, utterance

DROPPED = (Outcome.NO_ACTION, "")
DOWN = (Outcome.FAILED, TEXT_MODEL_DOWN)


class Session:
    """Phrases of one owner, who is quiet in between."""

    def __init__(self, voice: ResultVoice) -> None:
        self.voice = voice
        self.seq = 0

    def say(self) -> int:
        """A phrase, heard and sent to the worker."""
        self.seq += 1
        phrase = self.seq * 1000
        self.voice.activity(SESSION, True, speaking=True, talking=True)
        assert self.voice.moshi_gate() is not Gate.OPEN
        self.voice.activity(SESSION, False)
        self.voice.phrase_ended(SESSION, phrase, time.monotonic() - 0.7)
        request = replace(utterance(), session_id=SESSION, seq=self.seq, ended_ms=phrase)
        self.voice.reserve(request)
        self.voice.delivered(request, True)
        return self.seq

    def result(self, seq: int, outcome: Outcome, text: str) -> None:
        self.voice.result(AgentResult(SESSION, seq, f"c-{seq}", None, outcome, text))


@contextlib.asynccontextmanager
async def session(
    root: Path, speaker: Any = None, tts: Any = None, **routing: Any
) -> AsyncIterator[Session]:
    worker = config(root).model_copy(
        update={"routing": RoutingConfig(send_or_drop=True, **routing)}
    )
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


async def test_moshi_waits_for_the_decision_and_answers_a_greeting(root: Path) -> None:
    async with session(root) as s:
        assert s.voice.moshi_gate() is Gate.OPEN
        seq = s.say()
        assert s.voice.moshi_gate() is Gate.HELD
        assert s.voice.moshi_state() is PedroState.MUTED  # the mic stays on
        s.result(seq, *DROPPED)
        assert s.voice.moshi_gate() is Gate.OPEN
        assert s.voice.speaker.spoken == []  # type: ignore[attr-defined]


async def test_a_taken_request_shuts_moshi_without_a_gap(root: Path) -> None:
    async with session(root) as s:
        seq = s.say()
        s.voice.taken(RequestTaken(SESSION, seq))
        assert s.voice.moshi_gate() is Gate.SHUT


async def test_the_outage_is_said_once_and_moshi_chats_on(root: Path) -> None:
    speaker, tts = FakeSpeaker(), FakeTts()
    async with session(root, speaker, tts) as s:
        s.result(s.say(), *DOWN)
        assert s.voice.moshi_gate() is Gate.SHUT  # until the line has been said
        await asyncio.wait_for(speaker.started.wait(), 1)
        assert s.voice.moshi_state() is PedroState.SPEAKING
        speaker.release.set()
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)  # not muted after it
        assert tts.asked.count(TEXT_OUTAGE) == 1
        s.result(s.say(), *DOWN)
        assert s.voice.moshi_gate() is Gate.OPEN
        await asyncio.sleep(0.2)
        assert tts.asked.count(TEXT_OUTAGE) == 1


@pytest.mark.parametrize("how", ["a decision", "time"])
async def test_it_is_said_again_for_a_new_outage_or_after_a_while(
    root: Path, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = FakeTts()
    async with session(root, None, tts) as s:
        s.result(s.say(), *DOWN)
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)
        if how == "time":
            monkeypatch.setattr(rv, "OUTAGE_REPEAT_S", 0.0)
        else:
            s.result(s.say(), *DROPPED)
        s.result(s.say(), *DOWN)
        await eventually(lambda: tts.asked.count(TEXT_OUTAGE) == 2)


async def test_a_worker_that_never_answers_does_not_hold_moshi(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rv, "DECISION_GRACE_S", 0.1)
    tts = FakeTts()
    async with session(root, None, tts, decision_s=0.1) as s:
        seq = s.say()
        await eventually(lambda: TEXT_OUTAGE in tts.asked)
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)
        s.voice.taken(RequestTaken(SESSION, seq))  # much too late: neither muted nor said
        s.result(seq, Outcome.EXECUTED, "Ten.")
        await asyncio.sleep(0.2)
        assert s.voice.moshi_gate() is Gate.OPEN
        assert "Ten." not in tts.asked


async def test_no_worker_at_all_is_an_outage(root: Path) -> None:
    tts = FakeTts()
    async with session(root, None, tts) as s:
        request = replace(utterance(), session_id=SESSION, seq=9, ended_ms=9000)
        s.voice.phrase_ended(SESSION, 9000, time.monotonic())
        s.voice.reserve(request)
        s.voice.delivered(request, False)
        await eventually(lambda: TEXT_OUTAGE in tts.asked)
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)


async def test_a_taken_request_whose_model_call_fails_is_an_outage(root: Path) -> None:
    tts = FakeTts()
    async with session(root, None, tts) as s:
        seq = s.say()
        s.voice.taken(RequestTaken(SESSION, seq))
        s.result(seq, *DOWN)
        await eventually(lambda: TEXT_OUTAGE in tts.asked)
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)


async def test_a_phrase_without_words_releases_moshi(root: Path) -> None:
    async with session(root) as s:
        s.voice.phrase_ended(SESSION, 500, time.monotonic())
        assert s.voice.moshi_gate() is Gate.HELD
        s.voice.phrase_settled(SESSION, 500)
        assert s.voice.moshi_gate() is Gate.OPEN


async def test_a_lost_transcript_ends_without_a_word(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hold_module, "HEAR_S", 0.1)
    tts = FakeTts()
    async with session(root, None, tts) as s:
        s.voice.phrase_ended(SESSION, 500, time.monotonic())
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)
        await asyncio.sleep(0.3)
        assert TEXT_OUTAGE not in tts.asked


async def test_a_new_phrase_during_the_hold_and_a_new_session(root: Path) -> None:
    async with session(root) as s:
        first, second = s.say(), s.say()
        s.result(first, *DROPPED)
        assert s.voice.moshi_gate() is Gate.HELD  # the second one is not decided yet
        s.result(second, *DROPPED)
        assert s.voice.moshi_gate() is Gate.OPEN
        s.say()
        s.voice.session_end(SESSION)
        s.voice.session_start("s-next")
        assert s.voice.moshi_gate() is Gate.OPEN


async def test_when_speech_fails_moshi_still_comes_back(root: Path) -> None:
    class Broken(Speaker):
        async def play(self, wav: bytes) -> bool:
            raise OSError("no device")

    async with session(root, Broken()) as s:
        s.result(s.say(), *DOWN)
        await eventually(lambda: s.voice.moshi_gate() is Gate.OPEN)


async def test_the_line_is_made_at_startup(root: Path) -> None:
    tts = FakeTts()
    async with session(root, None, PhraseCache(tts)) as s:
        await eventually(lambda: TEXT_OUTAGE in tts.asked)
        s.result(s.say(), *DOWN)
        await eventually(lambda: len(s.voice.speaker.spoken) == 1)  # type: ignore[attr-defined]
        assert tts.asked.count(TEXT_OUTAGE) == 1


async def test_without_send_or_drop_nothing_is_held(root: Path) -> None:
    voice = ResultVoice(config(root), FakeTts(), Speaker(), None)
    voice.session_start(SESSION)
    voice.activity(SESSION, True, speaking=True, talking=True)
    voice.phrase_ended(SESSION, 500, time.monotonic())
    assert voice.moshi_gate() is Gate.OPEN


async def test_the_fade_goes_out_before_the_client_hears_of_the_mute(root: Path) -> None:
    """Real Opus through the bridge: none of Moshi's sound follows the message."""
    tts = FakeTts()
    async with session(root, None, tts) as s:
        pages = [b"\x01" + p for p in ogg_pages(tone(1600))]
        sent: list[bytes] = []

        class Client:
            async def send(self, message: bytes) -> None:
                sent.append(message)

            async def close(self, *_: object) -> None: ...

        class Upstream:
            close_code, close_reason = 1000, ""

            async def __aiter__(self) -> AsyncIterator[bytes]:
                for n, page in enumerate(pages):
                    if n == len(pages) // 2:
                        s.say()
                        yield b"\x02 word"
                    yield page

        bridge = Bridge.__new__(Bridge)
        bridge.counters, bridge.face, bridge.result_voice = Counters(), None, s.voice
        await bridge._upstream_to_client(Upstream(), Client(), SESSION)  # type: ignore[arg-type]
    told = sent.index(pedro_state(PedroState.MUTED))
    assert [m for m in sent[told:] if m[0] == 1] == []
    assert len([m for m in sent[:told] if m[0] == 1]) > 3
