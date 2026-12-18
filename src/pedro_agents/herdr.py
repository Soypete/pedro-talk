"""Delegate one request to a Pi agent through herdr, then read its result file.

The agent runs in its own worktree ``<agents_root>/<agent>`` under a herdr server, on
this machine or on a saved herdr machine. One delegation is:

1. ``herdr [--machine M] agent prompt <agent> "run_id=<id>\\n<request>" --wait --timeout <ms>``
2. read ``<agents_root>/<agent>/out/<run_id>.json`` (locally, or ``ssh <M> cat …``).

The worker does not hold that wait in its request path. It uses the two halves:
:meth:`HerdrDelegator.submit` (``agent prompt`` without ``--wait``: returns once herdr
accepted the prompt) and :meth:`HerdrDelegator.wait_for_result`, run in a background
task: ``herdr agent wait <agent> --timeout <ms>`` until the agent settles, then the
result file. ``agent wait`` does not track turns and may return before the new turn
started, so a missing file with time left means "wait again", not an error.

The terminal output is for logs only; the answer is the result file. Everything the
agent writes is untrusted: the file is size-capped and schema-checked, and a file
that names another ``run_id`` (a late answer from an earlier run) is refused.

Every name that reaches an argv or a path is checked against a closed pattern before
any process starts. Processes are started with an argv list, never through a shell
(``ssh`` hands its command to the remote shell, hence the strict path patterns).
Errors carry fixed messages and never echo file contents or herdr output.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from pedro_agents.opencode import (
    MAX_REQUEST_CHARS,
    AgentProtocolError,
    AgentTimeout,
    AgentUnavailable,
    InvalidRequest,
)
from pedro_agents.registry import Registry, check_agents_root

MAX_RESULT_BYTES = 64 * 1024
MAX_SUMMARY_CHARS = 500
MAX_ITEMS = 50
DEFAULT_TIMEOUT_S = 180.0
SUBMIT_TIMEOUT_S = 15.0
POLL_S = 2.0
"""Pause before waiting again when the agent settled but its result file is not there."""
READ_TIMEOUT_S = 30.0
_GRACE_S = 15.0
"""Extra wall clock for the herdr process, so herdr's own ``timeout`` error arrives first."""
_MAX_STDERR_BYTES = 4096
_SSH_CONNECT_FAILED = 255

_AGENT = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_RUN_ID = re.compile(r"^r-[0-9a-f]{12}$")
_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ROOT = re.compile(r"^(/|~/)[A-Za-z0-9._/-]{0,200}$")
_RESULT_KEYS = frozenset({"run_id", "agent", "status", "summary", "items"})
_TIMEOUT_CODES = frozenset({"timeout"})

Runner = Callable[[list[str], float], "subprocess.CompletedProcess[bytes]"]


