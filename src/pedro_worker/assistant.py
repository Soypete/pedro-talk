"""Ask the assistant in the sandbox: one request in, one untrusted result out.

The worker has no model on this path. It sends the owner's words with a short context
and gets back what to say, plus at most one proposed change or draft. Nothing here acts
on a result: the worker validates a proposal, asks Kei and holds it for the owner's yes.

The run is blocking and cannot be stopped, so it happens in a thread. When it takes
longer than the deadline the owner gets an answer anyway, the late result is only
logged, and the assistant stays busy until the run has really ended.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter, ValidationError

from pedro_agents.contract import (
    MAX_ACTIVE,
    MAX_HISTORY,
    ActiveItem,
    AssistantRequest,
    AssistantResult,
    Context,
    Exchange,
)
from pedro_agents.openshell import (
    OpenShellDriver,
    SandboxFailure,
    SandboxTimeout,
    sdk_client_factory,
    sdk_spec,
)
from pedro_agents.openshell_config import OpenShellConfigError, load_openshell_config

from .config import AssistantConfig, ConfigError
from .store import Item
from .transcript import TranscriptLog, utc_now

logger = logging.getLogger(__name__)

HISTORY_TTL = timedelta(minutes=10)
START_ID = "assistant-start"
"""In the log, in place of a request's correlation id."""
PREPARE_AGAIN_S = 30.0
READY_WAIT_S = 600.0
"""How long a scheduled run waits for the sandbox."""

TEXT_BUSY = "I'm still on the last one."
TEXT_NOT_READY = "I can't get to your email yet, so I did nothing. Try again in a minute."
TEXT_WEB_NOT_READY = "I can't look things up yet, so I did nothing. Try again in a minute."
TEXT_TIMEOUT = "That took too long, so I stopped waiting. Nothing was changed."
TEXT_UNAVAILABLE = "I couldn't get an answer, so I did nothing."


class AssistantDriver(Protocol):
    def run(self, agent: str, request: AssistantRequest) -> AssistantResult:
        """Blocking. A run without a result raises."""
        ...

    def prepare(self, agent: str) -> None:
        """Blocking. Make the sandbox ready, and run nothing. Raises when it is not."""
        ...


class AssistantFailed(Exception):
    """No result. ``spoken`` is a fixed text, ``reason`` a fixed code for the audit."""

    def __init__(self, spoken: str, reason: str) -> None:
        super().__init__(reason)
        self.spoken = spoken
        self.reason = reason


class Assistant:
    def __init__(
        self,
        config: AssistantConfig,
        driver: AssistantDriver,
        transcript: TranscriptLog | None,
        *,
        time_zone: Callable[[], str] | None = None,
    ) -> None:
        self._config = config
        self._driver = driver
        self._transcript = transcript
        self._time_zone = time_zone or local_time_zone
        self._history: deque[tuple[datetime, Exchange]] = deque(maxlen=MAX_HISTORY)
        self._lock = asyncio.Lock()
        self._runs = 0
        """Runs that are going on or wait for their turn."""
        self.on_web = False
        """The run that is going on, if any, may search the web."""
        self._ready = asyncio.Event()
        self._ready.set()

    # What it is told ------------------------------------------------------------------------

    def request(
        self,
        correlation_id: str,
        task: str,
        *,
        now: datetime,
        active: Iterable[Item] = (),
        history: bool = False,
    ) -> AssistantRequest:
        """Raises ``ValidationError`` when ``task`` breaks the contract's limits."""
        zone = self._time_zone()
        recent = (e for at, e in self._history if now - at < HISTORY_TTL)
        return AssistantRequest(
            correlation_id=correlation_id,
            task=_one_line(task),
            context=Context(
                now=now.astimezone(ZoneInfo(zone)).isoformat(timespec="seconds"),
                time_zone=zone,
                history=tuple(recent) if history else (),
                active=_active(active),
            ),
        )

    def web_request(self, correlation_id: str, task: str, *, now: datetime) -> AssistantRequest:
        """A request that may search the web. The sandbox allows that only without history and
        active items, and here neither can get in: both can hold email or the owner's own text."""
        return self.request(correlation_id, task, now=now, active=(), history=False)

    def remember(self, task: str, said: str, *, now: datetime) -> None:
        """Keep an exchange for the next requests: only in memory, only for a short time."""
        try:
            self._history.append((now, Exchange(owner=_one_line(task), pedro=_one_line(said))))
        except ValidationError:
            logger.info("an exchange does not fit the context, so it is not kept")

    @property
    def busy(self) -> bool:
        return self._runs > 0

    async def prepare(self) -> None:
        """Make the sandbox ready before anybody asks, and try again until it is. Creating one
        takes longer than a request may, so until then a request is told so at once."""
        self._ready.clear()
        told = ""
        while True:
            started, started_at = time.monotonic(), utc_now()
            reason = ""
            try:
                await asyncio.to_thread(self._driver.prepare, self._config.agent)
            except SandboxFailure as exc:
                reason = exc.reason
            except Exception as exc:
                reason = type(exc).__name__
            times = {
                "started": started_at.isoformat(timespec="milliseconds"),
                "ms": int((time.monotonic() - started) * 1000),
            }
            if not reason:
                self._ready.set()
                self._log(START_ID, "assistant_ready", **times)
                logger.info("the assistant is ready (%d ms)", times["ms"])
                return
            if reason != told:
                told = reason
                self._log(START_ID, "assistant_not_ready", reason=reason, **times)
                logger.warning("the assistant is not ready (%s); trying again", reason)
            await asyncio.sleep(PREPARE_AGAIN_S)

    # Asking ------------------------------------------------------------------------------

    async def ask(
        self,
        request: AssistantRequest,
        *,
        wait: bool = False,
        web: bool = False,
        on_started: Callable[[], None] | None = None,
    ) -> AssistantResult:
        """Raises ``AssistantFailed``. ``wait``: queue behind another run instead of failing.
        ``web``: the request is a ``web_request``.
        ``on_started`` is called once, when the run has been started."""
        if self.busy and not wait:
            raise AssistantFailed(TEXT_BUSY, "agent_busy")
        if not self._ready.is_set():
            if not wait:
                raise AssistantFailed(TEXT_WEB_NOT_READY if web else TEXT_NOT_READY, "not_ready")
            try:
                async with asyncio.timeout(READY_WAIT_S):
                    await self._ready.wait()
            except TimeoutError:
                raise AssistantFailed(TEXT_NOT_READY, "not_ready") from None
        self._log(
            request.correlation_id, "assistant_request", request=request.model_dump(mode="json")
        )
        self._runs += 1
        try:
            await self._lock.acquire()
        except BaseException:
            self._runs -= 1
            raise
        started, started_at = time.monotonic(), utc_now()
        waiting = True
        self.on_web = web
        run = asyncio.create_task(asyncio.to_thread(self._driver.run, self._config.agent, request))

        def ended(_: asyncio.Task[AssistantResult]) -> None:
            self._runs -= 1
            self._lock.release()
            ms = int((time.monotonic() - started) * 1000)
            self._log_end(request, run, started_at, ms, late=not waiting)

        run.add_done_callback(ended)
        try:
            if on_started is not None:
                await asyncio.sleep(0)  # the run's thread starts first
                on_started()
            await asyncio.wait({run}, timeout=self._config.deadline_s)
        finally:
            waiting = run.done()
        if not run.done():
            raise AssistantFailed(TEXT_TIMEOUT, "deadline")
        try:
            return run.result()
        except SandboxFailure as exc:
            raise AssistantFailed(_spoken(exc), exc.reason) from None
        except Exception as exc:
            raise AssistantFailed(TEXT_UNAVAILABLE, type(exc).__name__) from None

    def _log_end(
        self,
        request: AssistantRequest,
        run: asyncio.Task[AssistantResult],
        started: datetime,
        ms: int,
        *,
        late: bool,
    ) -> None:
        """The entry's own time is the end of the run, with the sandbox's start and the copy of
        its logs in it."""
        kind = "assistant_failed"
        what: dict[str, Any]
        if run.cancelled():
            what = {"reason": "cancelled"}
        elif (exc := run.exception()) is not None:
            what = {"reason": exc.reason if isinstance(exc, SandboxFailure) else type(exc).__name__}
        else:
            kind, what = "assistant_result", {"result": run.result().model_dump(mode="json")}
        self._log(
            request.correlation_id, kind, **what,
            started=started.isoformat(timespec="milliseconds"), ms=ms, late=late,
        )  # fmt: skip

    def _log(self, correlation_id: str, kind: str, **fields: Any) -> None:
        if self._transcript is not None:
            self._transcript.record(correlation_id, kind, **fields)


