"""A yes may start as soon as the change has been read, also while Pedro still explains how."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import pytest

from pedro_bridge.moshi import PedroState
from pedro_bridge.stt import Transcript
from pedro_voice.approval import ApprovalGate, Heard, VerdictKind
from pedro_voice.approver import TEXT_DECLINED, TEXT_UNHEARD, read_back_text
from pedro_voice.confirmation import ReadBack

from .helpers import eventually
from .test_delegate import DINNER
from .test_moshi_approval import Moshi, moshi  # noqa: F401 - a fixture

CHANGE = f'Ask dinner to search: "{DINNER}"?'
HOW = "Hold the talk key and say yes, or press the confirm key."
PID = "p-0a1b2c3d"


# The gate and the words -----------------------------------------------------------------------


def test_the_time_for_the_answer_counts_from_the_end_of_the_instruction() -> None:
    gate = ApprovalGate(window_s=10.0)
    gate.open(PID, now=100.0)
    gate.extend(PID, now=103.0)
    assert gate.expire(now=112.9) is None
    yes = Heard("yes", 100.0, 112.9, push_to_talk=True)  # from the first moment of the window
    assert gate.on_heard(yes).kind is VerdictKind.CONFIRM
    gate.extend(PID, now=104.0)  # used: nothing opens again
    assert gate.pending is None


def test_only_its_own_window_is_extended() -> None:
    gate = ApprovalGate(window_s=10.0)
    gate.open(PID, now=100.0)
    gate.extend("p-ffffffff", now=105.0)
    assert gate.expire(now=110.1) == PID


def test_the_read_back_is_short_and_has_two_parts() -> None:
    back = ReadBack(PID, "set_reminder", "Remind you at 2:55 pm: water the plants.")
    assert read_back_text(back, confirm_key=False, talk_key="the space bar") == (
        "Remind you at 2:55 pm: water the plants.",
        "Hold the space bar and say yes.",
    )


# In the bridge --------------------------------------------------------------------------------


class SlowSpeaker:
    """Each sound plays until the test ends it or Pedro stops it."""

    def __init__(self) -> None:
        self.playing = False
        self.spoken: list[str] = []
        self.cut: list[str] = []
        self._over = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._stopped = False

    async def play(self, wav: bytes) -> bool:
        self._over.clear()
        self._stopped = False
        self.spoken.append(wav.decode())
        self.playing = True
        await self._over.wait()
        self.playing = False
        if self._stopped:
            self.cut.append(wav.decode())
        return not self._stopped

    def end(self) -> None:
        self._over.set()

    def stop(self) -> None:  # from a thread
        self._stopped = True
        self._loop.call_soon_threadsafe(self._over.set)


class Owner:
    """The rig with a speaker that takes time, and a key that the owner holds."""

    def __init__(self, moshi: Moshi) -> None:  # noqa: F811
        self.moshi = moshi
        self.speaker = SlowSpeaker()
        moshi.voice.speaker = self.speaker
        self.pressed = 0.0

    async def hears(self, text: str, times: int = 1) -> None:
        def now() -> bool:
            return self.speaker.playing and self.speaker.spoken.count(text) == times

        await eventually(now)
        assert self.speaker.spoken[-1] == text

    def press(self) -> None:
        self.moshi.keys.held = True
        self.pressed = time.monotonic()

    async def says(self, text: str) -> None:
        """What was said since the press, until now."""
        await asyncio.sleep(0.02)
        self.moshi.keys.held = False
        now = time.monotonic()
        length = round((now - self.pressed) * 1000)
        await self.moshi.voice.heard(Transcript(text, 0, length, True, arrived_ms=0), now)

    def interrupts(self) -> None:
        """The key was down for longer than a tap, so the bridge takes it as talking."""
        self.moshi.voice.activity("s-test-1", True, speaking=True, talking=True)

    async def silent(self) -> None:
        count = len(self.speaker.spoken)
        await asyncio.sleep(0.4)
        assert len(self.speaker.spoken) == count


@pytest.fixture
async def owner(moshi: Moshi) -> Owner:  # noqa: F811
    return Owner(moshi)


async def test_a_press_during_the_instruction_stops_it_and_the_same_phrase_counts(
    owner: Owner,
) -> None:
    await owner.moshi.ask()
    await owner.hears(CHANGE)
    assert owner.moshi.gate.pending is None
    owner.speaker.end()
    await owner.hears(HOW)
    owner.press()
    await eventually(lambda: owner.speaker.cut == [HOW])
    await owner.says("Yes.")
    await eventually(lambda: owner.moshi.agent.calls == [("dinner", DINNER)])


async def test_without_a_press_the_window_stays_open_after_the_instruction(owner: Owner) -> None:
    await owner.moshi.ask()
    await owner.hears(CHANGE)
    owner.speaker.end()
    await owner.hears(HOW)
    owner.speaker.end()
    await eventually(lambda: not owner.speaker.playing)
    owner.press()
    await owner.says("Yes.")
    await eventually(lambda: owner.moshi.agent.calls == [("dinner", DINNER)])


async def test_a_press_during_the_change_voids_it_and_it_is_read_once_more(owner: Owner) -> None:
    await owner.moshi.ask()
    await owner.hears(CHANGE)
    owner.press()
    owner.interrupts()
    await eventually(lambda: owner.speaker.cut == [CHANGE])
    await owner.says("Yes.")
    assert owner.moshi.gate.pending is None
    await owner.hears(f"Once more. {CHANGE}")
    assert owner.moshi.agent.calls == []
    owner.speaker.end()
    await owner.hears(HOW)
    owner.press()
    await owner.says("Yes.")
    await eventually(lambda: owner.moshi.agent.calls == [("dinner", DINNER)])


async def test_a_key_that_is_down_when_the_change_ends_voids_it(owner: Owner) -> None:
    """The last word was played, but the phrase began before it."""
    await owner.moshi.ask()
    await owner.hears(CHANGE)
    owner.press()
    owner.speaker.end()
    await eventually(lambda: not owner.speaker.playing)
    await owner.says("Yes.")
    await owner.hears(f"Once more. {CHANGE}")
    assert owner.moshi.gate.pending is None
    assert owner.moshi.agent.calls == []


async def test_a_press_right_after_the_change_counts(owner: Owner) -> None:
    await owner.moshi.ask()
    await owner.hears(CHANGE)
    owner.speaker.end()
    await owner.moshi.waiting()
    owner.press()
    await owner.says("Yes.")
    await eventually(lambda: owner.moshi.agent.calls == [("dinner", DINNER)])


async def test_a_tap_during_the_change_changes_nothing(owner: Owner) -> None:
    await owner.moshi.ask()
    await owner.hears(CHANGE)
    owner.press()
    await asyncio.sleep(0.05)
    owner.moshi.keys.held = False
    owner.speaker.end()
    await owner.hears(HOW)
    assert owner.moshi.gate.pending is not None


async def test_it_is_read_again_at_most_once(owner: Owner) -> None:
    pid = await owner.moshi.ask()
    for text in (CHANGE, f"Once more. {CHANGE}"):
        await owner.hears(text)
        owner.interrupts()
        await eventually(lambda: not owner.speaker.playing)
    await owner.hears(TEXT_UNHEARD)
    owner.speaker.end()
    await owner.silent()
    assert owner.moshi.confirmation.read_back(pid) is None


async def test_a_no_during_the_change_cancels_it(owner: Owner) -> None:
    pid = await owner.moshi.ask()
    await owner.hears(CHANGE)
    owner.press()
    owner.interrupts()
    await owner.says("No.")
    await owner.hears(TEXT_DECLINED)
    owner.speaker.end()
    await owner.silent()
    assert owner.moshi.confirmation.read_back(pid) is None
    assert owner.moshi.agent.calls == []


async def test_the_change_counts_as_heard_when_the_instruction_cannot_be_made(
    owner: Owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    fails: Callable[[str], bool] = lambda text: text == HOW  # noqa: E731
    monkeypatch.setattr(owner.moshi.voice.tts, "fail_on", fails)
    await owner.moshi.ask()
    await owner.hears(CHANGE)
    owner.speaker.end()
    await owner.moshi.waiting()
    owner.press()
    await owner.says("Yes.")
    await eventually(lambda: owner.moshi.agent.calls == [("dinner", DINNER)])


async def test_the_client_is_told_to_open_the_mic_for_the_key(owner: Owner) -> None:
    voice = owner.moshi.voice
    await owner.moshi.ask()
    await owner.hears(CHANGE)
    owner.press()
    assert voice.moshi_state() is PedroState.SPEAKING  # never while there is sound
    owner.moshi.keys.held = False
    owner.speaker.end()
    await owner.hears(HOW)
    owner.press()
    await eventually(lambda: not owner.speaker.playing)
    await eventually(lambda: voice.moshi_state() is PedroState.LISTENING)
    owner.moshi.keys.held = False
    assert voice.moshi_state() is PedroState.MUTED
