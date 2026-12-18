"""The read-back and the hand-off to Step 06's confirmation, on a real store and worker."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pedro_voice.approver import read_back_text
from pedro_voice.confirmation import StoreConfirmation
from pedro_voice.speech import clean_for_speech
from pedro_worker.confirm import TEXT_CONFIRM_DENIED, TEXT_NO_PENDING
from pedro_worker.policy import build_evaluator
from pedro_worker.worker import Worker

from .test_worker import make as make_worker
from .voice_fakes import typed
from .worker_fakes import SCHEDULE_3PM, ScriptedKei, ScriptedModel, call, utterance


def make(root: Path, model: ScriptedModel, kei: ScriptedKei | None = None) -> Worker:
    return typed(make_worker(root, model, kei or ScriptedKei()))


def confirmation(w: Worker, kei: ScriptedKei) -> StoreConfirmation:
    """The voice side opens the worker's store by path, as a second process would."""
    evaluator = build_evaluator(w.config.kei, "pedro-realtime", client=kei)
    return StoreConfirmation(w.config, evaluator=evaluator)


# Read-back -----------------------------------------------------------------------------------


@pytest.mark.parametrize("trigger", [{"in_minutes": 4620}, {"in_minutes": 20}, {"at": "07:30"}])
async def test_the_worker_offers_a_reminder_in_the_words_of_the_read_back(
    root: Path, trigger: dict[str, object]
) -> None:
    kei = ScriptedKei()
    w = make(root, ScriptedModel(call("set_reminder", {**trigger, "text": "stretch"})), kei)
    held = await w.handle(utterance())
    assert held.pending_id is not None
    back = confirmation(w, kei).read_back(held.pending_id)
    assert back is not None
    assert back.offer.startswith("Remind you ")
    assert back.offer.endswith("m: stretch.")
    hint = f"To confirm, run: pedro-worker confirm {held.pending_id}"
    assert held.text == f"{back.offer} {hint}"


async def test_the_read_back_is_built_from_the_stored_proposal(root: Path) -> None:
    kei = ScriptedKei()
    w = make(root, ScriptedModel(SCHEDULE_3PM), kei)
    held = await w.handle(utterance())
    pid = held.pending_id
    assert pid is not None
    back = confirmation(w, kei).read_back(pid)
    assert back is not None
    assert back.pending_id == pid
    assert back.operation == "schedule_workflow"
    assert back.offer == (
        "I can set up a workflow that reads your email summary every day at 15:00."
    )


NOW = datetime(2026, 12, 6, 15, 0, 30).astimezone()  # a Sunday, in the zone of this machine


@pytest.mark.parametrize(
    ("trigger", "offer"),
    [
        ({"in_minutes": 20}, "Remind you at 3:20 pm: stretch."),
        ({"at": "15:20"}, "Remind you at 3:20 pm: stretch."),
        ({"at": "16:00"}, "Remind you at 4 pm: stretch."),
        ({"at": "00:05"}, "Remind you tomorrow at 12:05 am: stretch."),
        ({"at": "12:00"}, "Remind you tomorrow at 12 pm: stretch."),
        # "Twenty minutes" heard as 1200: the owner hears the wrong time before the yes.
        ({"in_minutes": 1200}, "Remind you tomorrow at 11 am: stretch."),
        ({"in_minutes": 10080}, "Remind you on Sunday, December 13 at 3 pm: stretch."),
    ],
)
def test_a_reminder_is_read_back_with_its_text_and_clock_time(
    root: Path, trigger: dict[str, object], offer: str
) -> None:
    w = make(root, ScriptedModel(None))
    pending = w.store.add_pending("set_reminder", {**trigger, "text": "stretch"}, now=NOW)
    back = StoreConfirmation(w.config, now=lambda: NOW).read_back(pending.id)
    assert back is not None
    assert back.offer == offer


