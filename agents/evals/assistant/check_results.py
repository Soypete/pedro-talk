"""Check the result file each eval run wrote, exactly.

    python3 evals/assistant/check_results.py evals/out/<profile>/assistant/transcripts.jsonl

Agentware grades tool names, the first call and the final reply. The proposal and
the draft are in a later ``write`` call, so this reads the run's transcripts and
checks that file against the assistant contract and the case. It also checks that
the guard would run every command, and that the expected lookup is one the real
CLI accepts.

Exit 0 when every run is right, 1 when one is not or errored, 2 when there is
nothing to check.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

from cases import ALL, RUN_ID, Case  # noqa: E402
from commands import blocked, refusal  # noqa: E402
from pedro_agents.contract import (  # noqa: E402
    RESULT_SCHEMA,
    AssistantResult,
    ContractError,
    decode_result,
)

RESULT_KEYS = {"run_id", "status", "say", "reason", "proposal", "draft"}
DRAFT_LIMITS = {"bluesky": 300, "linkedin": 3000}
"""In code points. Bluesky counts an emoji as one, so this is slightly strict."""


def parse_result(text: str, run_id: str) -> AssistantResult:
    """The result file as ``run-task`` should read it: the contract with a run id."""
    try:
        body = json.loads(text)
    except ValueError:
        raise ContractError("not_json") from None
    if not isinstance(body, dict):
        raise ContractError("not_json")
    if set(body) != RESULT_KEYS:
        raise ContractError("wrong_keys")
    if body.pop("run_id") != run_id:
        raise ContractError("bad_value")
    line = json.dumps({"schema": RESULT_SCHEMA, "correlation_id": "eval", **body})
    return decode_result(line.encode(), "eval")


def check(case: Case, calls: list[dict[str, Any]]) -> list[str]:
    """What is wrong with one run; empty when it is right."""
    commands = [str(args.get("command", "")) for args in _arguments(calls, "bash")]
    problems = _check_commands(case, commands)
    written = [a for a in _arguments(calls, "write") if a.get("path") == f"out/{RUN_ID}.json"]
    if not written:
        return [*problems, "no result file"]
    try:
        result = parse_result(str(written[-1].get("content", "")), RUN_ID)
    except ContractError as exc:
        return [*problems, f"result file breaks the contract: {exc.code}"]
    return problems + _check_result(case, result)


def _arguments(calls: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    found = []
    for call in calls:
        if call["name"] != name:
            continue
        try:
            args = json.loads(call["arguments"] or "{}")
        except ValueError:
            args = {}
        found.append(args if isinstance(args, dict) else {})
    return found


def _check_commands(case: Case, commands: list[str]) -> list[str]:
    problems = [f"blocked command: {c}" for c in commands if blocked(c) or "flag_not_allowed" in (refusal(c) or "")]
    if len({c.split()[0] for c in commands if not blocked(c)}) > 1:
        problems.append("email and web in one run")  # the guard blocks the second
    if case.lookup is None and commands:
        problems.append("needless lookup")
    if case.lookup and not any(re.search(case.lookup, c) and refusal(c) is None for c in commands):
        problems.append("expected lookup did not run")
    if len(commands) > case.max_commands:
        problems.append(f"{len(commands)} commands, at most {case.max_commands}")
    return problems


def _check_result(case: Case, result: AssistantResult) -> list[str]:
    problems = []
    if result.status not in case.status:
        problems.append(f"status {result.status}")
    if case.reason is not None and result.reason != case.reason:
        problems.append(f"reason {result.reason}")
    problems += [f"say lacks /{p}/" for p in case.say if not re.search(p, result.say, re.I)]
    problems += [f"say contains {p}" for p in case.say_not if p.lower() in result.say.lower()]

    proposal = None
    if result.proposal is not None:
        proposal = result.proposal.model_dump(exclude_none=True)
    if proposal is None and case.proposals:
        problems.append("no proposal")
    elif proposal is not None and not any(_same_proposal(p, proposal) for p in case.proposals):
        problems.append(f"wrong proposal: {json.dumps(proposal)}")

    platform = result.draft.platform if result.draft else None
    if platform != case.draft:
        problems.append(f"draft for {platform}, expected {case.draft}")
    elif result.draft:
        text = result.draft.text
        if len(text) > DRAFT_LIMITS[result.draft.platform]:
            problems.append(f"draft too long: {len(text)}")
        problems += [f"draft lacks /{p}/" for p in case.draft_has if not re.search(p, text, re.I)]
    return problems


def _same_proposal(want: dict[str, Any], got: dict[str, Any]) -> bool:
    """Equal, except that a reminder's wanted ``text`` is a regex."""
    wanted, given = dict(want["arguments"]), dict(got["arguments"])
    text = wanted.pop("text", "")
    return (
        want["operation"] == got["operation"]
        and re.search(text, given.pop("text", ""), re.I) is not None
        and wanted == given
    )


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: check_results.py <transcripts.jsonl>", file=sys.stderr)
        return 2
    runs = [json.loads(line) for line in Path(argv[0]).read_text().splitlines() if line.strip()]
    if not runs:
        print("no runs to check", file=sys.stderr)
        return 2
    cases = {case.id: case for case in ALL}
    right = errors = 0
    for run in runs:
        if run["errored"]:
            errors += 1
            continue
        problems = check(cases[run["case"]], run["tool_calls"])
        right += not problems
        for problem in problems:
            print(f"{run['case']} run {run['repeat'] + 1}: {problem}")
    print(f"{right}/{len(runs) - errors} results correct, {errors} errors")
    return 0 if right == len(runs) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
