"""``delegate_task``: hand one confirmed request to a background agent (Step 14).

The registry's ``backend`` picks the client: ``herdr`` (default) prompts a Pi agent
with ``herdr agent prompt --wait`` and reads its result file
(:class:`HerdrTaskDelegator`); ``opencode`` uses the earlier OpenCode server client
(:class:`OpenCodeDelegator`), which needs a password from the environment.

Only a confirmed, Kei-allowed ``delegate_task`` reaches this module, through
``FixtureHandlers.apply_write``. The agent name was already checked against the
registry, and the request against the delegation limits.

``apply_write`` is synchronous, and both of its callers (``pedro-worker confirm``
and the voice approval) reach it from inside a running event loop. So
:meth:`OpenCodeDelegator.delegate` runs the router on a fresh loop: in a worker
thread when a loop is already running, otherwise with ``asyncio.run``.

Every failure becomes :class:`DelegationFailed`. It carries a fixed spoken text and
an exception *type name* for the audit, never an exception message. The OpenCode
password is read from the environment once, when the worker starts, and is never
logged, spoken or audited.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from pedro_agents.herdr import AgentResult, HerdrDelegator
from pedro_agents.opencode import (
    AgentProtocolError,
    AgentRun,
    AgentTimeout,
    AgentUnavailable,
    Router,
    ServerEndpoint,
)
from pedro_agents.registry import (
    Registry,
    RegistryError,
    agent_capabilities,
    agent_descriptions,
    agent_names,
    load_registry,
    unconfirmed_agents,
)

from .config import AgentsConfig, ConfigError

logger = logging.getLogger(__name__)

TEXT_NOT_CONFIGURED = "Background agents are not configured."
TEXT_AGENT_FAILED = "The background agent hit a problem, so I have no answer."
TEXT_SENDING = "Sending that to the {agent} agent."
"""Said before the voice process waits on an agent, so a long wait is not silence."""
TEXT_ALREADY_SENT = "That request was already sent, so I didn't send it again."
TEXT_STARTED = "On it, I asked the {agent} agent."
"""The whole acknowledgement of an unconfirmed delegation: the request is never read back."""
MAX_RUNS_IN_FLIGHT = 3
TEXT_TOO_MANY = (
    "I'm already waiting on three agents, so I didn't send that. Ask again when one finishes."
)
TEXT_AGENT_BUSY = "The {agent} agent is still working on your last request, so I didn't send that."
TEXT_AGENT_ERROR = "The {agent} agent couldn't finish that."
LOG_NOT_CONFIGURED = (
    "background agents are not configured: the agent password variable is unset or empty"
)
_HTTP_TIMEOUT_S = 30.0
"""Per-phase httpx timeout; ``run_task`` enforces the 180 s wall clock for the whole call."""


class DelegationFailed(Exception):
    """A delegation that produced no answer. ``spoken`` is fixed text; ``kind`` is a
    fixed category or an exception type name, for the audit."""

    def __init__(self, spoken: str, kind: str) -> None:
        super().__init__(kind)
        self.spoken = spoken
        self.kind = kind


class Delegator(Protocol):
    def delegate(self, agent: str, request: str) -> str:
        """Run ``request`` on ``agent``; return the text to speak. Raises ``DelegationFailed``."""
        ...


def _failed(agent: str, exc: Exception) -> DelegationFailed:
    """The fixed spoken text and audit kind for a delegation that raised ``exc``."""
    if isinstance(exc, AgentUnavailable):
        return DelegationFailed(f"The {agent} agent didn't answer.", "AgentUnavailable")
    if isinstance(exc, AgentTimeout):
        return DelegationFailed(f"The {agent} agent ran out of time.", "AgentTimeout")
    if isinstance(exc, AgentProtocolError):
        return DelegationFailed(
            f"The {agent} agent gave an answer I couldn't read.", "AgentProtocolError"
        )
    return DelegationFailed(TEXT_AGENT_FAILED, type(exc).__name__)


def _spoken(agent: str, text: str) -> str:
    text = " ".join(text.split())
    return text if text else f"The {agent} agent had nothing to report."


class _Routes(Protocol):
    async def route(self, agent: str, request: str, *, client: httpx.AsyncClient) -> AgentRun: ...


class OpenCodeDelegator:
    """``Router.route`` on a private event loop, with a fresh loopback-only client per call."""

    def __init__(
        self,
        reg: Registry,
        password: str,
        *,
        router: _Routes | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        endpoint = ServerEndpoint(f"http://127.0.0.1:{reg.local_port}", password)
        self._router: _Routes = router if router is not None else Router(reg, endpoint)
        self._transport = transport

    def __repr__(self) -> str:
        return "OpenCodeDelegator()"

    __str__ = __repr__

    def delegate(self, agent: str, request: str) -> str:
        try:
            run = _run_on_private_loop(lambda: self._route(agent, request))
        except Exception as exc:  # a delegation must never take the worker down
            raise _failed(agent, exc) from None
        return _spoken(agent, run.text)

    async def _route(self, agent: str, request: str) -> AgentRun:
        # trust_env=False: proxy variables cannot reroute loopback traffic, no .netrc.
        async with httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT_S,
            transport=self._transport,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            return await self._router.route(agent, request, client=client)


class _Prompts(Protocol):
    def delegate(self, agent: str, request: str) -> AgentResult: ...


class HerdrTaskDelegator:
    """:class:`HerdrDelegator` as a ``Delegator`` for the held, confirmed path.

    What is spoken is worker-written (:func:`finished_text`): the agent's summary and
    items are model output and stay in its result file. A result with ``status``
    ``error`` is a failed delegation with fixed text.
    """

    def __init__(self, herdr: _Prompts) -> None:
        self._herdr = herdr

    def __repr__(self) -> str:
        return "HerdrTaskDelegator()"

    __str__ = __repr__

    def delegate(self, agent: str, request: str) -> str:
        try:
            result = self._herdr.delegate(agent, request)
        except Exception as exc:  # a delegation must never take the worker down
            raise _failed(agent, exc) from None
        if result.status != "ok":
            raise DelegationFailed(TEXT_AGENT_ERROR.format(agent=agent), "AgentError")
        return finished_text(agent, result)


def finished_text(agent: str, result: AgentResult) -> str:
    """Worker-written text for a finished run: the agent's name and how many items."""
    n = len(result.items)
    count = "no results" if n == 0 else "1 result" if n == 1 else f"{n} results"
    return f"The {agent} agent finished with {count}."


