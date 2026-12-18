"""Run one assistant request through ``run-task`` in the agent's OpenShell sandbox.

One call to :meth:`OpenShellDriver.run` is:

1. **Ready the sandbox.** Rule: *create on first use, reuse only our own, never
   delete.* A missing sandbox is created with its credential providers (``providers_for``)
   and three labels: ``pedro-managed-by``, ``pedro-agent`` and ``pedro-config`` (a
   fingerprint of image, policy and providers). A sandbox of that name is reused only
   when all three match; any other is refused (``sandbox_not_owned`` /
   ``sandbox_config_changed``) and the owner deletes it.
2. **Exec once.** ``/opt/agent/bin/run-task``, no login shell, no environment but
   ``KEI_GMAIL_CONNECTOR_ID`` when the config has that connector; stdin is exactly
   ``contract.encode_request(request)``. Stdout is capped at the contract's line limit
   while it streams.
3. **Decode** with ``contract.decode_result`` against the request's correlation id. The
   exit code must agree with ``status`` (0: ``ok``/``refused``, 1: ``error``; 2 means
   ``run-task`` refused the request). An ``error`` result is returned: what to say
   about it is the worker's call.
4. **Remove the conversation logs** in the sandbox, whatever happened in step 2 or 3, if
   the sandbox was reached. An older image writes one for every run, asked or not. With
   ``keep_logs`` (debugging only) they are copied out first: every
   ``/sandbox/logs/<id>.jsonl`` is read with ``cat``, written to ``log_dir`` on this
   machine (directory ``0700``, file ``0600``, never overwriting an earlier copy), then
   removed in the sandbox. A copy that fails leaves the file where it is; the next run
   tries again. A log problem never changes the run's result.

Everything the sandbox prints is untrusted. Nothing secret is sent: the argv is a
constant, the one variable is a connector's id, and stdin is the contract line. The model credential
reaches the sandbox only through the gateway's provider, and so does the search key.

One ``run-task`` per run: an exec whose outcome is unknown (deadline, broken stream) is
a failure, never retried, because the assistant may already have acted. One run per
agent at a time. Every failure is a ``SandboxFailure`` with a fixed ``reason`` code
(contract error codes included); no message carries sandbox output or gateway text.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import stat
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pedro_agents.contract import (
    MAX_LINE_BYTES,
    AssistantRequest,
    AssistantResult,
    ContractError,
    decode_result,
    encode_request,
)
from pedro_agents.openshell_config import (
    AgentSandbox,
    GatewayConfig,
    OpenShellConfig,
    OpenShellConfigError,
)

logger = logging.getLogger(__name__)

RUN_TASK = "/opt/agent/bin/run-task"
"""The sandbox contract's entry point (fixed; built into the agent image)."""
KEEP_LOG = "--conversation-log"
"""Asks ``run-task`` to write a log. An image from before this flag ignores it and always
writes one."""
GMAIL_CONNECTOR = "KEI_GMAIL_CONNECTOR_ID"
"""The only environment variable that is ever passed, and only to ``run-task``."""
LOG_DIR_IN_SANDBOX = "/sandbox/logs"
"""Where the Pi logging extension writes ``<correlation_id>.jsonl``."""
MAX_STDERR_BYTES = 64 * 1024
"""Stderr is counted and dropped; a flood is cut off like oversized stdout."""
MAX_LOG_BYTES = 32 * 1024 * 1024
"""A bigger log is left in the sandbox (a warning is logged each run)."""
MAX_LOGS_PER_RUN = 20
"""Leftover logs are copied a few at a time, so one run never waits long on them."""
MAX_LOCAL_COPIES = 100
"""``<id>.jsonl``, ``<id>.1.jsonl`` ... ``<id>.99.jsonl``: an earlier copy is never replaced."""
LOG_EXEC_TIMEOUT_S = 30
READY_PHASE = 2
"""``openshell_pb2.SANDBOX_PHASE_READY`` (checked against the SDK in the tests)."""
ERROR_PHASE = 3
"""``openshell_pb2.SANDBOX_PHASE_ERROR``: the container exited (bad image or policy)."""

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REQUEST_REJECTED = 2