def _spoken(exc: SandboxFailure) -> str:
    if exc.reason == "agent_busy":
        return TEXT_BUSY
    return TEXT_TIMEOUT if isinstance(exc, SandboxTimeout) else TEXT_UNAVAILABLE


def _one_line(text: str) -> str:
    return " ".join(text.split())


_ACTIVE: TypeAdapter[ActiveItem] = TypeAdapter(ActiveItem)


def _active(items: Iterable[Item]) -> tuple[ActiveItem, ...]:
    """The owner's reminders and workflows, without any that break the contract."""
    out: list[ActiveItem] = []
    for item in items:
        fields: dict[str, Any] = {"id": item.id, "kind": item.kind}
        if item.fire_at is not None:
            fields |= {"fires_at": item.fire_at.isoformat(timespec="seconds"), "text": item.text}
        else:
            fields |= {"operation": item.operation, "daily_at": item.daily_at}
        try:
            out.append(_ACTIVE.validate_python(fields))
        except ValidationError:
            logger.info("%s does not fit the context, so it is left out", item.id)
    return tuple(out[:MAX_ACTIVE])


def local_time_zone(
    env: Mapping[str, str] | None = None, localtime: Path = Path("/etc/localtime")
) -> str:
    """This machine's time zone as an IANA name, such as ``America/Denver``."""
    name = (os.environ if env is None else env).get("TZ", "").removeprefix(":")
    try:
        if not name:
            name = os.readlink(localtime).partition("zoneinfo/")[2]
        ZoneInfo(name)
    except (OSError, ValueError, KeyError):  # an unknown zone is a KeyError
        name = ""
    if not name:
        raise ConfigError("cannot tell this machine's time zone; set TZ, e.g. America/Denver")
    return name


def load_driver(
    config: AssistantConfig, *, keep_logs: bool = False
) -> tuple[OpenShellDriver, Path]:
    """The driver and the directory it copies the assistant's logs to."""
    try:
        openshell = load_openshell_config(config.openshell_config, (config.agent,))
    except OpenShellConfigError as exc:
        raise ConfigError(f"assistant.openshell_config: {exc.reason}") from None
    if openshell.agents[config.agent].run_timeout_s >= config.deadline_s:
        raise ConfigError("assistant.deadline_s must be more than the sandbox's run_timeout_s")
    if importlib.util.find_spec("openshell") is None:
        raise ConfigError("the assistant needs the openshell extra: uv sync --extra openshell")
    local_time_zone()
    driver = OpenShellDriver(
        openshell, client_factory=sdk_client_factory, spec_factory=sdk_spec, keep_logs=keep_logs
    )
    return driver, openshell.log_dir
