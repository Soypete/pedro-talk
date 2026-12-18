"""Moshi's sound waits for the decision about a phrase, and nothing holds it for good."""

from __future__ import annotations

from itertools import pairwise

import numpy as np
import pytest
import sphn

from pedro_bridge.hold import Hold
from pedro_bridge.moshi_sound import Block, Flow, Gate, MoshiSound
from pedro_bridge.timings import HEAR_S, MIC_LOST_S
from pedro_bridge.vad import SAMPLE_RATE, EnergyVad, Pcm

from .asr_fakes import ogg_pages, silence, tone

FRAME = 1920  # 80 ms


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


# The hold -----------------------------------------------------------------------------------


def test_it_holds_from_the_owners_speech_until_the_decision() -> None:
    clock = Clock()
    hold = Hold(clock, decision_s=3.0)
    assert not hold.active
    hold.talking(True)
    assert hold.active
    hold.ended(5, at=clock.now - 0.7)
    assert hold.active
    assert hold.since == clock.now - 0.7
    hold.settled(4)  # an older phrase
    assert hold.active
    hold.settled(5)
    assert not hold.active


def test_the_clock_alone_ends_it() -> None:
    clock = Clock()
    hold = Hold(clock, decision_s=3.0)
    hold.talking(True)
    clock.now += MIC_LOST_S + 0.1  # the microphone's sound stopped in the middle
    assert not hold.active
    hold.ended(5, at=clock.now)
    clock.now += HEAR_S - 0.1
    assert not hold.late
    hold.asked()  # it was transcribed: now the decision has its own time
    clock.now += 2.9
    assert hold.active
    assert not hold.late
    clock.now += 0.2
    assert hold.late
    clock.now += 1
    assert not hold.active


def test_a_new_phrase_holds_on_and_the_old_one_does_not_release_it() -> None:
    hold = Hold(Clock(), decision_s=3.0)
    hold.ended(5, at=99.0)
    hold.talking(True)
    hold.settled(5)
    assert hold.active
    hold.talking(False)
    assert not hold.active  # a cough: nothing new to decide


@pytest.mark.parametrize(("ms", "talking"), [(100, False), (400, True)])
def test_a_click_is_not_talking(ms: int, talking: bool) -> None:
    vad = EnergyVad()
    vad.feed(np.concatenate([silence(200), tone(ms)]))
    assert vad.in_phrase
    assert vad.talking is talking


# Moshi's sound --------------------------------------------------------------------------------


def stream(plan: str) -> list[Pcm]:
    """``x``: 80 ms of speech whose level says which block it is. ``.``: quiet."""
    level = [0.1 + i * 0.002 if c == "x" else 0.0 for i, c in enumerate(plan)]
    return [np.full(FRAME, v, np.float32) for v in level]


def which(pcm: Pcm) -> int | str:
    top = float(np.max(pcm))
    return "." if top == 0 else round((top - 0.1) / 0.002)


class Played:
    def __init__(self) -> None:
        self.clock = Clock()
        self.words: list[tuple[str, str]] = []
        self.flow = Flow(self.clock, lambda text, fate, _at: self.words.append((text, fate)))

    def run(self, plan: str, gates: str, since: float | None = None) -> list[int | str]:
        """``gates``: one letter per block, ``o`` open, ``h`` held, ``s`` shut."""
        kinds = {"o": Gate.OPEN, "h": Gate.HELD, "s": Gate.SHUT}
        out = []
        for i, (pcm, gate) in enumerate(zip(stream(plan), gates, strict=True)):
            block = Block(pcm, self.clock.now, f" {i}" if plan[i] == "x" else "")
            got = self.flow.next(block, kinds[gate], since)
            out += [] if got is None else [which(got)]
            self.clock.now += 0.08
        return out


def test_an_open_gate_changes_nothing() -> None:
    assert Played().run("..xx..........xx", "o" * 16) == [
        ".", ".", 2, 3, *"..........", 14, 15,
    ]  # fmt: skip


def test_a_held_greeting_starts_at_its_beginning_and_loses_nothing_but_quiet() -> None:
    played = Played()
    plan = "....xxxxxxxx" + "." * 20 + "xxxx"
    out = played.run(plan, "h" * 9 + "o" * (len(plan) - 9))
    assert out[:8] == list(range(4, 12))
    assert out[-4:] == list(range(32, 36))  # on time again: the pause was shortened
    assert out.count(".") < 20
    assert {fate for _, fate in played.words} == {"heard"}


def test_what_moshi_said_before_the_owner_stopped_is_not_played() -> None:
    played = Played()
    plan = "xxx....xxxxxxxx"
    out = played.run(plan, "h" * 10 + "o" * 5, since=played.clock.now + 4 * 0.08 - 0.01)
    assert out == [7, 8, 9, 10, 11]
    assert (" 2", "held") in played.words


def test_moshi_does_not_come_back_in_the_middle_of_a_sentence() -> None:
    """It was talking when the owner did, and goes on as if nothing had been said."""
    plan = "x" * 12 + "...." + "xxxx"
    out = Played().run(plan, "oo" + "h" * 6 + "o" * 12)
    assert out[:3] == [0, 1, 2]
    assert [x for x in out[3:] if x != "."] == [16, 17, 18, 19]
    after_a_mute = Played().run(plan, "ss" + "h" * 6 + "o" * 12)
    assert [x for x in after_a_mute if x != "."] == [16, 17, 18, 19]


def test_after_a_mute_moshi_comes_back_at_a_pause_or_after_a_while() -> None:
    plan = "x" * 10 + "." * 6 + "xxx"
    assert [x for x in Played().run(plan, "ss" + "o" * 17) if x != "."] == [16, 17, 18]
    long = Played().run("x" * 60, "s" + "o" * 59)
    assert long[0] in range(36, 41)  # it never pauses


def test_a_mute_fades_moshi_out_and_back_in() -> None:
    flow = Flow(Clock())
    blocks = [Block(p, 0.0) for p in stream("xx......x")]
    first = flow.next(blocks[0], Gate.OPEN)
    last = flow.next(blocks[1], Gate.SHUT)
    assert first is not None
    assert last is not None
    assert first[0] == 0
    assert last[-1] == 0
    assert all(a >= b for a, b in pairwise(last))
    assert flow.next(blocks[2], Gate.SHUT) is None


def test_a_mute_empties_what_was_held() -> None:
    played = Played()
    assert played.run("xxxxx" + "." * 5 + "xx", "hhh" + "s" + "o" * 8)[-2:] == [10, 11]
    assert [f for w, f in played.words if int(w) < 3] == ["held"] * 3


def test_messages_are_decoded_and_encoded_again() -> None:
    sound = MoshiSound(Clock())
    reader = sphn.OpusStreamReader(SAMPLE_RATE)
    pcm = []
    for page in ogg_pages(tone(1600)):
        for message in sound.take(b"\x01" + page, Gate.OPEN):
            assert message[0] == 1
            pcm.append(reader.append_bytes(message[1:]))
    heard = np.concatenate(pcm)
    assert len(heard) > SAMPLE_RATE
    assert 0.1 < float(np.sqrt(np.mean(np.square(heard)))) < 0.3


def test_sound_that_cannot_be_read_is_skipped_and_never_lags() -> None:
    sound = MoshiSound(Clock())
    for i in range(5):
        assert sound.take(b"\x01%d" % i, Gate.HELD) == []
    assert sound.take(b"\x01now", Gate.OPEN) == [b"\x01now"]