LABEL_MANAGED_BY = "pedro-managed-by"
LABEL_AGENT = "pedro-agent"
LABEL_CONFIG = "pedro-config"
MANAGED_BY = "pedro-worker"

_REMOTE_LOG = re.compile(r"^/sandbox/logs/([a-z0-9][a-z0-9-]{0,63})\.jsonl$")
"""A contract correlation id as file name: nothing else is copied or removed."""
_GATEWAY_DOWN = frozenset({"UNAVAILABLE", "UNAUTHENTICATED", "PERMISSION_DENIED"})


def provider_for(agent: str) -> str:
    """The OpenShell credential provider every agent sandbox gets: ``kei-<agent>``."""
    return f"kei-{agent}"


def providers_for(agent: str, sandbox: AgentSandbox) -> tuple[str, ...]:
    """With ``search_provider`` also the one that holds the web search key."""
    search = (f"search-{agent}",) if sandbox.search_provider else ()
    return (provider_for(agent), *search)


class SandboxFailure(Exception):
    """A run that produced no result. ``reason`` is a fixed code for the log and audit."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SandboxUnavailable(SandboxFailure):
    """The gateway or the sandbox could not be reached or prepared, or the agent is busy."""


class SandboxTimeout(SandboxFailure):
    """The sandbox did not become ready, or ``run-task`` did not finish, in time."""


class SandboxProtocolError(SandboxFailure):
    """``run-task`` answered, but not with one valid result line for this request."""


# --- the narrow SDK surface this driver uses (``openshell.sandbox.SandboxClient``) ---


class _Status(Protocol):
    @property
    def phase(self) -> int: ...


class _SandboxRef(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def labels(self) -> Mapping[str, str]: ...

    @property
    def status(self) -> _Status: ...


class SandboxClientLike(Protocol):
    def get(self, name: str, *, workspace: str) -> _SandboxRef: ...

    def create(
        self,
        *,
        workspace: str,
        spec: Any = None,
        name: str | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> _SandboxRef: ...

    def wait_ready(self, name: str, *, workspace: str, timeout_seconds: float) -> _SandboxRef: ...

    def exec_stream(
        self,
        sandbox: str,
        command: Sequence[str],
        *,
        workspace: str,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: int | None = None,
        no_login_shell: bool = False,
    ) -> Iterable[Any]: ...

    def close(self) -> None: ...


ClientFactory = Callable[[GatewayConfig], SandboxClientLike]
SpecFactory = Callable[[AgentSandbox, tuple[str, ...]], Any]
"""``(sandbox, providers) -> SandboxSpec``."""


def _grpc_code(exc: BaseException) -> str | None:
    """The gRPC status code name of an SDK error (duck-typed: offline tests need no grpc)."""
    code = getattr(exc, "code", None)
    if not callable(code):
        return None
    try:
        value = code()
    except Exception:
        return None
    name = getattr(value, "name", None)
    return name if isinstance(name, str) else None


def _gateway_failure(exc: BaseException, default: str) -> SandboxFailure:
    code = _grpc_code(exc)
    if code == "DEADLINE_EXCEEDED":
        return SandboxTimeout("gateway_timeout")
    if code in _GATEWAY_DOWN:
        return SandboxUnavailable("gateway_unavailable")
    return SandboxUnavailable(default)


@dataclass(frozen=True)
class _Exec:
    stdout: bytes
    exit_code: int


class _Oversized(Exception):
    """Internal: a stream went over its byte limit (``which`` is the stream)."""

    def __init__(self, which: str) -> None:
        super().__init__(which)
        self.which = which


def _collect(stream: Iterable[Any], max_stdout: int) -> _Exec:
    """Read one exec stream: bounded stdout, counted stderr, exactly one exit code.

    Raises ``_Oversized``, ``SandboxFailure`` (odd events, no exit) or whatever the SDK
    raises; the caller maps those."""
    stdout = bytearray()
    stderr_bytes = 0
    exit_code: int | None = None
    for item in stream:
        which = getattr(item, "stream", None)
        if which is not None:
            data = getattr(item, "data", None)
            if not isinstance(data, bytes):
                raise SandboxProtocolError("stream_event_invalid")
            if which == "stdout":
                stdout.extend(data)
                if len(stdout) > max_stdout:
                    raise _Oversized("stdout")
            elif which == "stderr":
                stderr_bytes += len(data)
                if stderr_bytes > MAX_STDERR_BYTES:
                    raise _Oversized("stderr")
            else:
                raise SandboxProtocolError("stream_event_invalid")
        elif isinstance(getattr(item, "exit_code", None), int):
            if exit_code is not None:
                raise SandboxProtocolError("stream_event_invalid")
            exit_code = item.exit_code
        else:
            raise SandboxProtocolError("stream_event_invalid")
    if exit_code is None:
        raise SandboxUnavailable("exec_outcome_unknown")
    return _Exec(bytes(stdout), exit_code)


def _exec(
    client: SandboxClientLike,
    sandbox: str,
    workspace: str,
    argv: list[str],
    *,
    timeout_s: int,
    max_stdout: int,
    stdin: bytes | None = None,
    gmail_connector_id: str | None = None,
) -> _Exec:
    """One exec, stream closed afterwards. SDK errors pass through unmapped."""
    stream: Iterable[Any] | None = None
    env = {} if gmail_connector_id is None else {"env": {GMAIL_CONNECTOR: gmail_connector_id}}
    try:
        stream = client.exec_stream(
            sandbox,
            argv,
            workspace=workspace,
            stdin=stdin,
            timeout_seconds=timeout_s,
            no_login_shell=True,
            **env,
        )
        return _collect(stream, max_stdout)
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):  # best effort; the outcome is known
                close()


class OpenShellDriver:
    """Runs ``run-task`` for one assistant request in the agent's OpenShell sandbox."""

    def __init__(
        self,
        config: OpenShellConfig,
        *,
        client_factory: ClientFactory,
        spec_factory: SpecFactory,
        keep_logs: bool = False,
    ) -> None:
        self._config = config
        self._client_factory = client_factory
        self._spec_factory = spec_factory
        self._busy: set[str] = set()
        self._lock = threading.Lock()
        self._logs = LogDir(config.log_dir) if keep_logs else None

    def __repr__(self) -> str:
        return f"OpenShellDriver(agents={sorted(self._config.agents)!r})"

    __str__ = __repr__

    def run(self, agent: str, request: AssistantRequest) -> AssistantResult:
        """The validated result for ``request``. Any failure: ``SandboxFailure``.

        Blocks for up to the sandbox start plus ``run_timeout_s`` (plus the logs):
        call it from a worker thread."""
        with self._claimed(agent):
            return self._run(agent, request)

    def prepare(self, agent: str) -> None:
        """Make the agent's sandbox ready, so that a later run need not wait for it. Blocks
        for up to ``start_timeout_s``. Only leftover conversation logs are removed in it.
        Any failure: ``SandboxFailure``."""
        with self._claimed(agent):
            gateway = self._config.gateway_for(agent)
            with self._client(gateway) as client:
                sandbox = self._config.agents[agent]
                self._ensure_ready(client, agent, sandbox, gateway.workspace)
                if self._logs is None:
                    _remove_logs(client, sandbox.sandbox, gateway.workspace)

    # --- internals ---

    @contextlib.contextmanager
    def _claimed(self, agent: str) -> Iterator[None]:
        if agent not in self._config.agents:
            raise SandboxUnavailable("unknown_agent")
        with self._lock:
            if agent in self._busy:
                raise SandboxUnavailable("agent_busy")
            self._busy.add(agent)
        try:
            yield
        finally:
            with self._lock:
                self._busy.discard(agent)

    @contextlib.contextmanager
    def _client(self, gateway: GatewayConfig) -> Iterator[SandboxClientLike]:
        try:
            client = self._client_factory(gateway)
        except SandboxFailure:
            raise
        except Exception:
            raise SandboxUnavailable("gateway_client_failed") from None
        try:
            yield client
        finally:
            with contextlib.suppress(Exception):  # closing must not mask the result
                client.close()

    def _run(self, agent: str, request: AssistantRequest) -> AssistantResult:
        sandbox = self._config.agents[agent]
        gateway = self._config.gateway_for(agent)
        try:
            line = encode_request(request)
        except ContractError as exc:
            raise SandboxProtocolError(f"request_{exc.code}") from None
        with self._client(gateway) as client:
            self._ensure_ready(client, agent, sandbox, gateway.workspace)
            try:
                done = self._run_task(client, sandbox, gateway.workspace, line)
            finally:
                # The sandbox was reached: no log stays in it, whatever the run did.
                if self._logs is None:
                    _remove_logs(client, sandbox.sandbox, gateway.workspace)
                else:
                    self._copy_logs(client, self._logs, sandbox.sandbox, gateway.workspace)
        return _result(request.correlation_id, done)

    def _ensure_ready(
        self, client: SandboxClientLike, agent: str, sandbox: AgentSandbox, workspace: str
    ) -> None:
        providers = providers_for(agent, sandbox)
        fingerprint = _fingerprint(sandbox, providers)
        labels = {LABEL_MANAGED_BY: MANAGED_BY, LABEL_AGENT: agent, LABEL_CONFIG: fingerprint}
        created_id: str | None = None
        try:
            ref = client.get(sandbox.sandbox, workspace=workspace)
        except Exception as exc:
            if _grpc_code(exc) != "NOT_FOUND":
                raise _gateway_failure(exc, "gateway_unavailable") from None
            created_id = self._create(client, sandbox, providers, workspace, labels)
        else:
            _check_owned(ref, agent, fingerprint)
        try:
            ready = client.wait_ready(
                sandbox.sandbox, workspace=workspace, timeout_seconds=sandbox.start_timeout_s
            )
        except Exception as exc:
            if _grpc_code(exc) is not None:
                raise _gateway_failure(exc, "sandbox_not_ready") from None
            # The SDK's own SandboxError: error phase, stopped, suspended, or timeout.
            if _phase(client, sandbox.sandbox, workspace) == ERROR_PHASE:
                raise SandboxUnavailable("sandbox_error") from None
            raise SandboxTimeout("sandbox_not_ready") from None
        if created_id is not None and ready.id != created_id:
            raise SandboxUnavailable("sandbox_identity_changed")
        if created_id is None:
            _check_owned(ready, agent, fingerprint)
        if ready.status.phase != READY_PHASE:  # wait_ready also returns a completed one
            raise SandboxUnavailable("sandbox_not_ready")

    def _create(
        self,
        client: SandboxClientLike,
        sandbox: AgentSandbox,
        providers: tuple[str, ...],
        workspace: str,
        labels: Mapping[str, str],
    ) -> str:
        try:
            spec = self._spec_factory(sandbox, providers)
        except OpenShellConfigError:
            raise SandboxUnavailable("policy_invalid") from None
        except Exception:
            raise SandboxUnavailable("spec_invalid") from None
        try:
            created = client.create(
                workspace=workspace, spec=spec, name=sandbox.sandbox, labels=labels
            )
        except Exception as exc:
            if _grpc_code(exc) == "ALREADY_EXISTS":  # someone else made it meanwhile
                raise SandboxUnavailable("sandbox_not_owned") from None
            raise _gateway_failure(exc, "sandbox_create_failed") from None
        created_id = getattr(created, "id", None)
        if not isinstance(created_id, str) or not created_id:
            raise SandboxUnavailable("sandbox_create_failed")
        return created_id

    def _run_task(
        self, client: SandboxClientLike, sandbox: AgentSandbox, workspace: str, line: bytes
    ) -> _Exec:
        try:
            return _exec(
                client,
                sandbox.sandbox,
                workspace,
                [RUN_TASK] if self._logs is None else [RUN_TASK, KEEP_LOG],
                timeout_s=sandbox.run_timeout_s,
                max_stdout=MAX_LINE_BYTES,
                stdin=line,
                gmail_connector_id=sandbox.gmail_connector_id,
            )
        except _Oversized as exc:
            raise SandboxProtocolError(
                "line_too_long" if exc.which == "stdout" else "output_too_large"
            ) from None
        except SandboxFailure:
            raise
        except Exception as exc:
            # The command may have run: report it, never retry it.
            code = _grpc_code(exc)
            if code == "DEADLINE_EXCEEDED":
                raise SandboxTimeout("run_timeout") from None
            if code in _GATEWAY_DOWN:
                raise SandboxUnavailable("gateway_unavailable") from None
            raise SandboxUnavailable("exec_outcome_unknown") from None

    def _copy_logs(
        self, client: SandboxClientLike, logs: LogDir, sandbox: str, workspace: str
    ) -> None:
        """Copy every conversation log out, then remove it in the sandbox. Never raises."""
        try:
            listing = _exec(
                client,
                sandbox,
                workspace,
                ["find", LOG_DIR_IN_SANDBOX, "-maxdepth", "1", "-type", "f", "-name", "*.jsonl"],
                timeout_s=LOG_EXEC_TIMEOUT_S,
                max_stdout=64 * 1024,
            )
        except Exception:
            logger.warning("conversation logs: listing failed; they stay in the sandbox")
            return
        if listing.exit_code != 0:
            return  # no log directory yet
        paths = [p for p in listing.stdout.decode(errors="replace").splitlines() if p]
        copied = 0
        for path in paths:
            match = _REMOTE_LOG.fullmatch(path)
            if match is None:
                logger.warning("conversation logs: skipped an unexpected file name")
                continue
            if copied >= MAX_LOGS_PER_RUN:
                break
            copied += 1
            if not self._copy_one(client, logs, sandbox, workspace, path, match.group(1)):
                return  # the gateway or the local directory is failing: try next run

    def _copy_one(
        self,
        client: SandboxClientLike,
        logs: LogDir,
        sandbox: str,
        workspace: str,
        path: str,
        cid: str,
    ) -> bool:
        """Copy one log, then remove it. ``False``: stop this pass (keep the file)."""
        try:
            done = _exec(
                client,
                sandbox,
                workspace,
                ["cat", "--", path],
                timeout_s=LOG_EXEC_TIMEOUT_S,
                max_stdout=MAX_LOG_BYTES,
            )
        except _Oversized:
            logger.warning("conversation logs: a log is too large to copy; it stays")
            return True
        except Exception:
            logger.warning("conversation logs: copy failed; the log stays in the sandbox")
            return False
        if done.exit_code != 0:
            return True  # gone meanwhile
        if not logs.save(cid, done.stdout):
            return False
        try:
            _exec(
                client,
                sandbox,
                workspace,
                ["rm", "-f", "--", path],
                timeout_s=LOG_EXEC_TIMEOUT_S,
                max_stdout=1024,
            )
        except Exception:
            logger.warning("conversation logs: removing the sandbox copy failed")
            return False
        return True