class RunBackend(Protocol):
    """The two halves of a delegation (``HerdrDelegator``); both block, so they run in threads."""

    def submit(self, agent: str, request: str) -> str: ...

    def wait_for_result(self, agent: str, run_id: str) -> AgentResult: ...


@dataclass(frozen=True)
class RunFinished:
    """How one background run ended. ``text`` is worker-written; ``kind`` is for the audit."""

    agent: str
    run_id: str
    ok: bool
    text: str
    kind: str


class AgentSlots:
    """Which agents are working: one run per agent, at most ``max_in_flight`` in all.

    Used on one event loop. A request beyond either limit is refused, not queued.
    """

    def __init__(self, max_in_flight: int = MAX_RUNS_IN_FLIGHT) -> None:
        self._max = max_in_flight
        self._busy: set[str] = set()

    def __len__(self) -> int:
        return len(self._busy)

    def refusal(self, agent: str) -> tuple[str, str] | None:
        """``(spoken text, audit reason)`` when ``agent`` cannot take a run now."""
        if agent in self._busy:
            return TEXT_AGENT_BUSY.format(agent=agent), "agent_busy"
        if len(self._busy) >= self._max:
            return TEXT_TOO_MANY, "too_many_runs"
        return None

    def take(self, agent: str) -> None:
        refused = self.refusal(agent)
        if refused is not None:
            raise DelegationFailed(*refused)
        self._busy.add(agent)

    def release(self, agent: str) -> None:
        self._busy.discard(agent)

    @contextlib.contextmanager
    def hold(self, agent: str) -> Iterator[None]:
        self.take(agent)
        try:
            yield
        finally:
            self.release(agent)


