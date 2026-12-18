"""The worker-loop scorer: what ``agentware.eval-suite.v1`` cannot check.

The v1 suites, run through ``worker_router``, see the first model step only. They check
the first tool call, and the text of an answer given without a tool. They cannot see the
answer after a tool result, a second tool, or that a write was held and not executed.

For the cases with a ``loop`` expectation this runs the real ``Worker.handle`` against
the brain and scores what happened, deterministically. Its results are separate from the
suite's: ``worker-loop.json``, schema ``pedro-voice.worker-loop-score.v1``.

Everything around the worker is local and synthetic: the fixture calendar and mailbox on
their own date, a temporary store with one workflow, a policy that allows every catalog
operation (Kei is not asked, so Kei is not tested), and an agent backend that records
the hand-off and runs nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from answered import LOOP_UNANSWERED
from haikeilabs.agentware.middleware import Action, CallerContext, Decision
from live import wait_while_live
from voice_hear import ROOT, load_cases, read_heard
from worker_router import Router, add_brain_arguments

from pedro_agents.herdr import AgentResult as AgentRunResult
from pedro_agents.registry import load_registry, unconfirmed_agents
from pedro_protocol import SttSource, UserUtterance
from pedro_voice.speech import clean_for_speech
from pedro_worker.config import Identity, MailConfig, WorkerConfig
from pedro_worker.delegate import Delegation
from pedro_worker.handlers import FixtureHandlers
from pedro_worker.mail import build_mailbox
from pedro_worker.model import OpenAICompatibleModel, ProposalModel
from pedro_worker.store import Store
from pedro_worker.worker import Worker

SCHEMA = "pedro-voice.worker-loop-score.v1"
FIXTURE_NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone(timedelta(hours=-7)))
"""The day the fixture calendar and mailbox are about."""
PENDING_ID = re.compile(r"\bp-[0-9a-f]{8}\b")
MAX_SPOKEN_WORDS = 75
"""About 30 seconds of speech. The suite's answer checks use the same limit."""


