"""Does email go to Pi, and nothing else? Text only, with the product's worker and a fake Pi.

    uv run python evals/to_pi/to_pi.py config.moshi-pi.pedrogpt.example.json [repeats]

Nothing is read: the fake Pi always gives the same made-up answer, and a local policy stands in
for Kei. Prints ids, not words. Exit code: 0 PASS, 1 FAIL, 3 INVALID (a model call failed).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from answered import EXIT_INVALID, LOOP_UNANSWERED  # noqa: E402
from e2e_stack import FakePi, LocalPolicy, RecordingWorker  # noqa: E402
from live import wait_while_live  # noqa: E402

from pedro_protocol import Outcome, SttSource, UserUtterance  # noqa: E402
from pedro_worker.config import DebugConfig, Identity, WorkerConfig  # noqa: E402
from pedro_worker.model import ModelError, OpenAICompatibleModel, ProposalModel  # noqa: E402
from pedro_worker.worker import TEXT_ONLY_EMAIL  # noqa: E402

CASES: list[dict[str, Any]] = json.loads((HERE / "cases.json").read_text())
PI_SAYS = "You have two new messages, one from a florist and one from a choir."
MARKS = {
    "email that did not reach Pi": ({"email", "two requests"}, 0.10),
    "other speech that reached Pi": ({"question", "chat", "worker"}, 0.0),
    "other speech handled wrongly": ({"question", "chat", "worker"}, 0.10),
}
"""The groups that each counts, and the most that may go wrong. Follow-ups have no mark."""


def mistakes(name: str, said: Iterable[tuple[dict[str, Any], str]]) -> tuple[list[str], int]:
    groups, _ = MARKS[name]
    rows = [(case, went) for case, went in said if case["group"] in groups]
    only_pi = name == "other speech that reached Pi"
    wrong = [
        f"{case['id']} {went}"
        for case, went in rows
        if (went.startswith("pi") if only_pi else went not in case["want"])
    ]
    return wrong, len(rows)


async def went(case: dict[str, Any], given: WorkerConfig, model: ProposalModel) -> str | None:
    """Who got the phrase: ``pi``, ``answer``, ``drop``, a tool, or how it ended. ``None``: a
    model call failed."""
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        assert given.assistant is not None
        config = given.model_copy(
            update={
                "state_db": root / "state" / "pedro.sqlite3", "audit_log": None,
                "transcript_log": root / "log" / "conversation.jsonl", "calendar_ics": None,
                "debug": DebugConfig(conversation_log=True),
                "mail": type(given.mail)(), "identity": Identity(user_id="eval"),
                "assistant": given.assistant.model_copy(update={"drafts_dir": root / "drafts"}),
            }
        )  # fmt: skip
        pi = FakePi(PI_SAYS)
        worker = RecordingWorker(config, model, LocalPolicy(), driver=pi)
        try:
            phrases = [case["before"]] if "before" in case else []
            for seq, text in enumerate([*phrases, case["say"]], 1):
                pi.tasks.clear()
                worker.calls.clear()
                heard = UserUtterance("eval", seq, 0, 1000, text, SttSource.FIXTURE)
                result = await worker.handle(heard)
                last = [e for e in worker.audit.entries if e.step is None][-1]
                if last.reason_class in LOOP_UNANSWERED:
                    return None
        finally:
            await worker.decider.aclose()
            worker.store.close()
        if pi.tasks:
            if pi.tasks != [case["say"]]:
                return "pi, other words"
            two, told = case["group"] == "two requests", TEXT_ONLY_EMAIL in result.text
            return "pi" if two == told else "pi, rest lost" if two else "pi, rest made up"
        if worker.calls:
            return worker.calls[0][0]
        if result.outcome is Outcome.NO_ACTION:
            return "drop"
        return last.reason_class


def report(said: list[tuple[dict[str, Any], str]]) -> bool:
    passed = True
    for name, (_, most) in MARKS.items():
        wrong, total = mistakes(name, said)
        passed = passed and len(wrong) <= most * total
        print(f"  {name}: {len(wrong)}/{total} (mark {most:.0%})")
        for line in dict.fromkeys(wrong):
            print(f"    {wrong.count(line)}x {line}")
    follow = [(c, w) for c, w in said if c["group"] == "follow-up"]
    right = sum(w in c["want"] for c, w in follow)
    print(f"  follow-ups, without a mark: {right}/{len(follow)} right")
    for line in dict.fromkeys(f"{c['id']} {w}" for c, w in follow if w not in c["want"]):
        print(f"    {line}")
    print("  PASS" if passed else "  FAIL")
    return passed


async def main(config: str, repeats: str = "3") -> int:
    os.umask(0o077)
    given = WorkerConfig.load(Path(config))
    if not given.email_to_assistant:
        raise SystemExit("to_pi: the config needs assistant and routing.send_or_drop")
    model = OpenAICompatibleModel(given.model, email_to_assistant=True)
    said: list[tuple[dict[str, Any], str]] = []
    try:
        for _ in range(int(repeats)):
            for case in CASES:
                wait_while_live()
                where = await went(case, given, model)
                if where is None:
                    print(f"INVALID: a model call failed at {case['id']}", file=sys.stderr)
                    return EXIT_INVALID
                said.append((case, where))
    except ModelError:
        return EXIT_INVALID
    finally:
        await model.aclose()
    print(f"to_pi, {len(CASES)} cases x {repeats}")
    return 0 if report(said) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(*sys.argv[1:])))
