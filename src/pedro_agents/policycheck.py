"""Ask Kei whether a group may use a target. Developer tooling: runs at render time only.

The running agents never shell out to ``kei``; this module exists so that
``pedro-agents render`` can refuse to write an ``allow`` that Kei does not grant.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from subprocess import CompletedProcess
from typing import Protocol

from pedro_agents.registry import AgentSpec

CHECK_TIMEOUT_S = 10.0

_WORKSPACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
_GROUP = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_TARGET = re.compile(r"^(skill|shell|mcp):[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class PolicyChecker(Protocol):
    def allowed(self, target: str, group: str) -> bool: ...


class KeiCliChecker:
    """``kei policy test`` as a checker (kei 0.6.1).

    Command (flags come first: ``kei`` stops parsing flags at the first positional)::

        kei policy test --workspace WS --as group:GROUP --json TARGET

    Parsed fields: ``decision`` must be exactly the string ``"allow"`` and/or
    ``allowed`` must be exactly boolean ``true``; at least one must be present and
    every present one must agree (any conflict is a deny). Example::

        {"decision": "allow"}

    NOT VERIFIED LIVE: ``kei policy test -h`` documents the flags (``--as``,
    ``--json``, ``--workspace``) but not the output, and no logged-in workspace was
    available when this was written. The field names above are the expected shape.
    Anything else is a deny, so a wrong guess fails closed (every render refuses)
    rather than allowing something. Confirm against a real run before relying on it.

    Exit code other than 0, a timeout, a missing binary, non-JSON output, or any
    other shape all return ``False``. No secret is ever put on the command line.
    """

    def __init__(
        self,
        workspace: str,
        run: Callable[..., CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self._workspace = workspace
        self._run = run

    def allowed(self, target: str, group: str) -> bool:
        if (
            not _WORKSPACE.match(self._workspace)
            or not _GROUP.match(group)
            or not _TARGET.match(target)
        ):
            return False
        argv = [
            "kei", "policy", "test",
            "--workspace", self._workspace,
            "--as", f"group:{group}",
            "--json",
            target,
        ]  # fmt: skip
        try:
            done = self._run(
                argv, capture_output=True, text=True, timeout=CHECK_TIMEOUT_S, check=False
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if done.returncode != 0:
            return False
        try:
            data = json.loads(done.stdout)
        except (ValueError, TypeError):
            return False
        if not isinstance(data, dict):
            return False
        # Every signal present must say allow, and at least one must be present.
        votes = []
        if "decision" in data:
            votes.append(data["decision"] == "allow")
        if "allowed" in data:
            votes.append(data["allowed"] is True)
        return bool(votes) and all(votes)


def targets(agent: AgentSpec) -> list[str]:
    """Every Kei target an agent's config would grant."""
    return [
        f"skill:{agent.skill}",
        *(f"shell:{cli}" for cli in agent.clis),
        *(f"mcp:{name}" for name in agent.mcp),
    ]
