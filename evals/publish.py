"""Copy a run's scores out of its raw folder, for git. Nothing else is ever copied.

    uv run python evals/publish.py evals/raw/<run> evals/results/<run>

A runner writes everything to ``evals/raw/<run>/`` (git-ignored, owner-only): transcripts,
model text, audio. Only the files named in ``SCORES`` may be committed. They hold counts,
check results and times, not what was said. ``tests/test_no_chat_logs.py`` checks the same list.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from pedro_agents.registry import agent_capabilities, agent_names, load_registry
from pedro_protocol import Outcome
from pedro_worker.catalog import operations

SCORES = frozenset(
    {"benchmark.json", "benchmark.md", "report.md", "compare.md", "run.json", "scores.json"}
)


_ERROR_BODY = re.compile(
    r"(error: \w+: HTTP \d{3}): .*?(?=; repeat \d+/\d+: |\s*\|\s*$|$)", re.DOTALL | re.MULTILINE
)
"""A failed request: the status is enough, the server's reply is not ours to publish."""
_TEXT_ARGUMENT = re.compile(
    r"""(argument '\w+' is )('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""
)


def _fixed_values() -> frozenset[str]:
    """Values from a closed list: agents, their actions, operations and outcomes."""
    registry = load_registry(Path(__file__).resolve().parent.parent / "agents.json")
    agents = agent_names(registry)
    actions = {a for names in agent_capabilities(registry).values() for a in names}
    return frozenset({*agents, *actions, *operations(agents), *(o.value for o in Outcome)})


FIXED = _fixed_values()
_FIXED_SHAPE = re.compile(r"\d{2}:\d{2}|\d{4}-\d{2}-\d{2}|wf-\d{1,6}|today|tomorrow")


def _argument(found: re.Match[str]) -> str:
    """Which wrong agent was picked is a score. Free text can be the owner's words, also in an
    argument that should have held an agent's name, so the value decides."""
    value = found[2][1:-1]
    fixed = value in FIXED or _FIXED_SHAPE.fullmatch(value) is not None
    return found[0] if fixed else f"{found[1]}other text"


def without_text(reason: str) -> str:
    """A check's reason without a server's reply or free text."""
    return _TEXT_ARGUMENT.sub(_argument, _ERROR_BODY.sub(r"\1", reason))


def clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return without_text(value) if isinstance(value, str) else value


def clean_file(name: str, text: str) -> str:
    if name.endswith(".json"):
        return json.dumps(clean(json.loads(text)), indent=2, ensure_ascii=False) + "\n"
    return "\n".join(without_text(line) for line in text.split("\n"))


def publish(raw: Path, out: Path) -> list[Path]:
    copied = []
    for source in sorted(raw.rglob("*")):
        if source.name in SCORES and source.is_file():
            target = out / source.relative_to(raw)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(clean_file(source.name, source.read_text()))
            copied.append(target)
    return copied


def main(argv: list[str]) -> int:
    raw, out = map(Path, argv)
    print(f"scores: {len(publish(raw, out))} files in {out}; raw output stays in {raw}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
