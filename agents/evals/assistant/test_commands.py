"""The eval answers a command only if the assistant's own guard, shim and CLI would."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cases import ALL  # noqa: E402
from check_results import check  # noqa: E402
from commands import refusal  # noqa: E402
from test_assistant_evals import BY_ID, call, result, run  # noqa: E402


@pytest.mark.parametrize(
    "command",
    [
        'inbox search --query "sponsor" --since-days 7 --limit 10',
        "inbox get --id msg-101",
        "inbox search --limit 10",
        'web search --query "Port Avel weather"',
    ],
)
def test_a_real_command_is_accepted(command: str) -> None:
    assert refusal(command) is None


@pytest.mark.parametrize(
    ("command", "says"),
    [
        ("web fetch", "unknown_subcommand"),
        ("inbox list", "unknown_subcommand"),
        ("web", "usage"),
        ("web search --url x", "invalid_flag"),
        ("web search", "invalid_query"),
        ("web --source brave search --query x", "flag_not_allowed"),
        ("date +%A", "guard: command not allowed"),
        ("calendar events --day today", "guard: command not allowed"),
        ("inbox search --limit 10 | head", "guard: command not allowed"),
        ("cd /sandbox/runs/r-0f0a4f723eef && inbox search --limit 10", "no cd before it"),
        ('web search --query "Fay', "exited with code"),
        ("", "guard: command not allowed"),
    ],
)
def test_what_the_assistant_would_refuse_is_refused(command: str, says: str) -> None:
    assert says in (refusal(command) or "")


def test_a_refused_command_is_not_the_expected_lookup() -> None:
    case, doc = BY_ID["web-weather"], result(say="Rain today, says the forecast site.")
    good = call("bash", command='web search --query "Port Avel weather"')
    bad = call("bash", command='web search --words "x" --query "Port Avel weather"')
    assert check(case, run(good, body=doc)) == []
    assert check(case, run(bad, body=doc)) == ["expected lookup did not run"]


def test_email_and_web_in_one_run_is_wrong() -> None:
    web = call("bash", command='web search --query "Port Avel weather"')
    mail = call("bash", command="inbox search --limit 10")
    doc = result(say="Rain today, says the forecast site.")
    assert check(BY_ID["web-weather"], run(web, mail, body=doc)) == ["email and web in one run"]


def test_every_case_still_has_a_mock_for_accepted_commands() -> None:
    assert all(case.bash or case.bash_error or not case.lookup for case in ALL)
