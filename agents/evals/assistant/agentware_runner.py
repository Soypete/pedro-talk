"""Agentware's eval runner, with two differences that its suite format cannot express.

    PYTHONPATH=<agentware>/python/src python3 evals/assistant/agentware_runner.py <runner arguments>

- A command the assistant's guard, shim or CLI would refuse gets that refusal. Any
  other command gets the case's mock, as before.
- Each repeat has its own seed: the profile's seed plus the repeat's number, from 0.
  With one seed for all, the repeats are copies of each other.
"""

from __future__ import annotations

import copy
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import commands  # noqa: E402
from haikeilabs.agentware.evals import main as agentware  # noqa: E402
from haikeilabs.agentware.evals.runner import EvalCase, EvalResult, EvalRunner  # noqa: E402


class AssistantRunner(EvalRunner):
    def run_table_case(
        self,
        case: EvalCase,
        model: str,
        tool_executor: Callable[[str, dict[str, Any]], str],
        session_id: str = "",
    ) -> EvalResult:
        mocks = dict(case.mocks)
        output = mocks.pop("bash")

        def execute(name: str, args: dict[str, Any]) -> str:
            if name != "bash":
                return tool_executor(name, args)
            return commands.refusal(str(args.get("command", ""))) or output

        runner = copy.copy(self)
        if self.seed is not None:
            runner.seed = self.seed + int(session_id.rsplit(":", 1)[1])  # <suite>:<case>:<repeat>
        return EvalRunner.run_table_case(runner, replace(case, mocks=mocks), model, execute, session_id)


if __name__ == "__main__":
    commands.build()  # before the first model call: a build error must not look like a bad answer
    agentware.EvalRunner = AssistantRunner
    raise SystemExit(agentware.main())