class AgentRuns:
    """Background agent runs: submit, then wait off the request path.

    At most ``max_in_flight`` runs at once, and one run per agent (herdr serializes a
    pane). A request beyond either limit is refused with fixed text, not queued: a
    queued request could run long after the owner stopped expecting it.
    """

    def __init__(self, backend: RunBackend, *, max_in_flight: int = MAX_RUNS_IN_FLIGHT) -> None:
        self._backend = backend
        self._slots = AgentSlots(max_in_flight)
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def in_flight(self) -> int:
        return len(self._slots)

    def refusal(self, agent: str) -> tuple[str, str] | None:
        return self._slots.refusal(agent)

    async def start(self, agent: str, request: str, on_done: Callable[[RunFinished], None]) -> str:
        """Submit the prompt; return its run id. The wait runs in a background task that
        calls ``on_done`` exactly once. Submission failures raise ``DelegationFailed``.

        No ``await`` follows the task's creation, so the caller can emit its "started"
        notice before ``on_done`` can run.
        """
        self._slots.take(agent)  # reserved before the await: a second request sees it busy
        try:
            run_id = await asyncio.to_thread(self._backend.submit, agent, request)
        except Exception as exc:
            self._slots.release(agent)
            raise _failed(agent, exc) from None
        task = asyncio.create_task(self._finish(agent, run_id, on_done))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return run_id

    async def _finish(
        self, agent: str, run_id: str, on_done: Callable[[RunFinished], None]
    ) -> None:
        try:
            result = await asyncio.to_thread(self._backend.wait_for_result, agent, run_id)
        except asyncio.CancelledError:
            self._slots.release(agent)
            raise
        except Exception as exc:  # a run must never take the worker down
            failed = _failed(agent, exc)
            done = RunFinished(agent, run_id, False, failed.spoken, failed.kind)
        else:
            if result.status == "ok":
                done = RunFinished(agent, run_id, True, finished_text(agent, result), "ok")
            else:
                done = RunFinished(
                    agent, run_id, False, TEXT_AGENT_ERROR.format(agent=agent), "AgentError"
                )
        self._slots.release(agent)
        on_done(done)

    async def aclose(self) -> None:
        """Stop waiting (the herdr wait itself ends at its own timeout)."""
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _run_on_private_loop[T](make: Callable[[], Awaitable[T]]) -> T:
    """Run a coroutine to completion from synchronous code, inside a loop or not."""

    async def main() -> T:
        return await make()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(main())
    # A loop is running in this thread: asyncio.run would refuse. Use a fresh loop
    # in one worker thread and wait for it (this blocks the caller, like any sync write).
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pedro-delegate") as pool:
        return pool.submit(lambda: asyncio.run(main())).result()


@dataclass(frozen=True)
class Delegation:
    agents: tuple[str, ...]
    """Registry names offered as the ``delegate_task`` enum. Empty: the tool is absent."""
    delegator: Delegator | None
    """``None``: a confirmed ``delegate_task`` is answered "not configured"."""
    unconfirmed: frozenset[str] = frozenset()
    """Agents with ``confirm: false``: sent at once, no read-back, no approval."""
    backend: RunBackend | None = None
    """Submit-then-wait client for the unconfirmed agents (herdr)."""
    capabilities: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """Each agent's ``capabilities`` from the registry: the ``action`` values its
    ``delegate_task`` may carry. An agent without any cannot be asked anything."""
    descriptions: Mapping[str, str] = field(default_factory=dict)
    """Owner-written agent descriptions from the registry, shown to the model in
    ``delegate_task``'s description."""


def configured_capabilities(cfg: AgentsConfig | None) -> dict[str, tuple[str, ...]]:
    """Each registry agent and its capabilities, from one read (no password needed).

    The keys are the agent names. A bad registry is a ``ConfigError``."""
    return {} if cfg is None else agent_capabilities(_registry(cfg))


def _registry(cfg: AgentsConfig) -> Registry:
    try:
        return load_registry(cfg.registry_path)
    except RegistryError as exc:
        raise ConfigError(f"agents.registry_path: {exc.reason}") from None


def load_delegation(cfg: AgentsConfig | None, env: Mapping[str, str] | None = None) -> Delegation:
    """Load the registry, once, at worker start, and build its backend's delegator.

    A bad registry is a ``ConfigError`` (fixed reason). ``herdr`` needs no secret; a
    herdr registry without ``agents_root`` is a ``ConfigError``. For ``opencode`` the
    password variable is read here: missing or empty keeps the agents offered but
    leaves no delegator, and logs a fixed message.
    """
    if cfg is None:
        return Delegation((), None)
    reg = _registry(cfg)
    if reg.backend == "herdr":
        if reg.agents_root is None:
            raise ConfigError("agents.registry_path: agents_root is required for herdr")
        herdr = HerdrDelegator(reg)
        return Delegation(
            agent_names(reg),
            HerdrTaskDelegator(herdr),
            unconfirmed=unconfirmed_agents(reg),
            backend=herdr,
            capabilities=agent_capabilities(reg),
            descriptions=agent_descriptions(reg),
        )
    password = (os.environ if env is None else env).get(cfg.password_env, "")
    if not password:
        logger.warning(LOG_NOT_CONFIGURED)
        return Delegation(
            agent_names(reg),
            None,
            capabilities=agent_capabilities(reg),
            descriptions=agent_descriptions(reg),
        )
    return Delegation(
        agent_names(reg),
        OpenCodeDelegator(reg, password),
        capabilities=agent_capabilities(reg),
        descriptions=agent_descriptions(reg),
    )
