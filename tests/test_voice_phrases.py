"""Pedro's fixed phrases: natural, honest, rotated while waiting, and made at start."""

from __future__ import annotations

import itertools
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pedro_voice import __main__ as voice_main
from pedro_voice import approver, devices, loop
from pedro_voice.approval import Heard
from pedro_voice.brain import check_brain
from pedro_voice.config import VoiceConfig
from pedro_voice.loop import (
    ACK_PHRASES,
    FIXED_PHRASES,
    SLOW_PHRASES,
    TEXT_GAVE_UP,
    TEXT_SLOW,
    TEXT_WORKER_DOWN,
)
from pedro_worker import confirm
from pedro_worker import worker as worker_module
from pedro_worker.config import WorkerConfig

from .test_voice_loop import rig
from .voice_fakes import ScriptedTts

HERE = Path(__file__).resolve().parent.parent
INTERNALS = re.compile(r"\b(brain|kei|worker|model|host|server|checking|pedrogpt|this mac)\b", re.I)


def texts(module: object) -> list[str]:
    """Every ``TEXT_*`` phrase a module defines or re-exports."""
    return [v for k, v in vars(module).items() if k.startswith("TEXT_") and isinstance(v, str)]


def test_the_waiting_phrases() -> None:
    assert ACK_PHRASES == ("Let me see.", "One sec.", "Hmm, let me think.", "Give me a moment.")
    assert SLOW_PHRASES[0] == TEXT_SLOW == "Still working on it."


async def test_slow_requests_rotate_the_waiting_phrases(root: Path) -> None:
    r = rig(root)
    for _ in range(9):
        await r.loop.handle_heard(Heard("tell a joke", r.clock.now, r.clock.now + 0.5, True))
        r.clock.now += 2.0
        await r.loop.tick()
        await r.loop.flush_speech()
        await r.loop.handle_result(await r.worker.handle(r.link.sent[-1]))
    await r.loop.flush_speech()
    waits = [t for t in r.said if t in ACK_PHRASES]
    assert waits == [*ACK_PHRASES, *ACK_PHRASES, ACK_PHRASES[0]]
    assert all(a != b for a, b in itertools.pairwise(waits))


async def test_a_quick_answer_does_not_use_up_a_waiting_phrase(root: Path) -> None:
    r = rig(root)
    for wait_s in (2.0, 0.5, 2.0):
        await r.loop.handle_heard(Heard("tell a joke", r.clock.now, r.clock.now + 0.5, True))
        r.clock.now += wait_s
        await r.loop.tick()
        await r.loop.flush_speech()
        await r.loop.handle_result(await r.worker.handle(r.link.sent[-1]))
    await r.loop.flush_speech()
    assert [t for t in r.said if t in ACK_PHRASES] == list(ACK_PHRASES[:2])


@pytest.mark.parametrize("module", [loop, approver, confirm, worker_module])
def test_no_spoken_phrase_names_the_internals(module: object) -> None:
    named = [t for t in (*texts(module), *ACK_PHRASES, *SLOW_PHRASES) if INTERNALS.search(t)]
    # The one exception: the owner has to know which account to link.
    assert [t for t in named if t != worker_module.TEXT_LINK] == []


def test_the_failure_phrases_say_nothing_was_done() -> None:
    for text in (TEXT_GAVE_UP, TEXT_WORKER_DOWN, worker_module.TEXT_MODEL_DOWN):
        assert text.endswith(", so I did nothing.")


class Stop(Exception):
    pass


async def start_voice(monkeypatch: pytest.MonkeyPatch, worker: WorkerConfig) -> ScriptedTts:
    """The real ``run_live`` up to its first socket, with fake audio and speech."""

    async def stop(_self: object) -> None:
        raise Stop

    tts = ScriptedTts()
    audio = SimpleNamespace(query_devices=lambda *_: {"name": "x", "default_samplerate": 1})
    monkeypatch.setitem(sys.modules, "sounddevice", audio)
    monkeypatch.setattr(devices, "PynputKeys", lambda *_: None)
    monkeypatch.setattr(voice_main, "LlamaTts", lambda _config: tts)
    monkeypatch.setattr("pedro_voice.link.SocketLink.start", stop)
    config = VoiceConfig.load(HERE / "config.voice.example.json")
    with pytest.raises(Stop):
        await voice_main.run_live(config, worker, check_brain(worker, give_up_s=45))
    return tts


async def test_every_phrase_is_made_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    tts = await start_voice(monkeypatch, WorkerConfig.load(HERE / "config.example.json"))
    assert set(tts.asked) == set(FIXED_PHRASES)
    assert set(tts.asked) >= {*ACK_PHRASES, *SLOW_PHRASES, *texts(loop), *texts(approver)}
