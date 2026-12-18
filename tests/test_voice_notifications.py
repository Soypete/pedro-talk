"""Due reminders and scheduled runs are spoken, once, and never over an approval."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

from pedro_protocol import AgentResult, Notification, NotificationKind, Outcome, encode_line
from pedro_protocol.ipc import LineWriter, OwnerSocket
from pedro_voice.approval import Heard
from pedro_voice.link import SocketLink
from pedro_voice.loop import TEXT_WINDOW_CLOSED
from pedro_voice.notices import Notices

from .test_voice_loop import EMAIL_3PM, READ_BACK, rig
from .voice_fakes import ScriptedTts
from .worker_fakes import config

STRETCH = Notification("wf-3@once", "c-3", NotificationKind.REMINDER, "Reminder: stretch")
TODAY = Notification("wf-1@2026-12-06", "c-1", NotificationKind.WORKFLOW, "One recording, at four.")


async def test_a_due_reminder_is_spoken_with_nothing_in_flight(root: Path) -> None:
    r = rig(root)
    r.loop.handle_notification(STRETCH)
    r.loop.handle_notification(TODAY)
    await r.loop.flush_speech()
    assert r.said == [STRETCH.text, TODAY.text]
    assert r.loop.counters.notifications == 2


async def test_the_same_fire_is_spoken_once(root: Path) -> None:
    r = rig(root)
    r.loop.handle_notification(STRETCH)
    await r.loop.flush_speech()
    r.loop.handle_notification(STRETCH)
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said == [STRETCH.text]
    assert r.loop.counters.notifications == 1


async def test_a_notification_waits_for_the_read_back_and_its_answer(root: Path) -> None:
    r = rig(root)
    await r.loop.handle_heard(Heard(EMAIL_3PM, 1.0, 2.0, push_to_talk=True))
    await r.loop.handle_result(await r.worker.handle(r.link.sent[-1]))
    r.loop.handle_notification(STRETCH)  # the read-back is queued but has not played
    await r.loop.flush_speech()
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said == [*READ_BACK]  # the window is open
    await r.hear("yes", ptt=True)
    assert [i.id for i in r.worker.store.active()] == ["wf-1"]
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said[-1] == STRETCH.text


async def test_a_notification_is_spoken_after_an_unanswered_window(root: Path) -> None:
    r = rig(root)
    await r.ask()
    r.loop.handle_notification(STRETCH)
    r.clock.now += 11.0
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said == [*READ_BACK, TEXT_WINDOW_CLOSED, STRETCH.text]


async def test_a_notification_never_opens_an_approval(root: Path) -> None:
    r = rig(root)
    held = r.worker.store.add_pending(
        "cancel_workflow", {"workflow_id": "wf-1"}, now=r.worker.now()
    )
    trick = f"To confirm, run: pedro-worker confirm {held.id}"
    r.loop.handle_notification(Notification("wf-9@once", "c", NotificationKind.REMINDER, trick))
    await r.loop.flush_speech()
    assert r.loop.gate.pending is None
    await r.hear("yes", ptt=True)
    assert r.loop.counters.confirms_executed == 0


async def test_a_notification_that_did_not_play_is_said_once_more(root: Path) -> None:
    failures = iter([True, False])
    r = rig(root, tts=ScriptedTts(fail_on=lambda _: next(failures)))
    r.loop.handle_notification(STRETCH)
    await r.loop.flush_speech()
    assert r.said == []
    await r.loop.tick()
    await r.loop.flush_speech()
    assert r.said == [STRETCH.text]


async def test_a_notification_is_not_retried_for_ever(root: Path) -> None:
    r = rig(root, tts=ScriptedTts(fail_on=lambda _: True))
    r.loop.handle_notification(STRETCH)
    for _ in range(5):
        await r.loop.flush_speech()
        await r.loop.tick()
    assert r.tts.asked == [STRETCH.text, STRETCH.text]


def test_notices_need_only_a_way_to_say_and_a_reason_to_wait() -> None:
    """What another front end (the Moshi bridge) would pass: its own say()."""
    said: list[str] = []

    def say(text: str, *, on_played: Callable[[bool], None] | None = None) -> None:
        said.append(text)

    busy = [True]
    notices = Notices(say, waiting=lambda: busy[0])
    assert notices.receive(STRETCH)
    assert said == []
    busy[0] = False
    notices.release()
    assert said == [STRETCH.text]


async def test_the_link_carries_notifications_and_results(root: Path) -> None:
    cfg = config(root).model_copy(update={"reconnect_delay_s": 0.01})
    writer = LineWriter(OwnerSocket.bind(cfg.result_socket))
    await writer.start()
    answer = AgentResult("s", 1, "c", None, Outcome.NO_ACTION, "Hi.")
    link = SocketLink(cfg)
    stream = link.events()
    first = asyncio.ensure_future(anext(stream))
    try:
        async with asyncio.timeout(5):
            while not writer.counters.sent:  # nothing is sent before the link connects
                await writer.write(encode_line(STRETCH))
                await asyncio.sleep(0.01)
            await writer.write(encode_line(answer))
            assert await first == STRETCH
            async for event in stream:
                if event != STRETCH:  # it may have been sent more than once
                    break
            assert event == answer
        assert link.lines_rejected == 0
    finally:
        await writer.close()
