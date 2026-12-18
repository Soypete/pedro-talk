"""The talk key: its name, which app it counts in, and taps that are no talking."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
import pytest

from pedro_bridge.stt import AudioChunk, LfmStt
from pedro_bridge.vad import EnergyVad, Segment
from pedro_voice.approver import TEXT_WINDOW_CLOSED, need_key_text
from pedro_voice.config import KeysConfig, key_name
from pedro_voice.conversation import ConversationLog
from pedro_voice.devices import PynputKeys

from .asr_fakes import ogg_pages, silence, tone
from .helpers import eventually
from .test_moshi_approval import Asr, Moshi, moshi  # noqa: F401 - a fixture


@pytest.mark.parametrize(
    ("key", "name"),
    [("space", "the space bar"), ("alt_r", "the right Option key"), ("cmd", "the Command key"),
     ("f13", "the F13 key"), ("k", "the K key"), ("caps_lock", "the caps lock key")],
)  # fmt: skip
def test_a_key_has_a_plain_name(key: str, name: str) -> None:
    assert key_name(key) == name


def test_the_hint_names_the_key() -> None:
    assert need_key_text("the space bar").startswith("Hold the space bar while you say yes.")


# How an approval ends -------------------------------------------------------------------------


def events(path: Path) -> list[tuple[str, str]]:
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    return [(e["pending_id"], e["event"]) for e in lines if e["kind"] == "voice_approval"]


@pytest.fixture
def logged(moshi: Moshi, root: Path) -> Path:  # noqa: F811
    path = root / "logs" / "approvals.jsonl"
    log = ConversationLog()
    log.open(path)
    assert moshi.voice.approver is not None
    moshi.voice.approver._log = log
    return path


async def test_when_the_time_is_over_pedro_says_so_and_it_is_logged(
    moshi: Moshi,  # noqa: F811
    logged: Path,
) -> None:
    pid = await moshi.ask()
    await moshi.waiting()
    await asyncio.sleep(3.0)
    await eventually(lambda: moshi.speaker.spoken[-1] == TEXT_WINDOW_CLOSED)
    assert TEXT_WINDOW_CLOSED == "I didn't hear a yes in time, so nothing was changed."
    assert events(logged)[-1] == (pid, "window_closed")


async def test_a_read_back_that_is_replaced_is_logged(
    moshi: Moshi,  # noqa: F811
    logged: Path,
) -> None:
    first = await moshi.ask()
    await moshi.waiting()
    second = await moshi.ask()
    await eventually(lambda: (second, "window_opened") in events(logged))
    assert (first, "replaced") in events(logged)


async def test_an_error_does_not_end_the_clock_of_the_approval(
    moshi: Moshi,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = moshi.voice.notices.release
    failed: list[int] = []

    def broken() -> None:
        if not failed:
            failed.append(1)
            raise RuntimeError("once")
        release()

    monkeypatch.setattr(moshi.voice.notices, "release", broken)
    await eventually(lambda: bool(failed))
    await moshi.ask()
    await moshi.waiting()
    await asyncio.sleep(3.0)
    await eventually(lambda: moshi.speaker.spoken[-1] == TEXT_WINDOW_CLOSED)


# Where it counts ------------------------------------------------------------------------------


class Desktop:
    """pynput and Quartz, with one app in front."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.front: str | None = "Ghostty"
        keyboard = SimpleNamespace(
            Key=SimpleNamespace(space="space"), KeyCode=None, Listener=lambda **_: None
        )
        pynput = ModuleType("pynput")
        pynput.keyboard = keyboard  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "pynput", pynput)
        quartz = ModuleType("Quartz")
        quartz.kCGWindowListOptionOnScreenOnly = 1  # type: ignore[attr-defined]
        quartz.kCGWindowListExcludeDesktopElements = 16  # type: ignore[attr-defined]
        quartz.kCGNullWindowID = 0  # type: ignore[attr-defined]
        quartz.CGWindowListCopyWindowInfo = self.windows  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "Quartz", quartz)

    def windows(self, _options: int, _window: int) -> list[dict[str, Any]] | None:
        if self.front is None:
            return None
        return [
            {"kCGWindowLayer": 25, "kCGWindowOwnerName": "Control Center"},  # the menu bar
            {"kCGWindowLayer": 0, "kCGWindowOwnerName": self.front},
            {"kCGWindowLayer": 0, "kCGWindowOwnerName": "Ghostty"},
        ]


def test_the_key_counts_only_in_the_named_apps(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = Desktop(monkeypatch)
    keys = PynputKeys("space", None, ("ghostty", "python3"))
    for front, counts in (("Ghostty", True), ("python3", True), ("Mail", False), (None, False)):
        desktop.front = front
        keys._on_press("space")
        assert keys.held is counts, front
        keys._on_release("space")
        assert not keys.held


def test_a_key_that_went_down_in_another_app_stays_out(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = Desktop(monkeypatch)
    keys = PynputKeys("space", None, ("Ghostty",))
    desktop.front = "Mail"
    keys._on_press("space")
    desktop.front = "Ghostty"
    keys._on_press("space")  # macOS repeats a key that is down
    assert not keys.held


def test_without_names_it_counts_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = Desktop(monkeypatch)
    desktop.front = None
    keys = PynputKeys("space", None)
    keys._on_press("space")
    assert keys.held
    assert KeysConfig().only_in == ()


# Taps -----------------------------------------------------------------------------------------


def heard(pcm: Any, key: tuple[int, int]) -> list[Segment]:
    """The phrases from a sound, with the key down between two times in ms."""
    stt = LfmStt(Asr(), EnergyVad())  # type: ignore[arg-type]
    out: list[Segment] = []
    for i, page in enumerate(ogg_pages(pcm)):
        at = i * 80
        work = stt.push(AudioChunk(page, at, push_to_talk=key[0] <= at < key[1]))
        out += [w for w in work if isinstance(w, Segment)]
        if key[0] <= at < key[0] + 160:
            assert not stt._ptt.talking
    return out


def test_a_tap_neither_cuts_nor_starts_a_phrase() -> None:
    sentence = np.concatenate([silence(400), tone(1600), silence(1200)])
    [phrase] = heard(sentence, (960, 1120))
    assert not phrase.push_to_talk
    assert phrase.ended_ms - phrase.started_ms > 1500
    assert heard(silence(2400), (960, 1120)) == []


def test_a_held_key_is_a_phrase_from_its_press() -> None:
    sound = np.concatenate([silence(800), tone(800), silence(1200)])
    [phrase] = heard(sound, (800, 1680))
    assert phrase.push_to_talk
    assert phrase.started_ms == 800
