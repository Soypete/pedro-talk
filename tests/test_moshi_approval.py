"""A held hand-off in Moshi mode: the same read-back, talk key and store as the LFM3 loop.

The bridge, its speech-to-text engine, the worker and the store are real; the ASR
server, speech, keys and the agent are fakes. No Moshi backend and no audio device.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pytest

from pedro_bridge.counters import Counters
from pedro_bridge.proxy import Bridge
from pedro_bridge.result_voice import Approval, ResultVoice
from pedro_bridge.stt import AudioChunk, LfmStt, Stt, Transcript
from pedro_bridge.vad import EnergyVad, Segment
from pedro_protocol import Outcome
from pedro_voice.approval import ApprovalGate
from pedro_voice.approver import (
    TEXT_DECLINED,
    TEXT_NEED_PTT,
    TEXT_UNCLEAR,
    TEXT_UNHEARD,
    TEXT_WINDOW_CLOSED,
)
from pedro_voice.confirmation import StoreConfirmation
from pedro_worker.config import AgentsConfig
from pedro_worker.delegate import Delegation
from pedro_worker.policy import build_evaluator
from pedro_worker.store import Store
from pedro_worker.worker import Worker

from .asr_fakes import ogg_pages
from .helpers import eventually
from .test_delegate import AGENTS, CAPS, DELEGATE_DINNER, DINNER, REGISTRY_PATH
from .voice_fakes import ScriptedTts, silence, tone, typed
from .worker_fakes import ScriptedKei, ScriptedModel, config, utterance

SESSION = "s-test-1"


@dataclass
class Keys:
    held: bool = False
    presses: list[float] = field(default_factory=list)

    def take_confirm_presses(self) -> list[float]:
        presses, self.presses = self.presses, []
        return presses


class Speaker:
    def __init__(self) -> None:
        self.playing = False
        self.spoken: list[str] = []
        self.finishes = True

    async def play(self, wav: bytes) -> bool:
        self.spoken.append(wav.decode())
        return self.finishes

    def stop(self) -> None:
        pass


@dataclass
class Agent:
    calls: list[tuple[str, str]] = field(default_factory=list)

    def delegate(self, agent: str, request: str) -> str:
        self.calls.append((agent, request))
        return "The dinner agent finished with 1 result."


@dataclass
class Moshi:
    voice: ResultVoice
    worker: Worker
    speaker: Speaker
    keys: Keys
    agent: Agent
    gate: ApprovalGate
    confirmation: StoreConfirmation
    seq: int = 0

    async def ask(self, text: str = f"ask the dinner agent to {DINNER}") -> str:
        """One request through the real worker, then its result to the bridge's voice."""
        self.seq += 1
        request = utterance(text, seq=self.seq)
        self.voice.reserve(request)
        self.voice.delivered(request, True)
        result = await self.worker.handle(request)
        assert result.outcome is Outcome.NEEDS_CONFIRMATION
        self.voice.result(result)
        return result.text.rsplit(" ", 1)[-1]

    async def says(self, text: str, *, ptt: bool) -> bool:
        """A phrase the engine transcribed: spoken just now, 10 ms long."""
        await asyncio.sleep(0.02)
        now = time.monotonic()
        return await self.voice.heard(Transcript(text, 0, 10, ptt, arrived_ms=0), now)

    async def waiting(self) -> None:
        await eventually(lambda: self.gate.pending is not None)


@pytest.fixture
async def moshi(root: Path) -> AsyncIterator[Moshi]:
    cfg, kei, agent = config(root), ScriptedKei(), Agent()
    evaluator = build_evaluator(cfg.kei, "pedro-realtime", client=kei)
    worker = Worker(
        cfg, ScriptedModel(DELEGATE_DINNER), evaluator,
        store=Store.open(cfg.state_db), agents=AGENTS, capabilities=CAPS,
    )  # fmt: skip
    confirmation = StoreConfirmation(
        cfg.model_copy(update={"agents": AgentsConfig(registry_path=REGISTRY_PATH)}),
        evaluator=evaluator,
        delegation=Delegation(AGENTS, agent, capabilities=CAPS),
    )
    gate, keys, speaker = ApprovalGate(window_s=3.0), Keys(), Speaker()
    voice = ResultVoice(
        cfg, ScriptedTts(), speaker, None, Approval(gate, confirmation, keys, confirm_key=True)
    )
    voice.session_start(SESSION)
    voice.start()

    async def quiet() -> None:
        while True:
            voice.activity(SESSION, False)
            await asyncio.sleep(0.05)

    listening = asyncio.create_task(quiet())
    try:
        yield Moshi(voice, typed(worker), speaker, keys, agent, gate, confirmation)
    finally:
        listening.cancel()
        await voice.close()


