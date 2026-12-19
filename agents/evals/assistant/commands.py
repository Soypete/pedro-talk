"""Which commands the assistant could run: the guard's and the shim's rules, then the real CLI.

Only the fixture source is used.
"""

from __future__ import annotations

import functools
import re
import shlex
import subprocess
import tempfile
from pathlib import Path

from cases import TIME_ZONE

AGENT = Path(__file__).resolve().parents[2] / "assistant"
TOOLS = ("inbox", "web")

# The same text and rule as guard/rules.ts.
GUARD_REFUSAL = (
    "guard: command not allowed. Run one tool command by itself, such as `inbox search --limit 10`: no cd before it, and no &&, ;, | or redirects. You already run in the right folder"
)

_FORBIDDEN = re.compile(r"[;|&$`<>(){}\\\x00-\x1f\x7f]")


def blocked(command: str) -> bool:
    """Whether the guard would stop the command before anything runs."""
    first = next((word for word in command.split(" ") if word), "")
    return _FORBIDDEN.search(command) is not None or first not in TOOLS


def refusal(command: str) -> str | None:
    """What the model would see if the command is refused, or ``None`` if it would run."""
    if blocked(command):
        return GUARD_REFUSAL
    try:
        tool, *args = shlex.split(command)
    except ValueError:
        return _failed("bash: unexpected EOF while looking for matching quote", 2)
    if tool not in TOOLS:
        return GUARD_REFUSAL
    if args and args[0].startswith("-"):  # bin/shim.sh
        return _failed('{"error":"flag_not_allowed"}', 2)
    return _ask_cli(tool, tuple(args))


def build() -> Path:
    """The folder with both CLIs, built once per process."""
    return Path(_build().name)


@functools.cache
def _build() -> tempfile.TemporaryDirectory[str]:
    folder = tempfile.TemporaryDirectory(prefix="assistant-eval-")
    packages = [f"./tools/{tool}" for tool in TOOLS]
    subprocess.run(["go", "build", "-o", folder.name + "/", *packages], cwd=AGENT, check=True)
    return folder


@functools.cache
def _ask_cli(tool: str, args: tuple[str, ...]) -> str | None:
    done = subprocess.run(
        [build() / tool, "--source", "fixture", *args],
        cwd=AGENT, env={"TZ": TIME_ZONE}, capture_output=True, text=True, timeout=30, check=False,
    )
    return None if done.returncode == 0 else _failed(done.stderr.strip(), done.returncode)


def _failed(output: str, code: int) -> str:
    return f"{output}\n\nCommand exited with code {code}"  # as Pi's bash tool reports it