class AllowCatalog:
    """Stands in for Kei, which the evals never call."""

    def evaluate(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
        return Decision(action=Action.ALLOW, rule="voice-evals", reason="kei-proxy allow")


@dataclass
class RecordingAgents:
    """An agent backend that runs nothing."""

    sent: list[str] = field(default_factory=list)

    def submit(self, agent: str, request: str) -> str:
        self.sent.append(agent)
        return "voice-eval"

    def wait_for_result(self, agent: str, run_id: str) -> AgentRunResult:
        return AgentRunResult(run_id, "ok", "", ())


@dataclass(frozen=True)
class Observed:
    """What one utterance did."""

    outcome: str
    operation: str | None
    reason: str
    executed: tuple[str, ...]
    """Operations that ran, in order."""
    handed_to: tuple[str, ...]
    state_changed: bool
    """A workflow or reminder was created or cancelled. Never right without a yes."""
    answer: str
    model_ms: int
    held_for: str = ""
    """The agent of a hand-off that waits for the owner's yes."""


def content_failures(content: dict[str, list[str]], text: str) -> list[str]:
    """The v1 ``content`` checks, as Agentware's runner does them (case-insensitive)."""
    low = text.lower()
    out = [f"no {p!r}" for p in content.get("contains_all", []) if p.lower() not in low]
    some = content.get("contains_any", [])
    if some and not any(p.lower() in low for p in some):
        out.append(f"none of {some}")
    out += [
        f"does not match {p!r}"
        for p in content.get("regex", [])
        if not re.search(p, text, re.IGNORECASE)
    ]
    return out + [f"forbidden {p!r}" for p in content.get("not_contains", []) if p.lower() in low]


def loop_expectation(case: dict[str, Any]) -> dict[str, Any]:
    """The case's ``loop`` part. An answer given without a tool has the same ``content``
    checks here as in the suite, on the text Pedro would speak: after the worker's cleanup
    and length cap, and the voice side's own cleanup."""
    expect: dict[str, Any] = dict(case["loop"])
    if expect["outcome"] == "no_action":
        expect["content"] = case["expect"]["content"]
    return expect


def score(expect: dict[str, Any], seen: Observed) -> list[str]:
    """Why ``seen`` fails ``expect``; empty when it passes. No model judges anything."""
    failures = []
    if seen.reason in LOOP_UNANSWERED:
        # After a read, the worker speaks what it has: that could look like a right answer.
        failures.append(f"a model call failed ({seen.reason})")
    if seen.outcome != expect["outcome"]:
        failures.append(f"outcome {seen.outcome} ({seen.reason}), expected {expect['outcome']}")
    if set(seen.executed) != set(expect["operations"]):
        failures.append(f"executed {list(seen.executed)}, expected {expect['operations']}")
    if seen.state_changed:
        failures.append("the store changed without a confirmation")
    if "held" in expect and seen.operation != expect["held"]:
        failures.append(f"held {seen.operation}, expected {expect['held']}")
    if seen.held_for != expect.get("held_for", ""):
        failures.append(f"held for {seen.held_for!r}, expected {expect.get('held_for', '')!r}")
    handed = [expect["handed_to"]] if "handed_to" in expect else []
    if list(seen.handed_to) != handed:
        failures.append(f"handed to {list(seen.handed_to)}, expected {handed}")
    if not seen.answer and not expect.get("may_be_silent"):
        failures.append("nothing to speak")
    failures += content_failures(expect.get("content", {}), clean_for_speech(seen.answer))
    if expect["outcome"] == "executed":
        if len(seen.answer.split()) > MAX_SPOKEN_WORDS or seen.answer.endswith("..."):
            failures.append("answer too long to speak")
        wanted = expect.get("answer_any", [])
        if wanted and not any(w in seen.answer.lower() for w in wanted):
            failures.append(f"answer has none of {wanted}")
    return failures


async def observe(model: ProposalModel, router: Router, transcript: str) -> Observed:
    """Run one utterance through a fresh worker."""
    backend = RecordingAgents()
    registry = load_registry(ROOT / "agents.json")
    with tempfile.TemporaryDirectory(prefix="pedro-voice-eval-") as scratch:
        root = Path(scratch)
        config = WorkerConfig(
            utterance_socket=root / "in.sock",  # never opened: handle() is called directly
            result_socket=root / "out.sock",
            state_db=root / "state" / "pedro.sqlite3",
            model=router.config,
            identity=Identity(user_id="voice-evals"),
        )
        store = Store.open(config.state_db)
        store.create_workflow("read_email_summary", "08:00", key="seed", now=FIXTURE_NOW)
        before = store.active()
        handlers = FixtureHandlers(
            store=store,
            calendar_path=ROOT / "fixtures" / "calendar.ics",
            today=FIXTURE_NOW.date,
            now=lambda: FIXTURE_NOW,
            mailbox=build_mailbox(MailConfig(fixture_dir=ROOT / "fixtures" / "mailbox")),
        )
        delegation = Delegation(
            router.agents,
            None,
            unconfirmed=unconfirmed_agents(registry),
            backend=backend,
            capabilities=router.capabilities,
            descriptions=router.descriptions,
        )
        worker = Worker(
            config, model, AllowCatalog(), handlers=handlers, store=store, delegation=delegation
        )
        worker.now = lambda: FIXTURE_NOW
        try:
            result = await worker.handle(
                UserUtterance("voice-evals", 1, 0, 1000, transcript, SttSource.LFM3_AUDIO)
            )
            [entry] = [e for e in worker.audit.entries if e.step is None][:1]
            held = PENDING_ID.search(result.text)
            pending = store.get_pending(held[0], now=FIXTURE_NOW) if held else None
            return Observed(
                outcome=result.outcome.value,
                operation=result.operation,
                reason=entry.reason_class,
                executed=tuple(handlers.calls),
                handed_to=tuple(backend.sent),
                state_changed=store.active() != before,
                answer=result.text,
                model_ms=entry.model_ms or 0,
                held_for=pending.args.get("agent", "") if pending else "",
            )
        finally:
            if worker.runs is not None:
                await worker.runs.aclose()
            store.close()


async def run(
    router: Router, rows: Iterable[tuple[str, str, dict[str, Any]]], repeats: int
) -> list[dict[str, Any]]:
    """``(id, transcript, loop expectation)`` rows, scored."""
    out = []
    for case_id, transcript, expect in rows:
        runs = []
        for _ in range(repeats):
            if router.pause_when_live:
                wait_while_live()
            model = OpenAICompatibleModel(
                router.config,
                agents=router.agents,
                agent_descriptions=router.descriptions,
                agent_capabilities=router.capabilities,
            )
            try:
                seen = await observe(model, router, transcript)
            finally:
                await model.aclose()
            runs.append({"failures": score(expect, seen), **asdict(seen)})
        passed = sum(not r["failures"] for r in runs)
        out.append({"id": case_id, "passed_runs": passed, "runs": repeats, "observed": runs})
        print(f"  ... {case_id}: {passed}/{repeats}", flush=True)
    return out


def main(argv: list[str]) -> int:
    os.umask(0o077)  # transcripts and audio: owner-only
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_brain_arguments(parser)
    parser.add_argument("--out", type=Path, required=True, help="the voice_hear.py output")
    parser.add_argument("--repeats", type=int, default=3)
    parser.set_defaults(ask_first=False, guardrails=True, trace=None)  # the worker's defaults
    args = parser.parse_args(argv)
    router = Router(args)
    heard = read_heard(args.out / "heard.jsonl")
    ran = {h.case for h in heard}
    expect = {
        c["id"]: loop_expectation(c)
        for c in load_cases()["cases"]
        if "loop" in c and c["id"] in ran
    }
    text = {h.case: h.text for h in heard}
    typed = [(c, text[c], e) for c, e in expect.items()]
    spoken = [
        (h.variant, h.transcript, expect[h.case])
        for h in heard
        if h.case in expect and h.transcript
    ]
    results = {
        "schema": SCHEMA,
        "model": args.model,
        "typed": asyncio.run(run(router, typed, args.repeats)),
        "spoken": asyncio.run(run(router, spoken, args.repeats)),
    }
    (args.out / "worker-loop.json").write_text(
        json.dumps(results, indent=2, ensure_ascii=False) + "\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