def _remove_logs(client: SandboxClientLike, sandbox: str, workspace: str) -> None:
    """Remove every conversation log in the sandbox, unread. Never raises: what stays is
    tried again after the next run and at the next start. ``run-task`` makes the directory."""
    removed = False
    with contextlib.suppress(Exception):
        done = _exec(
            client,
            sandbox,
            workspace,
            ["rm", "-rf", "--", LOG_DIR_IN_SANDBOX],
            timeout_s=LOG_EXEC_TIMEOUT_S,
            max_stdout=1024,
        )
        removed = done.exit_code == 0
    if not removed:
        logger.warning("conversation logs in the sandbox could not be removed; trying again later")


def _result(correlation_id: str, done: _Exec) -> AssistantResult:
    if done.exit_code == EXIT_REQUEST_REJECTED:
        raise SandboxProtocolError("request_rejected")
    if done.exit_code not in (EXIT_OK, EXIT_ERROR):
        raise SandboxProtocolError("nonzero_exit")
    try:
        result = decode_result(done.stdout, correlation_id)
    except ContractError as exc:
        raise SandboxProtocolError(exc.code) from None
    expected = EXIT_ERROR if result.status == "error" else EXIT_OK
    if done.exit_code != expected:
        raise SandboxProtocolError("exit_status_mismatch")
    return result


