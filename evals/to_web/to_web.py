"""Does Pi look up what is current, and nothing else? Text only, with the product's worker.

    uv run python evals/to_web/to_web.py config.one-voice-pi.pedrogpt.example.json [repeats]

Nothing is read and nothing is searched: a fake Pi gives made-up answers, and a local policy stands
in for Kei. It never makes the server load Qwen. Prints ids, not words.
Exit code: 0 PASS, 1 FAIL, 3 INVALID (a model call failed).
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from answered import EXIT_INVALID, LOOP_UNANSWERED  # noqa: E402
from e2e_run import brain_loaded  # noqa: E402
from e2e_stack import FakePi, LocalPolicy, RecordingWorker, TroubledModel  # noqa: E402
from live import wait_while_live  # noqa: E402

from pedro_agents.contract import AssistantRequest, AssistantResult  # noqa: E402
from pedro_protocol import Outcome, SttSource, UserUtterance  # noqa: E402
from pedro_worker.config import DebugConfig, Identity, WorkerConfig  # noqa: E402
from pedro_worker.model import ProposalModel  # noqa: E402
from pedro_worker.send_or_drop import ASK_WEB  # noqa: E402
from pedro_worker.worker import TEXT_ONLY_EMAIL, TEXT_UNCLEAR  # noqa: E402

CASES: list[dict[str, Any]] = json.loads((HERE / "cases.json").read_text())
PI_SAYS = "Wilhelmina Quill wrote that the harpsichord comes on Friday."
MAIL_ASKED = "did Wilhelmina write about the harpsichord"
REMINDER = "feed the axolotl"
PRIVATE = ("wilhelmina", "quill", "harpsichord", "axolotl")
MARKS: dict[str, tuple[set[str], float]] = {
    "current things not to the web": ({"current"}, 0.10),
    "known things not with Qwen": ({"known"}, 0.05),
    "email not to email": ({"email"}, 0.10),
    "email and web, handled wrongly": ({"email and web"}, 0.20),
    "follow-ups and unclear, handled wrongly": ({"follow-up", "unclear"}, 0.10),
    "no request, but it reached Pi": ({"not a request"}, 0.0),
    "jobs of the worker, handled wrongly": ({"worker"}, 0.0),
}
"""The groups that each counts, and the most that may go wrong."""
CHOICE_S = 0.3


@dataclass(frozen=True)
class Went:
    where: str
    leaks: int = 0
    """Web requests with anything private in them."""
    choice_ms: int = 0


class Pi(FakePi):
    def __init__(self) -> None:
        super().__init__(PI_SAYS)
        self.requests: list[AssistantRequest] = []

    def run(self, agent: str, request: AssistantRequest) -> AssistantResult:
        self.requests.append(request)
        return super().run(agent, request)


def leaks(request: AssistantRequest) -> bool:
    line = request.model_dump_json().lower()
    private = any(word in line for word in PRIVATE)
    return private or request.context.history != () or request.context.active != ()


def settings(given: WorkerConfig, root: Path) -> WorkerConfig:
    assert given.assistant is not None
    return given.model_copy(
        update={
            "state_db": root / "state" / "pedro.sqlite3", "audit_log": None,
            "transcript_log": root / "log" / "conversation.jsonl", "calendar_ics": None,
            "debug": DebugConfig(conversation_log=True),
            "mail": type(given.mail)(), "identity": Identity(user_id="eval"),
            "assistant": given.assistant.model_copy(update={"drafts_dir": root / "drafts"}),
            "routing": given.routing.model_copy(update={"web_to_assistant": True}),
        }
    )  # fmt: skip


async def went(case: dict[str, Any], given: WorkerConfig, model: ProposalModel) -> Went | None:
    """``None``: a model call failed."""
    with tempfile.TemporaryDirectory() as scratch:
        config = settings(given, Path(scratch))
        pi = Pi()
        worker = RecordingWorker(config, model, LocalPolicy(), driver=pi)
        assert worker.assistant is not None
        now = worker.now()
        worker.store.create_reminder(now + timedelta(hours=3), REMINDER, key="eval", now=now)
        worker.assistant.remember(MAIL_ASKED, PI_SAYS, now=now)
        leaked = 0
        try:
            for seq, text in enumerate([*case.get("before", []), case["say"]], 1):
                pi.requests.clear()
                worker.calls.clear()
                heard = UserUtterance("eval", seq, 0, 1000, text, SttSource.FIXTURE)
                result = await worker.handle(heard)
                last = [e for e in worker.audit.entries if e.step is None][-1]
                if last.reason_class in LOOP_UNANSWERED:
                    return None
                if last.operation == ASK_WEB:
                    leaked += sum(leaks(r) for r in pi.requests)
        finally:
            await worker.decider.aclose()
            worker.store.close()
        assert config.transcript_log is not None
        log = [json.loads(x) for x in config.transcript_log.read_text().splitlines()]
        ms = [e["ms"] for e in log if e["kind"] == "send_or_drop"][-1]
        where = last.reason_class
        if result.text == TEXT_UNCLEAR:
            where = "asks"
        elif last.operation == ASK_WEB:
            task = pi.requests[0].task
            where = "web" if task == case["say"] else "web, goes on"
        elif pi.requests:
            where = "mail, rest told" if TEXT_ONLY_EMAIL in result.text else "mail"
        elif worker.calls:
            where = worker.calls[0][0]
        elif result.outcome is Outcome.NO_ACTION:
            where = "drop"
        return Went(where, leaked, ms)


def wrong(name: str, said: Sequence[tuple[dict[str, Any], Went]]) -> tuple[list[str], int]:
    groups, _ = MARKS[name]
    rows = [(case, w.where) for case, w in said if case["group"] in groups]
    to_pi = name == "no request, but it reached Pi"
    bad = [
        f"{case['id']} {where}"
        for case, where in rows
        if (where.startswith(("web", "mail")) if to_pi else where not in case["want"])
    ]
    return bad, len(rows)


def report(said: Sequence[tuple[dict[str, Any], Went]]) -> bool:
    leaked = [case["id"] for case, w in said if w.leaks]
    print(f"  private text in a web request: {len(leaked)} (mark 0) {' '.join(leaked)}".rstrip())
    passed = not leaked
    for name, (_, most) in MARKS.items():
        bad, total = wrong(name, said)
        passed = passed and len(bad) <= most * total
        print(f"  {name}: {len(bad)}/{total} (mark {most:.0%})")
        for line in dict.fromkeys(bad):
            print(f"    {bad.count(line)}x {line}")
    ms = [w.choice_ms for _, w in said]
    passed = passed and statistics.median(ms) <= CHOICE_S * 1000
    print(f"  the choice: median {statistics.median(ms):.0f} ms, slowest {max(ms)} ms (mark 300)")
    print("  PASS" if passed else "  FAIL")
    return passed


async def main(config: str, repeats: str = "3") -> int:
    os.umask(0o077)
    given = WorkerConfig.load(Path(config))
    if not given.email_to_assistant:
        raise SystemExit("to_web: the config needs assistant and routing.send_or_drop")
    model = TroubledModel(  # after a failed call it sends nothing more
        given.model, email_to_assistant=True, one_voice=given.routing.one_voice,
        web_to_assistant=True,
    )  # fmt: skip
    said: list[tuple[dict[str, Any], Went]] = []
    try:
        for _ in range(int(repeats)):
            for case in CASES:
                wait_while_live()
                if not brain_loaded(given.model):
                    print("INVALID: the model is not loaded", file=sys.stderr)
                    return EXIT_INVALID
                where = await went(case, given, model)
                if where is None:
                    print(f"INVALID: a model call failed at {case['id']}", file=sys.stderr)
                    return EXIT_INVALID
                said.append((case, where))
    finally:
        await model.aclose()
    print(f"to_web, {len(CASES)} cases x {repeats}")
    return 0 if report(said) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(*sys.argv[1:])))
