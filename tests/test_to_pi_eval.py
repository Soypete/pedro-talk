"""The eval for what goes to Pi, offline: the brain is scripted, the worker is real."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from pedro_worker.config import WorkerConfig
from pedro_worker.model import ModelError
from pedro_worker.send_or_drop import ASK_ASSISTANT, EXAMPLES, Choice

from .test_send_or_drop import SentModel
from .test_tool_loop import REMIND, calls, text

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "evals"))
sys.path.insert(0, str(ROOT / "evals" / "to_pi"))

import to_pi  # noqa: E402

GIVEN = WorkerConfig.load(ROOT / "config.moshi-pi.pedrogpt.example.json")
CASE = {"id": "x", "group": "email", "say": "any mail", "want": ["pi"]}


def test_the_cases_are_new_and_cover_every_group() -> None:
    ids = [c["id"] for c in to_pi.CASES]
    assert len(set(ids)) == len(ids) == 36
    groups = {g for names, _ in to_pi.MARKS.values() for g in names}
    assert {c["group"] for c in to_pi.CASES} == groups | {"follow-up"}
    in_prompt = {line.rpartition(": ")[2] for heard, _ in EXAMPLES for line in heard.split("\n")}
    assert not in_prompt & {c["say"] for c in to_pi.CASES}


@pytest.mark.parametrize(
    ("model", "where"),
    [
        (SentModel(calls((ASK_ASSISTANT, {}))), "pi"),
        (SentModel(calls(REMIND)), "set_reminder"),
        (SentModel(text("Hi."), choice=Choice.ANSWER), "answer"),
        (SentModel(choice=Choice.DROP), "drop"),
        (SentModel(text("I"), text("I")), "no_tool_call"),
        (SentModel(choice=ModelError("down")), None),
        (SentModel(ModelError("down")), None),
    ],
)
async def test_where_a_phrase_went(model: Any, where: str | None) -> None:
    assert await to_pi.went(CASE, GIVEN, model) == where


@pytest.mark.parametrize(
    ("group", "rest", "where"),
    [("two requests", "something", "pi"), ("two requests", "nothing", "pi, rest lost"),
     ("email", "something", "pi, rest made up")],
)  # fmt: skip
async def test_the_second_request_must_not_be_lost(group: str, rest: str, where: str) -> None:
    model = SentModel(calls((ASK_ASSISTANT, {"rest": rest})))
    assert await to_pi.went({**CASE, "group": group}, GIVEN, model) == where


async def test_a_follow_up_comes_after_an_answer_of_pi() -> None:
    model = SentModel(calls((ASK_ASSISTANT, {})), calls((ASK_ASSISTANT, {})))
    assert await to_pi.went({**CASE, "before": "new mail"}, GIVEN, model) == "pi"
    assert model.asked == ["choose", "work"] * 2


def test_the_marks(capsys: pytest.CaptureFixture[str]) -> None:
    right = [(c, c["want"][0]) for c in to_pi.CASES]
    assert to_pi.report(right)
    for group, where in (("chat", "pi"), ("worker", "pi")):
        n = next(i for i, (c, _) in enumerate(right) if c["group"] == group)
        assert not to_pi.report([*right[:n], (right[n][0], where), *right[n + 1 :]])
    follow = [(c, "answer" if c["group"] == "follow-up" else w) for c, w in right]
    assert to_pi.report(follow)  # no mark
    lost = [(c, "drop" if c["group"] == "two requests" else w) for c, w in right]
    assert not to_pi.report(lost)
    printed = capsys.readouterr().out
    assert "FAIL" in printed
    assert not any(c["say"] in printed for c in to_pi.CASES)