async def test_push_to_talk_yes_sends_once(moshi: Moshi) -> None:
    pid = await moshi.ask()
    await moshi.waiting()
    assert f'Ask dinner to search: "{DINNER}"?' in moshi.speaker.spoken
    assert "pedro-worker confirm" not in " ".join(moshi.speaker.spoken)
    assert moshi.agent.calls == []
    assert await moshi.says("yes", ptt=True)
    await eventually(lambda: "finished with 1 result" in moshi.speaker.spoken[-1])
    assert moshi.agent.calls == [("dinner", DINNER)]
    assert await moshi.says("yes", ptt=True)  # consumed, with nothing to approve
    assert not (await moshi.confirmation.confirm(pid)).executed
    assert moshi.agent.calls == [("dinner", DINNER)]


async def test_the_confirm_key_approves(moshi: Moshi) -> None:
    await moshi.ask()
    await moshi.waiting()
    moshi.keys.presses = [time.monotonic()]
    await eventually(lambda: moshi.agent.calls == [("dinner", DINNER)])


@pytest.mark.parametrize(
    ("answer", "said"), [("no", TEXT_DECLINED), ("hmm maybe", TEXT_UNCLEAR), (None, None)]
)
async def test_anything_else_sends_nothing(
    moshi: Moshi, answer: str | None, said: str | None
) -> None:
    pid = await moshi.ask()
    await moshi.waiting()
    if answer is None:  # silence
        await asyncio.sleep(3.0)
        await eventually(lambda: moshi.speaker.spoken[-1] == TEXT_WINDOW_CLOSED)
    else:
        assert await moshi.says(answer, ptt=False)
        await eventually(lambda: moshi.speaker.spoken[-1] == said)
    await moshi.says("yes", ptt=True)
    assert moshi.confirmation.read_back(pid) is None
    assert moshi.agent.calls == []


async def test_an_open_mic_yes_never_sends(moshi: Moshi) -> None:
    await moshi.ask()
    await moshi.waiting()
    assert await moshi.says("yes", ptt=False)
    await eventually(lambda: moshi.speaker.spoken[-1] == TEXT_NEED_PTT)
    assert moshi.agent.calls == []


async def test_an_interrupted_read_back_sends_nothing(moshi: Moshi) -> None:
    moshi.speaker.finishes = False
    pid = await moshi.ask()
    await eventually(lambda: TEXT_UNHEARD in moshi.speaker.spoken)
    assert moshi.gate.pending is None
    assert moshi.confirmation.read_back(pid) is None


async def test_the_end_of_the_session_drops_the_hand_off(moshi: Moshi) -> None:
    pid = await moshi.ask()
    await moshi.waiting()
    moshi.voice.session_end(SESSION)
    assert moshi.gate.pending is None
    assert moshi.confirmation.read_back(pid) is None


async def test_with_nothing_held_a_phrase_is_a_request(moshi: Moshi) -> None:
    assert not await moshi.says("what's on my calendar", ptt=True)


# The talk key in the bridge's own speech-to-text ------------------------------------------------


class Asr:
    def transcribe(self, pcm: object) -> str:
        return "yes"


def test_the_engine_marks_only_key_held_phrases() -> None:
    """Open mic, then the key held for 0.8 s, through real Ogg/Opus decoding."""
    stt = LfmStt(Asr(), EnergyVad())  # type: ignore[arg-type]
    pcm = np.concatenate([tone(0.8), silence(1.04), tone(0.8), silence(1.2)])
    segments: list[Segment] = []
    for i, page in enumerate(ogg_pages(pcm)):
        at_ms = i * 80
        chunk = AudioChunk(page, at_ms, push_to_talk=1840 <= at_ms < 2640)
        segments += [w for w in stt.push(chunk) if isinstance(w, Segment)]
    assert [s.push_to_talk for s in segments] == [False, True]
    heard = stt.transcribe(segments[1])
    assert heard is not None
    assert (heard.text, heard.push_to_talk) == ("yes", True)
    assert heard.arrived_ms is not None
    assert 2560 <= heard.arrived_ms <= 2800


async def test_the_bridge_gives_answers_to_the_gate_not_the_worker() -> None:
    class Voice:
        async def heard(self, transcript: Transcript, started: float) -> bool:
            return transcript.text == "yes"

        approver = None

        def log_heard(self, *_: object) -> None: ...

        def phrase_settled(self, *_: object) -> None: ...

    class Engine:
        def transcribe(self, segment: Segment) -> Transcript:
            return Transcript("yes" if segment.push_to_talk else "my calendar", 0, 10)

    class Emitter:
        session_id = SESSION

        def __init__(self) -> None:
            self.sent: list[str] = []

        def emit(self, transcript: Transcript) -> int:
            self.sent.append(transcript.text)
            return len(self.sent)

    bridge = Bridge.__new__(Bridge)
    bridge.counters = Counters()
    bridge.result_voice = Voice()  # type: ignore[assignment]
    segments: asyncio.Queue[Segment] = asyncio.Queue()
    segments.put_nowait(Segment(tone(0.3), 0, 10, push_to_talk=True))
    segments.put_nowait(Segment(tone(0.3), 0, 10))
    emitter = Emitter()
    engine: Stt = Engine()  # type: ignore[assignment]
    task = asyncio.create_task(bridge._run_transcriber(engine, segments, emitter, 0.0))  # type: ignore[arg-type]
    await eventually(lambda: emitter.sent == ["my calendar"])
    task.cancel()
