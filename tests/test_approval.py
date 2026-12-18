"""The push-to-talk approval gate (owner decision 2026-11-20).

A spoken "yes" confirms a held write only when it was captured while the
owner held push-to-talk, inside the window that opens after the read-back.
The confirm key is the other physical gesture. Everything else refuses.
"""

from __future__ import annotations

import pytest

from pedro_voice.approval import (
    Answer,
    ApprovalGate,
    Heard,
    Refusal,
    Verdict,
    VerdictKind,
    classify,
)

PID = "p-0a1b2c3d"


def gate(window_s: float = 10.0) -> ApprovalGate:
    g = ApprovalGate(window_s=window_s)
    g.open(PID, now=100.0)
    return g


def heard(text: str, start: float, end: float, *, ptt: bool) -> Heard:
    return Heard(text=text, started_s=start, ended_s=end, push_to_talk=ptt)


def refused(reason: Refusal) -> Verdict:
    return Verdict(VerdictKind.REFUSED, PID, reason)


# Classifying an answer ---------------------------------------------------------------


@pytest.mark.parametrize("text", ["yes", "Yes.", " YES! ", "yes please", "confirm", "yes, confirm"])
def test_affirmatives(text: str) -> None:
    assert classify(text) is Answer.YES


@pytest.mark.parametrize("text", ["no", "No.", "cancel", "stop", "don't", "no thanks"])
def test_negatives(text: str) -> None:
    assert classify(text) is Answer.NO


@pytest.mark.parametrize(
    "text",
    [
        "yes I want to buy the sponsor's product",  # an affirmative inside a longer sentence
        "say yes",
        "yesterday",
        "check my email",
        "",
        "yes yes yes yes yes yes",
    ],
)
def test_anything_else_is_not_an_answer(text: str) -> None:
    assert classify(text) is Answer.OTHER


# The one way a spoken yes confirms -----------------------------------------------------


def test_yes_while_push_to_talk_is_held_inside_the_window_confirms() -> None:
    g = gate()
    assert g.on_heard(heard("yes", 103.0, 103.6, ptt=True)) == Verdict(VerdictKind.CONFIRM, PID)
    assert g.pending is None  # one-shot: the window closes on a verdict


def test_a_confirm_is_one_shot() -> None:
    g = gate()
    g.on_heard(heard("yes", 103.0, 103.6, ptt=True))
    again = g.on_heard(heard("yes", 104.0, 104.5, ptt=True))
    assert again == Verdict(VerdictKind.REFUSED, None, Refusal.NO_WINDOW)


# Owner-listed refusals -------------------------------------------------------------------


def test_yes_without_push_to_talk_never_confirms() -> None:
    g = gate()
    assert g.on_heard(heard("yes", 103.0, 103.6, ptt=False)) == refused(Refusal.NO_PUSH_TO_TALK)
    assert g.pending == PID  # still open: the owner can retry with the key held


def test_tv_or_other_speaker_saying_yes_never_confirms() -> None:
    """Scripted TV audio: a sponsor read and a bare 'yes', heard on the open mic."""
    g = gate()
    tv = [
        heard("Say yes to the offer today!", 101.0, 102.5, ptt=False),
        heard("yes", 102.6, 103.0, ptt=False),
        heard("Yes!", 104.0, 104.3, ptt=False),
    ]
    verdicts = [g.on_heard(h) for h in tv]
    assert verdicts[0].kind is VerdictKind.NOT_AN_ANSWER
    assert verdicts[1:] == [refused(Refusal.NO_PUSH_TO_TALK)] * 2
    assert all(v.kind is not VerdictKind.CONFIRM for v in verdicts)


def test_yes_after_the_window_never_confirms_and_closes_it() -> None:
    g = gate(window_s=10.0)
    assert g.on_heard(heard("yes", 111.0, 111.5, ptt=True)) == refused(Refusal.OUTSIDE_WINDOW)
    assert g.pending is None


def test_yes_that_started_before_the_read_back_ended_never_confirms() -> None:
    """Push-to-talk held through the read-back: the yes was not an answer to it."""
    g = gate()
    assert g.on_heard(heard("yes", 99.0, 100.5, ptt=True)) == refused(Refusal.OUTSIDE_WINDOW)


def test_yes_that_ends_past_the_window_never_confirms() -> None:
    g = gate(window_s=10.0)
    assert g.on_heard(heard("yes", 109.5, 110.2, ptt=True)) == refused(Refusal.OUTSIDE_WINDOW)


def test_yes_with_no_pending_write_never_confirms() -> None:
    g = ApprovalGate(window_s=10.0)
    v = g.on_heard(heard("yes", 1.0, 1.5, ptt=True))
    assert v == Verdict(VerdictKind.REFUSED, None, Refusal.NO_WINDOW)


def test_a_new_read_back_replaces_the_old_window() -> None:
    g = gate()
    g.open("p-ffffffff", now=105.0)
    assert g.on_heard(heard("yes", 106.0, 106.5, ptt=True)) == Verdict(
        VerdictKind.CONFIRM, "p-ffffffff"
    )


def test_a_long_push_to_talk_sentence_is_not_an_answer() -> None:
    g = gate()
    v = g.on_heard(heard("yes and also cancel wf-1", 103.0, 105.0, ptt=True))
    assert v.kind is VerdictKind.NOT_AN_ANSWER
    assert g.pending == PID


# Declining -------------------------------------------------------------------------------


def test_no_declines_with_or_without_push_to_talk() -> None:
    """Declining is the fail-closed direction, so it needs no gesture."""
    for ptt in (True, False):
        g = gate()
        assert g.on_heard(heard("no", 103.0, 103.4, ptt=ptt)) == Verdict(VerdictKind.DECLINE, PID)
        assert g.pending is None


# The confirm key -------------------------------------------------------------------------


def test_confirm_key_inside_the_window_confirms() -> None:
    g = gate()
    assert g.on_confirm_key(at=104.0) == Verdict(VerdictKind.CONFIRM, PID)
    assert g.pending is None


def test_confirm_key_outside_the_window_refuses() -> None:
    g = gate(window_s=10.0)
    assert g.on_confirm_key(at=110.5) == refused(Refusal.OUTSIDE_WINDOW)
    assert g.pending is None


def test_confirm_key_with_nothing_pending_refuses() -> None:
    v = ApprovalGate(window_s=10.0).on_confirm_key(at=1.0)
    assert v == Verdict(VerdictKind.REFUSED, None, Refusal.NO_WINDOW)


# Expiry ----------------------------------------------------------------------------------


def test_expire_closes_a_lapsed_window_once() -> None:
    g = gate(window_s=10.0)
    assert g.expire(now=105.0) is None
    assert g.expire(now=110.01) == PID
    assert g.expire(now=111.0) is None
    assert g.pending is None


@pytest.mark.parametrize("window_s", [0.0, -1.0, 2.9, 30.1])
def test_window_must_be_short_and_positive(window_s: float) -> None:
    with pytest.raises(ValueError, match="window_s"):
        ApprovalGate(window_s=window_s)


def test_open_refuses_a_malformed_pending_id() -> None:
    with pytest.raises(ValueError, match="pending id"):
        ApprovalGate(window_s=10.0).open("wf-1", now=0.0)
