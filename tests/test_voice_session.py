"""One scripted voice session, end to end: ask, read back, approve, and hear it when due.

The sockets, the store, the confirmation and the scheduler are real. The model, Kei,
audio and speech are fakes, and so is the step the worker does not do yet (design task
4): sending a due reminder as a ``Notification``.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta
from pathlib import Path

from pedro_bridge.vad import VadConfig
from pedro_protocol import Notification, NotificationKind
from pedro_voice.approval import ApprovalGate, Heard
from pedro_voice.capture import Segmenter
from pedro_voice.config import TimingConfig
from pedro_voice.confirmation import StoreConfirmation
from pedro_voice.link import SocketLink
from pedro_voice.loop import VoiceLoop
from pedro_worker.audit import AuditLog
from pedro_worker.handlers import FixtureHandlers
from pedro_worker.policy import build_evaluator
from pedro_worker.scheduler import Scheduler
from pedro_worker.store import local_now
from pedro_worker.worker import Worker

from .test_voice_e2e import SilentMic, until
from .test_voice_loop import _Source
from .test_worker import make
from .voice_fakes import (
    FakeClock,
    FakeSpeaker,
    ScriptedKeys,
    ScriptedTranscriber,
    ScriptedTts,
    typed,
)
from .worker_fakes import ScriptedKei, ScriptedModel, call

REMINDER = call("set_reminder", {"in_minutes": 20, "text": "stretch"})


class NotifyingSink:
    def __init__(self, worker: Worker) -> None:
        self._worker = worker

    def deliver(self, item_id: str, text: str) -> None:
        due = Notification(f"{item_id}@once", "fire-1", NotificationKind.REMINDER, text)
        self._worker.outbox.put_nowait(due)  # type: ignore[arg-type]


async def test_a_reminder_from_the_request_to_the_spoken_reminder(root: Path) -> None:
    kei = ScriptedKei()
    worker = typed(make(root, ScriptedModel(REMINDER), kei))
    evaluator = build_evaluator(worker.config.kei, "pedro-realtime", client=kei)
    clock = FakeClock()
    speaker = FakeSpeaker(clock)
    link = SocketLink(worker.config)
    await link.start()
    voice = VoiceLoop(
        link=link,
        confirmation=StoreConfirmation(worker.config, evaluator=evaluator),
        transcriber=_Source(ScriptedTranscriber([])),
        tts=ScriptedTts(),
        speaker=speaker,
        keys=ScriptedKeys(clock),
        segmenter=Segmenter(VadConfig()),
        gate=ApprovalGate(window_s=10.0),
        timing=TimingConfig(),
        brain_host="pedrogpt",
        clock=clock,
    )
    log = root / "dev" / "conversation.jsonl"
    voice.log.open(log)
    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(worker.run(stop)),
        asyncio.create_task(voice.run(SilentMic(), stop)),
    ]
    try:
        await until(lambda: worker.counters.connects == 1)

        # A TV asks first. Without the talk key it is not a request.
        await voice.handle_heard(Heard("remind me to buy this today", 1.0, 2.0, False))
        assert voice.counters.requests_sent == 0

        await voice.handle_heard(Heard("remind me to stretch in twenty minutes", 3.0, 4.5, True))
        await until(lambda: voice.gate.pending is not None)
        read_back = speaker.played[0]
        assert re.match(
            r"Remind you (tomorrow )?at \d{1,2}(:\d\d)? [ap]m: stretch\.$", read_back
        )
        assert worker.store.active() == []

        # The TV says yes, then the owner does, with the key.
        await voice.handle_heard(Heard("yes", clock.now, clock.now + 0.5, False))
        assert worker.store.active() == []
        await voice.handle_heard(Heard("yes", clock.now, clock.now + 0.5, True))
        [item] = worker.store.active()
        assert (item.kind, item.text) == ("reminder", "stretch")

        # Twenty-one minutes later it is due, and it fires once.
        scheduler = Scheduler(
            worker.store, evaluator, FixtureHandlers(store=worker.store), worker.config.identity,
            NotifyingSink(worker), AuditLog(None), now=lambda: local_now() + timedelta(minutes=21),
        )  # fmt: skip
        assert await scheduler.tick() == [(f"{item.id}@once", "delivered")]
        assert await scheduler.tick() == []
        await until(lambda: speaker.played[-1:] == ["Reminder: stretch"])
        assert speaker.played.count("Reminder: stretch") == 1
    finally:
        stop.set()
        await asyncio.gather(*tasks)
        await link.close()

    entries = [json.loads(line) for line in log.read_text().splitlines()]
    assert [e["text"] for e in entries if e["kind"] == "voice_spoken"] == speaker.played
    assert [e["event"] for e in entries if e["kind"] == "voice_approval"] == [
        "read_back", "window_opened", "refused", "approved", "ran",
    ]  # fmt: skip
    assert "buy this today" not in log.read_text()