def run_process(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[bytes]:
    """The default runner: an argv list, no shell, no stdin, output captured."""
    return subprocess.run(  # noqa: S603 - argv list built from validated parts
        argv,
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout_s,
        check=False,
    )


def new_run_id() -> str:
    """``r-`` and 12 random hex digits (the result file name the agent writes)."""
    return f"r-{secrets.token_hex(6)}"


@dataclass(frozen=True)
class AgentResult:
    run_id: str
    status: Literal["ok", "error"]
    summary: str
    items: tuple[Any, ...]


class ResultMissing(AgentProtocolError):
    """The result file is not there (yet)."""


def _check_names(agent: str, run_id: str) -> None:
    if not _AGENT.fullmatch(agent):
        raise InvalidRequest("agent name is not allowed")
    if not _RUN_ID.fullmatch(run_id):
        raise InvalidRequest("run_id is malformed")


def _check_root(root: str) -> str:
    if not _ROOT.fullmatch(root):
        raise ValueError("root must be an absolute or ~/ path without special characters")
    return check_agents_root(root)


class ResultReader(Protocol):
    def read(self, agent: str, run_id: str) -> bytes:
        """The raw result file. Missing or oversized: ``AgentProtocolError``."""
        ...


class LocalResultReader:
    """Reads ``<root>/<agent>/out/<run_id>.json`` on this machine; refuses symlinks."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser()

    def read(self, agent: str, run_id: str) -> bytes:
        _check_names(agent, run_id)
        path = self.root / agent / "out" / f"{run_id}.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise ResultMissing("result file is missing") from None
        except OSError:
            raise AgentProtocolError("result file is unreadable") from None
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise AgentProtocolError("result file is not a regular file")
            body = f.read(MAX_RESULT_BYTES + 1)
        if len(body) > MAX_RESULT_BYTES:
            raise AgentProtocolError("result file is too large")
        return body


class SshResultReader:
    """Reads the result file on the agent host with ``ssh <host> cat <path>``."""

    def __init__(
        self,
        host: str,
        root: str,
        *,
        run: Runner = run_process,
        timeout_s: float = READ_TIMEOUT_S,
    ) -> None:
        if not _HOST.fullmatch(host):
            raise ValueError("host is not allowed")
        self.host = host
        self.root = _check_root(root).rstrip("/") or "/"
        self._run = run
        self._timeout_s = timeout_s

    def read(self, agent: str, run_id: str) -> bytes:
        _check_names(agent, run_id)
        path = f"{self.root.rstrip('/')}/{agent}/out/{run_id}.json"
        try:
            done = self._run(["ssh", self.host, "cat", path], self._timeout_s)
        except subprocess.TimeoutExpired:
            raise AgentTimeout("reading the result timed out") from None
        except OSError:
            raise AgentUnavailable("ssh could not be started") from None
        if done.returncode == _SSH_CONNECT_FAILED:
            raise AgentUnavailable("ssh could not reach the agent host")
        if done.returncode != 0:
            raise ResultMissing("result file is missing")
        if len(done.stdout) > MAX_RESULT_BYTES:
            raise AgentProtocolError("result file is too large")
        return done.stdout


def _check_request(request: str) -> None:
    if not request or len(request) > MAX_REQUEST_CHARS:
        raise InvalidRequest(f"request must be 1-{MAX_REQUEST_CHARS} characters")
    if not request.isprintable():
        raise InvalidRequest("request must be printable text")
    if "://" in request:
        raise InvalidRequest("request must not contain a URL")


def _herdr_error_code(stderr: bytes) -> str | None:
    """herdr prints ``{"id": …, "error": {"code": …, "message": …}}`` on stderr."""
    if len(stderr) > _MAX_STDERR_BYTES:
        return None
    try:
        doc = json.loads(stderr)
    except ValueError:
        return None
    err = doc.get("error") if isinstance(doc, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    return code if isinstance(code, str) else None


def parse_result(body: bytes, agent: str, run_id: str) -> AgentResult:
    """Schema-check a result file: ``{"run_id","agent","status","summary","items"}``."""
    if len(body) > MAX_RESULT_BYTES:
        raise AgentProtocolError("result file is too large")
    try:
        doc = json.loads(body)
    except ValueError:
        raise AgentProtocolError("result file is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != _RESULT_KEYS:
        raise AgentProtocolError("result file has the wrong keys")
    if doc["run_id"] != run_id:
        raise AgentProtocolError("result file belongs to another run")
    if doc["agent"] != agent:
        raise AgentProtocolError("result file names another agent")
    status = doc["status"]
    if status not in ("ok", "error"):
        raise AgentProtocolError("result status is not ok or error")
    summary = doc["summary"]
    if not isinstance(summary, str) or len(summary) > MAX_SUMMARY_CHARS:
        raise AgentProtocolError("result summary is malformed")
    items = doc["items"]
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise AgentProtocolError("result items are malformed")
    return AgentResult(run_id=run_id, status=status, summary=summary, items=tuple(items))


class HerdrDelegator:
    """Prompts a registry agent through herdr and returns its checked result file."""

    def __init__(
        self,
        reg: Registry,
        *,
        run: Runner = run_process,
        read_result: ResultReader | None = None,
        new_run_id: Callable[[], str] = new_run_id,
    ) -> None:
        if reg.agents_root is None:
            raise ValueError("the registry has no agents_root")
        self._agents = frozenset(a.name for a in reg.agents)
        self._machine = reg.herdr_machine
        self._run = run
        self._new_run_id = new_run_id
        if read_result is not None:
            self.reader: ResultReader = read_result
        elif self._machine is not None:
            self.reader = SshResultReader(self._machine, reg.agents_root, run=run)
        else:
            self.reader = LocalResultReader(reg.agents_root)

    def __repr__(self) -> str:
        return f"HerdrDelegator(machine={self._machine!r})"

    __str__ = __repr__

    def argv(self, agent: str, text: str, timeout_s: float) -> list[str]:
        machine = ["--machine", self._machine] if self._machine else []
        ms = str(int(timeout_s * 1000))
        return ["herdr", *machine, "agent", "prompt", agent, text, "--wait", "--timeout", ms]

    def _prefix(self) -> list[str]:
        return ["herdr", *(["--machine", self._machine] if self._machine else [])]

    def _start(self, agent: str, request: str) -> tuple[str, str]:
        """Check the agent and request, make a run id; return ``(run_id, prompt text)``."""
        if not _AGENT.fullmatch(agent) or agent not in self._agents:
            raise InvalidRequest("agent is not in the registry")
        _check_request(request)
        run_id = self._new_run_id()
        if not _RUN_ID.fullmatch(run_id):
            raise AgentProtocolError("generated run_id is malformed")
        return run_id, f"run_id={run_id}\n{request}"

    def _herdr(self, argv: list[str], timeout_s: float) -> None:
        """Run one herdr command; map its failure to the agent errors."""
        try:
            done = self._run(argv, timeout_s)
        except subprocess.TimeoutExpired:
            raise AgentTimeout("herdr did not return in time") from None
        except OSError:
            raise AgentUnavailable("herdr could not be started") from None
        if done.returncode != 0:
            code = _herdr_error_code(done.stderr)
            if code in _TIMEOUT_CODES:
                raise AgentTimeout("the agent did not settle in time")
            # agent_blocked, agent_prompt_stalled, not found, no server, bad CLI syntax.
            raise AgentUnavailable("herdr refused the prompt")

    def delegate(
        self, agent: str, request: str, *, timeout_s: float = DEFAULT_TIMEOUT_S
    ) -> AgentResult:
        """Prompt and wait in one call (``--wait``). Used by the held, confirmed path."""
        run_id, text = self._start(agent, request)
        self._herdr(self.argv(agent, text, timeout_s), timeout_s + _GRACE_S)
        return parse_result(self.reader.read(agent, run_id), agent, run_id)

    def submit(self, agent: str, request: str, *, timeout_s: float = SUBMIT_TIMEOUT_S) -> str:
        """Hand the prompt to the agent without waiting for its turn; return the run id.

        ``herdr agent prompt`` refuses an agent that is blocked (``agent_blocked``)
        before sending anything: that is ``AgentUnavailable``.
        """
        run_id, text = self._start(agent, request)
        self._herdr([*self._prefix(), "agent", "prompt", agent, text], timeout_s)
        return run_id

    def wait_for_result(
        self,
        agent: str,
        run_id: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        poll_s: float = POLL_S,
    ) -> AgentResult:
        """Wait until the agent settles and its ``out/<run_id>.json`` is there.

        A missing file with time left waits again; any other bad file fails at once.
        Out of time: ``AgentTimeout``.
        """
        _check_names(agent, run_id)
        if agent not in self._agents:
            raise InvalidRequest("agent is not in the registry")
        deadline = clock() + timeout_s
        while True:
            left = deadline - clock()
            if left <= 0:
                raise AgentTimeout("deadline reached")
            ms = str(max(1, int(left * 1000)))
            self._herdr([*self._prefix(), "agent", "wait", agent, "--timeout", ms], left + _GRACE_S)
            try:
                return parse_result(self.reader.read(agent, run_id), agent, run_id)
            except ResultMissing:
                if deadline - clock() <= poll_s:
                    raise AgentTimeout("the agent settled without a result") from None
                sleep(poll_s)
