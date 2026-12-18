"""The whole voice path for one end-to-end case, with no microphone, speaker or key.

    say -> file -> Microphone (a Moshi client, over the bridge's own WebSocket)
        -> Bridge -> Moshi server (it listens and chats)
                  -> LFM3 speech-to-text -> Worker (Qwen, tools on sample data)
        <- ResultVoice <- LFM3 speech (llama-tts) -> CapturedSpeaker -> file

The bridge, result voice, approval, worker, store, sockets and model clients are the product's
own. Only the devices are replaced, at the seams the product has for them: the speaker writes a
file and takes as long as the sound would, and the talk key is a flag. The microphone stays on
while Moshi talks, as with headphones.

Kei is not asked: ``LocalPolicy`` decides, as in the other voice evals. Nothing here opens an
audio device, and the only sockets are in a private temporary folder.

The Pi assistant in its sandbox is not part of this. ``FakePi`` stands in for its driver.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from typing import Any

import numpy as np
import sphn
from answered import LOOP_UNANSWERED
from haikeilabs.agentware.middleware import Action, CallerContext, Decision
from voice_loop import FIXTURE_NOW
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from pedro_agents.contract import AssistantRequest, AssistantResult
from pedro_bridge import Bridge, BridgeConfig
from pedro_bridge.asr import AsrClient, AsrError
from pedro_bridge.config import Upstream
from pedro_bridge.moshi import CHAT_PATH, PEDRO_LINE, PEDRO_STATE, MoshiKind, PedroState, Who
from pedro_bridge.result_voice import TEXT_LOOKING, Approval, ResultVoice
from pedro_bridge.stt import LfmSttFactory
from pedro_bridge.vad import SAMPLE_RATE, EnergyVad, Pcm, VadConfig
from pedro_protocol import AgentResult, UserUtterance
from pedro_protocol.ipc import OwnerSocket
from pedro_voice.approval import ApprovalGate
from pedro_voice.confirmation import StoreConfirmation
from pedro_voice.conversation import ConversationLog
from pedro_voice.devices import decode_wav, resample
from pedro_voice.speech import PhraseCache, Synthesizer
from pedro_worker.answers import Exchange
from pedro_worker.catalog import Proposal
from pedro_worker.config import WorkerConfig
from pedro_worker.model import ModelError, OpenAICompatibleModel, ProposalModel
from pedro_worker.send_or_drop import Choice
from pedro_worker.store import Store, local_now
from pedro_worker.worker import Worker

ROOT = Path(__file__).resolve().parent.parent
FRAME = 1920
"""80 ms at 24 kHz: what Kyutai's client sends per message."""
FRAME_S = FRAME / SAMPLE_RATE
LOUD = 10 ** (VadConfig().threshold_dbfs / 20)
SLOW_S = 4.7
"""A decision took this long in the owner's live test."""
KEY_TAIL_S = 0.3
"""The talk key stays down this long after the last word."""


HOLD_S, KEY_HOLD_S = 0.5, 0.1
"""Of the client, which needs Moshi's own Python environment and cannot be imported."""