class LogDir:
    """The local copies: ``<dir>/<id>.jsonl`` (``0600``) in a ``0700`` directory.

    Refuses a symlinked directory or one owned by someone else. A name already taken
    gets ``.1``, ``.2`` ...: a copy is never overwritten or appended to. Each copy is
    written to a temporary file first and linked into place."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _ready(self) -> bool:
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = self.root.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                return False
            if st.st_uid != os.getuid():
                return False
            if stat.S_IMODE(st.st_mode) != 0o700:
                self.root.chmod(0o700)
        except OSError:
            return False
        return True

    def save(self, cid: str, body: bytes) -> bool:
        if not self._ready():
            logger.warning("conversation logs: the local log directory is unusable")
            return False
        tmp = self.root / f".{cid}.partial"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except OSError:
            logger.warning("conversation logs: could not start a local copy")
            return False
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            for n in range(MAX_LOCAL_COPIES):
                name = f"{cid}.jsonl" if n == 0 else f"{cid}.{n}.jsonl"
                try:
                    os.link(tmp, self.root / name)  # refuses a name that is taken
                except FileExistsError:
                    continue
                return True
            logger.warning("conversation logs: too many copies of one log")
            return False
        except OSError:
            logger.warning("conversation logs: writing the local copy failed")
            return False
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()


def _phase(client: SandboxClientLike, name: str, workspace: str) -> int | None:
    try:
        return client.get(name, workspace=workspace).status.phase
    except Exception:
        return None


def _fingerprint(sandbox: AgentSandbox, providers: tuple[str, ...]) -> str:
    try:
        return sandbox.fingerprint(*providers)
    except OpenShellConfigError as exc:
        raise SandboxUnavailable(exc.reason) from None


def _check_owned(ref: _SandboxRef, agent: str, fingerprint: str) -> None:
    labels = getattr(ref, "labels", None) or {}
    if labels.get(LABEL_MANAGED_BY) != MANAGED_BY or labels.get(LABEL_AGENT) != agent:
        raise SandboxUnavailable("sandbox_not_owned")
    if labels.get(LABEL_CONFIG) != fingerprint:
        raise SandboxUnavailable("sandbox_config_changed")


# --- the real SDK (optional extra ``openshell``) ---


def sdk_client_factory(gateway: GatewayConfig) -> SandboxClientLike:
    """A ``SandboxClient`` over mTLS. The SDK reads the client bundle by path."""
    try:
        from openshell.sandbox import SandboxClient, TlsConfig
    except ImportError:
        raise SandboxUnavailable("openshell_sdk_missing") from None
    client: SandboxClientLike = SandboxClient(
        gateway.grpc_target(),
        tls=TlsConfig(
            ca_path=gateway.ca_path, cert_path=gateway.cert_path, key_path=gateway.key_path
        ),
        timeout=gateway.rpc_timeout_s,
    )
    return client


def sdk_spec(sandbox: AgentSandbox, providers: tuple[str, ...]) -> Any:
    """``SandboxSpec``: the image, the policy file (strict protobuf JSON) and the
    credential providers. No environment variables are set."""
    try:
        from google.protobuf import json_format
        from openshell._proto import openshell_pb2, sandbox_pb2
    except ImportError:
        raise SandboxUnavailable("openshell_sdk_missing") from None
    policy = sandbox_pb2.SandboxPolicy()
    try:
        json_format.Parse(sandbox.policy_bytes(), policy, ignore_unknown_fields=False)
    except json_format.ParseError:
        raise OpenShellConfigError("policy_invalid") from None
    spec = openshell_pb2.SandboxSpec()
    spec.template.image = sandbox.image
    spec.policy.CopyFrom(policy)
    spec.providers.extend(providers)
    return spec