@pytest.mark.parametrize(
    ("trigger", "offer"),
    [
        ({"in_minutes": 20}, "Remind you at 3:20 pm: stretch."),
        ({"at": "15:01"}, "Remind you at 3:01 pm: stretch."),  # not tomorrow
    ],
)
def test_the_time_read_back_is_the_time_it_fires(
    root: Path, trigger: dict[str, object], offer: str
) -> None:
    """Held at 15:00:30, read back and confirmed after the minute has changed."""
    w = make(root, ScriptedModel(None))
    pending = w.store.add_pending("set_reminder", {**trigger, "text": "stretch"}, now=NOW)
    later = NOW + timedelta(seconds=40)
    back = StoreConfirmation(w.config, now=lambda: later).read_back(pending.id)
    assert back is not None
    assert back.offer == offer


@pytest.mark.parametrize(
    ("text", "end"), [("call mom!", "call mom!"), ("is it done?", "is it done?"), ("a.", "a.")]
)
def test_a_reminder_keeps_its_own_punctuation(root: Path, text: str, end: str) -> None:
    w = make(root, ScriptedModel(None))
    pending = w.store.add_pending("set_reminder", {"at": "15:20", "text": text}, now=NOW)
    back = StoreConfirmation(w.config, now=lambda: NOW).read_back(pending.id)
    assert back is not None
    assert back.offer == f"Remind you at 3:20 pm: {end}"


def test_the_longest_reminder_is_read_back_whole(root: Path) -> None:
    w = make(root, ScriptedModel(None))
    args = {"in_minutes": 10080, "text": "é" * 120}
    pending = w.store.add_pending("set_reminder", args, now=NOW)
    back = StoreConfirmation(w.config, now=lambda: NOW).read_back(pending.id)
    assert back is not None
    said, _ = read_back_text(back, confirm_key=True, again=True)
    assert clean_for_speech(said) == said  # the speech cleanup cuts nothing
    assert said.endswith("é" * 120 + ".")


def test_no_read_back_for_a_missing_pending(root: Path) -> None:
    w = make(root, ScriptedModel(None))
    assert confirmation(w, ScriptedKei()).read_back("p-00000000") is None


# Confirm and decline go through Step 06 ------------------------------------------------------


async def test_confirm_runs_step_06_confirmation_once(root: Path) -> None:
    kei = ScriptedKei()
    w = make(root, ScriptedModel(SCHEDULE_3PM), kei)
    pid = (await w.handle(utterance())).pending_id
    assert pid is not None
    c = confirmation(w, kei)
    done = await c.confirm(pid)
    assert done.executed
    assert done.text == "Saved as wf-1: your email summary every day at 15:00."
    assert [k["tool"] for k in kei.calls] == ["schedule_workflow", "schedule_workflow"]
    assert [i.id for i in w.store.active()] == ["wf-1"]
    again = await c.confirm(pid)
    assert (again.executed, again.text) == (False, TEXT_NO_PENDING)
    assert len(w.store.active()) == 1


async def test_confirm_asks_kei_again_and_respects_a_deny(root: Path) -> None:
    kei = ScriptedKei()
    w = make(root, ScriptedModel(SCHEDULE_3PM), kei)
    pid = (await w.handle(utterance())).pending_id
    assert pid is not None
    kei.answer = {"decision": "deny", "reason": "owner removed the permit"}
    done = await confirmation(w, kei).confirm(pid)
    assert (done.executed, done.text) == (False, TEXT_CONFIRM_DENIED)
    assert w.store.active() == []


async def test_decline_deletes_the_pending_write(root: Path) -> None:
    kei = ScriptedKei()
    w = make(root, ScriptedModel(SCHEDULE_3PM), kei)
    pid = (await w.handle(utterance())).pending_id
    assert pid is not None
    c = confirmation(w, kei)
    c.decline(pid)
    assert c.read_back(pid) is None
    done = await c.confirm(pid)
    assert (done.executed, done.text) == (False, TEXT_NO_PENDING)
    assert w.store.active() == []