class LocalPolicy:
    """Stands in for Kei: allows every catalog operation but the ones a case denies."""

    def __init__(self, deny: tuple[str, ...] = ()) -> None:
        self._deny = deny

    def evaluate(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
        if tool_name in self._deny:
            return Decision(action=Action.DENY, rule="e2e-eval", reason="kei-proxy deny")
        return Decision(action=Action.ALLOW, rule="e2e-eval", reason="kei-proxy allow")


# Sound in memory and files -----------------------------------------------------------------


def voiced(pcm: Pcm) -> tuple[float, float]:
    """When the sound starts and ends, in seconds, by the bridge's own loudness threshold."""
    frames = pcm[: len(pcm) - len(pcm) % 480].reshape(-1, 480)
    loud = np.flatnonzero(np.sqrt(np.mean(np.square(frames), axis=1)) > LOUD)
    if len(loud) == 0:
        return 0.0, 0.0
    return float(loud[0]) * 0.02, float(loud[-1] + 1) * 0.02


def stray_sound(kind: str) -> Pcm:
    """Sounds that are not speech. The same every time."""
    rng = np.random.default_rng(14)
    if kind == "noise":  # something dragged over a table
        return (0.1 * rng.standard_normal(int(0.7 * SAMPLE_RATE))).astype(np.float32)
    if kind == "clicks":  # three taps on a key
        click = 0.5 * rng.standard_normal(int(0.02 * SAMPLE_RATE))
        gap = np.zeros(int(0.25 * SAMPLE_RATE))
        return np.concatenate([click, gap, click, gap, click]).astype(np.float32)
    raise ValueError(f"unknown sound {kind!r}")


def wav_pcm(wav: bytes) -> Pcm:
    samples, rate = decode_wav(wav)
    return np.asarray(resample(samples, rate, SAMPLE_RATE), dtype=np.float32)


# The devices --------------------------------------------------------------------------------


@dataclass
class Played:
    """One sentence that Pedro said."""

    text: str
    wav: bytes = field(repr=False)
    started: float
    """Monotonic time of the first sound in it, not of the first sample."""
    finished: bool = False
    ended: float | None = None


class TalkKey:
    def __init__(self) -> None:
        self.held = False

    def take_confirm_presses(self) -> list[float]:
        return []


class CapturedSpeaker:
    """Takes as long as a real speaker, and keeps the sound instead of playing it."""

    def __init__(self, voice: RecordedSpeech) -> None:
        self._voice = voice
        self._stop = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self.playing = False
        self.played: list[Played] = []

    async def play(self, wav: bytes) -> bool:
        pcm = wav_pcm(wav)
        self._stop.clear()
        self.playing = True
        item = Played(self._voice.said.get(wav, ""), wav, time.monotonic() + voiced(pcm)[0])
        self.played.append(item)
        try:
            await asyncio.wait_for(self._stop.wait(), len(pcm) / SAMPLE_RATE)
        except TimeoutError:
            item.finished = True
        finally:
            self.playing = False
            item.ended = time.monotonic()
        return item.finished

    def stop(self) -> None:
        """The result voice calls this from a thread."""
        self._loop.call_soon_threadsafe(self._stop.set)


class TroubledModel(OpenAICompatibleModel):
    """The real model, with the trouble of a live test when a turn asks for it. Every phrase
    starts with ``choose``, so nothing else has to fail."""

    trouble: str | None = None
    failed = False
    """A real call failed. Then nothing more is sent in this case: if the model has crashed, a
    request could make the server load it again."""

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.failed:
            raise ModelError("not sent: a call before it failed", server_error=True)
        try:
            return await super()._post(body)
        except ModelError:
            self.failed = True
            raise

    async def choose(self, utterance: str, last: Exchange | None) -> Choice:
        if self.trouble == "fails":
            raise ModelError("the eval made it fail", server_error=True)
        if self.trouble == "slow":
            await asyncio.sleep(SLOW_S)
        return await super().choose(utterance, last)


class FakePi:
    """Stands in for the sandbox's driver: the same made-up answer every time."""

    def __init__(self, says: str, takes_s: float = 0.0) -> None:
        self._says, self._takes_s = says, takes_s
        self.tasks: list[str] = []

    def prepare(self, agent: str) -> None: ...

    def run(self, agent: str, request: AssistantRequest) -> AssistantResult:
        self.tasks.append(request.task)
        time.sleep(self._takes_s)
        return AssistantResult(
            correlation_id=request.correlation_id, status="ok", say=self._says,
            reason=None, proposal=None, draft=None,
        )  # fmt: skip


class RecordedSpeech:
    """Pedro's own text-to-speech, with a record of what failed and what is being made."""

    def __init__(self, inner: Synthesizer) -> None:
        self._inner = inner
        self.active = 0
        self.failures = 0
        self.said: dict[bytes, str] = {}

    async def synthesize(self, text: str) -> bytes:
        self.active += 1
        try:
            wav = await self._inner.synthesize(text)
        except Exception:
            self.failures += 1
            raise
        finally:
            self.active -= 1
        self.said[wav] = text
        return wav


class RecordedHearing:
    """The bridge's speech-to-text client, with a record of what it heard."""

    def __init__(self, inner: AsrClient) -> None:
        self._inner = inner
        self.active = 0
        self.failures = 0
        self.heard: list[str] = []

    def transcribe(self, pcm: Pcm) -> str:
        self.active += 1
        try:
            text = self._inner.transcribe(pcm)
        except AsrError:
            self.failures += 1
            raise
        finally:
            self.active -= 1
        self.heard.append(text)
        return text

    def close(self) -> None:
        self._inner.close()


class Microphone:
    """A Moshi client: streams 80 ms messages in real time, silence when nobody talks."""

    def __init__(self, key: TalkKey) -> None:
        self._key = key
        self._writer = sphn.OpusStreamWriter(SAMPLE_RATE)
        self._speech: Pcm | None = None
        self._said = asyncio.Event()
        self._last_voiced = 0.0
        self._hold = False
        self._release_at = 0.0
        self._off_until = 0.0
        self.ready = asyncio.Event()
        self.state = PedroState.NORMAL
        self.states: list[tuple[PedroState, float]] = []
        """Every change, with its monotonic time."""
        self.moshi_messages = 0
        """Moshi's audio that the client got."""
        self.moshi_while_muted = 0
        """Moshi's audio that arrived although the bridge had said that Moshi is muted."""
        self.moshi_text = ""
        """What was heard of Moshi."""
        self.moshi_loud: list[float] = []
        """When a message with some of Moshi's voice in it arrived, in monotonic time."""
        self._moshi = sphn.OpusStreamReader(SAMPLE_RATE)
        self.closed = False

    async def run(self, url: str) -> None:
        async with connect(url, proxy=None, compression=None, max_size=None) as ws:
            receiving = asyncio.create_task(self._receive(ws))
            try:
                await self._send(ws)
            finally:
                receiving.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await receiving

    def _mic_off(self) -> bool:
        """As ``client/moshi_client.py`` without headphones: off while Pedro speaks."""
        now = time.monotonic()
        if self.state is PedroState.SPEAKING:
            self._off_until = now + HOLD_S
        elif self.state is PedroState.LISTENING:
            self._off_until = min(self._off_until, now + KEY_HOLD_S)
        return now < self._off_until

    async def say(self, pcm: Pcm, *, key: bool = False) -> float:
        """Say it, in real time. Returns the monotonic time of the last sound."""
        if self.closed:
            return self._last_voiced
        self._said.clear()
        self._hold = key
        self._speech = pcm
        await self._said.wait()
        return self._last_voiced

    async def _send(self, ws: ClientConnection) -> None:
        start, n = time.monotonic(), 0
        speech, at, end = np.zeros(0, np.float32), 0, 0.0
        while not self.closed:
            if self._speech is not None:
                speech, at, self._speech = self._speech, 0, None
                end = voiced(speech)[1] * SAMPLE_RATE
                self._key.held = self._hold
            frame = np.zeros(FRAME, np.float32)
            part = speech[at : at + FRAME]
            frame[: len(part)] = part
            if self._mic_off() and self._key.held:  # the other cases have an open mic
                frame[:] = 0
            # A real microphone has a frame when its time is over.
            n += 1
            await asyncio.sleep(max(0.0, start + n * FRAME_S - time.monotonic()))
            page = bytes(self._writer.append_pcm(frame))
            if page:
                try:
                    await ws.send(bytes([MoshiKind.AUDIO]) + page)
                except ConnectionClosed:
                    break
            if len(part):
                if at < end:
                    self._last_voiced = time.monotonic()
                at += FRAME
                if at >= len(speech):
                    self._release_at = time.monotonic() + (KEY_TAIL_S if self._key.held else 0)
            if at and at >= len(speech) and time.monotonic() >= self._release_at:
                self._key.held = False
                speech, at = np.zeros(0, np.float32), 0
                self._said.set()
        self.closed = True
        self._said.set()

    async def _receive(self, ws: ClientConnection) -> None:
        with contextlib.suppress(ConnectionClosed):
            async for message in ws:
                if not isinstance(message, bytes) or not message:
                    continue
                self.ready.set()
                if message[0] == PEDRO_STATE:
                    self.state = PedroState(message[1])
                    self.states.append((self.state, time.monotonic()))
                elif message[0] == MoshiKind.AUDIO:
                    self.moshi_messages += 1
                    self.moshi_while_muted += self.state is not PedroState.NORMAL
                    with contextlib.suppress(ValueError):
                        pcm = self._moshi.append_bytes(message[1:])
                        if len(pcm) and voiced(pcm)[1]:
                            self.moshi_loud.append(time.monotonic())
                elif message[0] == PEDRO_LINE and message[1] == Who.MOSHI:
                    self.moshi_text += message[3:].decode(errors="replace") + "\n"
        self.closed = True


# Sample data --------------------------------------------------------------------------------


def sample_data(target: Path, now: datetime) -> None:
    """The fixture mailbox and calendar, moved from their own day to now."""
    mailbox = target / "mailbox"
    mailbox.mkdir()
    for path in sorted((ROOT / "fixtures" / "mailbox").glob("*.eml")):
        text = path.read_text()
        [date] = re.findall(r"^Date: (.*)$", text, re.MULTILINE)
        moved = now - (FIXTURE_NOW - parsedate_to_datetime(date))
        new = text.replace(f"Date: {date}", f"Date: {format_datetime(moved)}", 1)
        (mailbox / path.name).write_text(new)
    calendar = (ROOT / "fixtures" / "calendar.ics").read_text()

    def move(found: re.Match[str]) -> str:
        day = datetime.strptime(found[0], "%Y%m%d").date()
        return f"{now.date() + (day - FIXTURE_NOW.date()):%Y%m%d}"

    (target / "calendar.ics").write_text(
        re.sub(r"(?<=[:=])20\d{6}(?=T|$)", move, calendar, flags=re.M)
    )


# The stack ----------------------------------------------------------------------------------


class RecordingWorker(Worker):
    """The product's worker, with a record of what went in and came out."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.received: list[UserUtterance] = []
        self.results: list[AgentResult] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        """Every valid tool call the brain asked for, also one that was then refused."""

    async def _run_call(
        self,
        record: Any,
        utterance: UserUtterance,
        proposal: Proposal,
        *args: Any,
        **kwargs: Any,
    ) -> str | AgentResult:
        self.calls.append((proposal.operation, proposal.args_dict()))
        return await super()._run_call(record, utterance, proposal, *args, **kwargs)

    async def handle(self, utterance: UserUtterance) -> AgentResult:
        self.received.append(utterance)
        result = await super().handle(utterance)
        self.results.append(result)
        return result


@dataclass
class Stack:
    """Everything that is running for one case."""

    worker: RecordingWorker
    voice: ResultVoice
    bridge: Bridge
    hearing: RecordedHearing
    speech: RecordedSpeech
    speaker: CapturedSpeaker
    mic: Microphone
    pi: FakePi | None = None
    made_to_fail: int = 0
    """Requests that failed because the case wanted it."""
    vad_gap_s: float = VadConfig().silence_gap_ms / 1000

    @property
    def working(self) -> bool:
        """Something is being heard, decided, spoken, or is about to be."""
        return bool(
            self.hearing.active
            or self.speech.active
            or self.speaker.playing
            or len(self.worker.received) > len(self.worker.results)
            or self.bridge.counters.utterances_emitted > len(self.worker.received)
            or (self.voice.approver is not None and self.voice.approver.running)
        )

    @property
    def failed_calls(self) -> dict[str, int]:
        """Model calls that failed, by model. Any makes the run invalid."""
        counters = self.bridge.counters
        return {
            "brain": sum(
                e.reason_class in LOOP_UNANSWERED for e in self.worker.audit.entries if not e.step
            )
            - self.made_to_fail,
            "speech-to-text": self.hearing.failures,
            "speech": self.speech.failures,
            "moshi": counters.upstream_connect_failures + counters.upstream_ended_sessions,
        }


@contextlib.asynccontextmanager
async def running(
    root: Path,
    config: WorkerConfig,
    *,
    model: ProposalModel,
    asr: AsrClient,
    tts: Synthesizer,
    upstream: Upstream | None,
    policy: LocalPolicy,
    workflows: list[dict[str, str]],
    pi: FakePi | None = None,
) -> AsyncIterator[Stack]:
    """Start the product for one case, and the client that talks to it."""
    store = Store.open(config.state_db)
    for n, wf in enumerate(workflows):
        store.create_workflow(wf["operation"], wf["daily_at"], key=f"seed-{n}", now=local_now())
    worker = RecordingWorker(config, model, policy, store=store, driver=pi)
    speech = RecordedSpeech(tts)
    speaker = CapturedSpeaker(speech)
    key = TalkKey()
    log = ConversationLog.of(config)
    voice = ResultVoice(
        config,
        PhraseCache(speech),  # as in the product: the fixed lines are made before the case
        speaker,
        None,
        Approval(
            ApprovalGate(window_s=10.0),
            StoreConfirmation(config, evaluator=policy),
            key,
            talk_key="the space bar",
        ),
        log,
    )
    hearing = RecordedHearing(asr)
    bridge = Bridge(
        BridgeConfig("127.0.0.1", 0, upstream, max_sessions=1),
        LfmSttFactory(hearing),  # type: ignore[arg-type]  # same methods as AsrClient
        OwnerSocket.bind(config.utterance_socket),
        voice,
    )
    mic = Microphone(key)
    stop = asyncio.Event()
    await bridge.start()
    tasks = [asyncio.create_task(worker.run(stop))]
    try:
        async with asyncio.timeout(60):
            while worker.counters.connects == 0 or voice._reading is None:  # noqa: ASYNC110
                await asyncio.sleep(0.05)  # both ends of both sockets
            await asyncio.sleep(0.2)
            tasks.append(asyncio.create_task(mic.run(f"ws://127.0.0.1:{bridge.port}{CHAT_PATH}")))
            await mic.ready.wait()  # Moshi's handshake, or its first message
        yield Stack(worker, voice, bridge, hearing, speech, speaker, mic, pi)
    finally:
        mic.closed = True
        stop.set()
        for task in tasks:
            with contextlib.suppress(TimeoutError, WebSocketException, OSError):
                await asyncio.wait_for(task, 10)
        await bridge.stop()
        store.close()


async def line_over(stack: Stack, played: int, *, limit_s: float = 20.0) -> bool:
    """Wait until the line while Pi works has been said. ``False``: it never was."""
    until = time.monotonic() + limit_s
    while time.monotonic() < until:
        if any(p.text == TEXT_LOOKING and p.ended for p in stack.speaker.played[played:]):
            return True
        await asyncio.sleep(0.05)
    return False


async def reading(stack: Stack, played: int, part: int, *, limit_s: float = 20.0) -> bool:
    """Wait until this part of a read-back (0 the change, 1 how to answer) has begun."""
    until = time.monotonic() + limit_s
    while time.monotonic() < until:
        said = stack.speaker.played[played:]
        if len(said) > part and time.monotonic() - said[part].started > 0.5:
            return said[part].ended is None
        await asyncio.sleep(0.02)
    return False


def phrases(pcm: Pcm) -> Iterator[Pcm]:
    """Captured speech in the pieces that speech-to-text gets from the bridge."""
    vad = EnergyVad()
    quiet = np.zeros(SAMPLE_RATE, np.float32)
    for segment in vad.feed(np.concatenate([pcm, quiet])):
        yield segment.pcm


async def idle(stack: Stack, *, quiet_s: float = 2.5, limit_s: float = 45.0) -> bool:
    """Wait until nothing has happened for ``quiet_s``. ``False``: it never became quiet."""
    until = time.monotonic() + limit_s
    since = time.monotonic()
    while time.monotonic() < until:
        if stack.working:
            since = time.monotonic()
        elif time.monotonic() - since >= quiet_s:
            return True
        await asyncio.sleep(0.05)
    return False
