"""The eval for what Pi looks up, offline: the brain is scripted, the worker is real."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from pedro_agents.contract import AssistantRequest
from pedro_worker.answers import Exchange
from pedro_worker.assistant import Assistant
from pedro_worker.config import WorkerConfig
from pedro_worker.model import ModelError
from pedro_worker.send_or_drop import ONE_VOICE_EXAMPLES, WEB_EXAMPLES, Choice

from .test_email_to_assistant import HAND_OVER
from .test_send_or_drop import SentModel
from .test_tool_loop import calls, text

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "evals"))
sys.path.insert(0, str(ROOT / "evals" / "to_web"))

import to_web  # noqa: E402

GIVEN = WorkerConfig.load(ROOT / "config.one-voice-pi.pedrogpt.example.json")
CASE = {"id": "x", "group": "current", "say": "is it raining", "want": ["web"]}


class InOrder(SentModel):
    """Another choice for each phrase."""

    def __init__(self, *replies: Any, order: list[Choice]) -> None:
        super().__init__(*replies)
        self.order = order

    async def choose(self, utterance: str, last: Exchange | None) -> Choice:
        self.choice = self.order.pop(0)
        return await super().choose(utterance, last)


def test_the_cases_are_new_and_cover_every_group() -> None:
    ids = [c["id"] for c in to_web.CASES]
    assert len(set(ids)) == len(ids) == 60
    assert {c["group"] for c in to_web.CASES} == {g for s, _ in to_web.MARKS.values() for g in s}
    examples = (*ONE_VOICE_EXAMPLES, *WEB_EXAMPLES)
    in_prompt = {line.rpartition(": ")[2] for heard, _ in examples for line in heard.split("\n")}
    said = {p for c in to_web.CASES for p in (c["say"], *c.get("before", []))}
    assert not in_prompt & said


@pytest.mark.parametrize(
    ("model", "where"),
    [
        (SentModel(choice=Choice.WEB), "web"),
        (SentModel(choice=Choice.MORE), "asks"),
        (SentModel(calls(HAND_OVER)), "mail"),
        (SentModel(calls((HAND_OVER[0], {"rest": "something"}))), "mail, rest told"),
        (SentModel(text("Yes."), choice=Choice.ANSWER), "answer"),
        (SentModel(text("Hi."), choice=Choice.CHAT), "chat"),
        (SentModel(choice=Choice.DROP), "drop"),
    ],
)
async def test_where_a_phrase_went(model: Any, where: str) -> None:
    got = await to_web.went(CASE, GIVEN, model)
    assert got is not None
    assert (got.where, got.leaks) == (where, 0)


async def test_a_failed_call_is_no_result() -> None:
    assert await to_web.went(CASE, GIVEN, SentModel(choice=ModelError("down"))) is None


async def test_a_follow_up() -> None:
    case = {**CASE, "before": ["is it raining in Lund"], "say": "and later"}
    got = await to_web.went(case, GIVEN, InOrder(order=[Choice.WEB, Choice.MORE]))
    assert got is not None
    assert (got.where, got.leaks) == ("web, goes on", 0)


async def test_the_eval_notices_private_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def careless(self: Assistant, cid: str, task: str, *, now: Any) -> AssistantRequest:
        return self.request(cid, task, now=now, history=True)

    monkeypatch.setattr(Assistant, "web_request", careless)
    got = await to_web.went(CASE, GIVEN, SentModel(choice=Choice.WEB))
    assert got is not None
    assert got.leaks == 1
    assert not to_web.report([(CASE, got)])


def test_the_marks(capsys: pytest.CaptureFixture[str]) -> None:
    right = [(c, to_web.Went(c["want"][0], choice_ms=200)) for c in to_web.CASES]
    assert to_web.report(right)
    for group in ("worker", "email", "known"):
        bad = [(c, to_web.Went("x") if c["group"] == group else w) for c, w in right]
        assert not to_web.report(bad)
    reached = [(c, to_web.Went("web") if c["id"] == "none-radio" else w) for c, w in right]
    assert not to_web.report(reached)
    slow = [(c, to_web.Went(w.where, choice_ms=400)) for c, w in right]
    assert not to_web.report(slow)
    out = capsys.readouterr().out
    assert "harpsichord" not in out
