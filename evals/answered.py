"""Did the brain answer every request? If not, the run is invalid: a failed model call says
nothing about the model, and must never count as a "no tool" pass.

    uv run python evals/answered.py <directory with benchmark.json and routing.jsonl>

Exits with ``EXIT_INVALID`` when a call failed, whatever the pass rate.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

EXIT_INVALID = 3
"""The runner itself exits 0 or 1 by pass rate, also when some of its requests failed."""

LOOP_UNANSWERED = frozenset({"model_unavailable", "out_of_time"})
"""The worker's audit reasons for a model call that failed or was cut off."""


def unanswered(routing: Path) -> int:
    """Failed model calls of a first-step run. Both records are read: the runner counts the
    requests that errored, and results from before 2026-12-06 show them in the trace only."""
    benchmark = json.loads((routing / "benchmark.json").read_text())
    errors: int = sum(suite.get("errors", 0) for suite in benchmark["results"])
    trace = routing / "routing.jsonl"  # absent when the runner asked the model directly
    lines = trace.read_text().splitlines() if trace.exists() else []
    failed = sum(1 for line in lines if json.loads(line)["outcome"] == "failed")
    return max(errors, failed)


def main(argv: list[str]) -> int:
    failed = unanswered(Path(argv[0]))
    if failed:
        print(f"INVALID RUN: {failed} model calls failed; do not use its scores", file=sys.stderr)
        return EXIT_INVALID
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
