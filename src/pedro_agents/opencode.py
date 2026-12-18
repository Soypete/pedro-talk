"""Client for the one ``opencode serve`` that hosts every Pedro background agent.

The server (OpenCode 2.3.2) is reached on loopback through a port-forward, with HTTP basic
auth ``opencode:<password>``. This module only ever calls these routes:

* ``POST /api/session``                                        create a session for one agent
* ``POST /api/session/{id}/prompt``                            hand it the task
* ``GET  /api/session/{id}/message``                           read the turn (newest first)
* ``GET  /api/session/{id}/permission``                        pending permission requests
* ``POST /api/session/{id}/permission/{requestID}/reply``      always ``reject``
* ``POST /api/session/{id}/interrupt``                         best effort, only after a timeout
                                                               (reply ``{"interrupted": bool}``)

Never ``/shell``, ``/command`` or ``/fork``. The shapes below come from the server's
``/openapi.json`` and recorded bodies in ``tests/fixtures/opencode``; a turn is complete when
an ``idle`` message appears (``outcome`` ``succeeded``). Everything the server returns is
untrusted: it is size-capped, schema-checked here, and anything unexpected is an error.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from pedro_agents.registry import BUILTIN_AGENTS, Registry

MAX_REQUEST_CHARS = 500
MAX_RESPONSE_BYTES = 64 * 1024
DEFAULT_DEADLINE_S = 180.0
REJECT_MESSAGE = "not permitted for this agent"
_PER_REQUEST_TIMEOUT_S = 30.0
_INTERRUPT_TIMEOUT_S = 5.0

_BASE_URL = re.compile(r"^http://127\.0\.0\.1:[0-9]{1,5}$")
_AGENT = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_SKILL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SESSION_ID = re.compile(r"^ses_[A-Za-z0-9]{1,64}$")
_PERMISSION_ID = re.compile(r"^per_[A-Za-z0-9]{1,64}$")


class AgentUnavailable(Exception):
    """The OpenCode server could not be reached."""


class AgentTimeout(Exception):
    """The task did not finish inside its wall-clock deadline."""


class AgentProtocolError(Exception):
    """The server answered, but not in a shape this client accepts."""


class InvalidRequest(ValueError):
    """The agent name, skill or request text broke a delegation limit (nothing was sent)."""


@dataclass(frozen=True)
class ServerEndpoint:
    base_url: str
    password: str = field(repr=False)

    def __post_init__(self) -> None:
        if not _BASE_URL.fullmatch(self.base_url):
            raise ValueError("base_url must be http://127.0.0.1:<port>")
        if not self.password:
            raise ValueError("password must not be empty")

    def __repr__(self) -> str:
        return f"ServerEndpoint(base_url={self.base_url!r}, password='***')"

    __str__ = __repr__


@dataclass(frozen=True)
class AgentRun:
    agent: str
    session_id: str
    text: str
    rejected_permissions: int
    elapsed_ms: int


def _check_request(agent: str, skill: str, request: str) -> None:
    if not _AGENT.fullmatch(agent) or agent in BUILTIN_AGENTS:
        raise InvalidRequest("agent name is not allowed")
    if not _SKILL.fullmatch(skill):
        raise InvalidRequest("skill name is not allowed")
    if not request or len(request) > MAX_REQUEST_CHARS:
        raise InvalidRequest(f"request must be 1-{MAX_REQUEST_CHARS} characters")
    if not request.isprintable():
        raise InvalidRequest("request must be printable text")
    if "://" in request:
        raise InvalidRequest("request must not contain a URL")


async def _call(
    client: httpx.AsyncClient,
    ep: ServerEndpoint,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None,
    timeout_s: float,
    ok: tuple[int, ...] = (200,),
) -> Any:
    """One request; returns parsed JSON (None for an empty body). Never echoes the body."""
    buf = bytearray()
    try:
        # httpx timeouts are per phase/read; asyncio.timeout is the real wall clock for the call.
        async with (
            asyncio.timeout(timeout_s),
            client.stream(
                method,
                ep.base_url + path,
                json=body,
                auth=httpx.BasicAuth("opencode", ep.password),
                timeout=httpx.Timeout(timeout_s),
            ) as resp,
        ):
            if resp.status_code not in ok:
                raise AgentProtocolError(f"unexpected HTTP status {resp.status_code}")
            async for chunk in resp.aiter_bytes():
                buf += chunk
                if len(buf) > MAX_RESPONSE_BYTES:
                    raise AgentProtocolError("response too large")
    except TimeoutError as e:
        raise AgentTimeout("request timed out") from e
    except httpx.ConnectTimeout as e:
        raise AgentUnavailable("connect timed out") from e
    except httpx.TimeoutException as e:
        raise AgentTimeout("request timed out") from e
    except httpx.HTTPError as e:
        raise AgentUnavailable(type(e).__name__) from e
    if not buf:
        return None
    try:
        return json.loads(bytes(buf))
    except ValueError as e:
        raise AgentProtocolError("response is not JSON") from e


def _data(payload: Any) -> Any:
    if not isinstance(payload, dict) or "data" not in payload:
        raise AgentProtocolError("response has no data")
    return payload["data"]


def _session_id(payload: Any, agent: str) -> str:
    data = _data(payload)
    if not isinstance(data, dict):
        raise AgentProtocolError("session is not an object")
    sid = data.get("id")
    if not isinstance(sid, str) or not _SESSION_ID.fullmatch(sid):
        raise AgentProtocolError("session id is malformed")
    if data.get("agent") != agent:
        raise AgentProtocolError("session reports a different agent")
    return sid


def _pending_permission_ids(payload: Any) -> list[str]:
    data = _data(payload)
    if not isinstance(data, list):
        raise AgentProtocolError("permission list is not a list")
    ids: list[str] = []
    for item in data:
        pid = item.get("id") if isinstance(item, dict) else None
        if not isinstance(pid, str) or not _PERMISSION_ID.fullmatch(pid):
            raise AgentProtocolError("permission request is malformed")
        ids.append(pid)
    return ids


def _created(msg: dict[str, Any]) -> float:
    t = msg.get("time")
    c = t.get("created") if isinstance(t, dict) else None
    if isinstance(c, bool) or not isinstance(c, int | float):
        raise AgentProtocolError("message has no timestamp")
    return float(c)


def _final_text(msg: dict[str, Any]) -> str:
    if msg.get("finish") != "stop":
        raise AgentProtocolError("assistant turn did not finish cleanly")
    content = msg.get("content")
    if not isinstance(content, list):
        raise AgentProtocolError("assistant content is not a list")
    texts: list[str] = []
    for part in content:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            text = part.get("text")
            if not isinstance(text, str):
                raise AgentProtocolError("text part has no text")
            texts.append(text)
        elif kind not in ("reasoning", "tool"):
            raise AgentProtocolError("unknown assistant content part")
    return "\n".join(texts)


def _turn_result(payload: Any) -> str | None:
    """None while the turn is still running; the final assistant text once it is idle."""
    data = _data(payload)
    if not isinstance(data, list):
        raise AgentProtocolError("message list is not a list")
    idle: dict[str, Any] | None = None
    assistants: list[dict[str, Any]] = []
    for msg in data:
        kind = msg.get("type") if isinstance(msg, dict) else None
        if not isinstance(kind, str):
            raise AgentProtocolError("message has no type")
        if kind == "idle":
            idle = msg
        elif kind == "assistant":
            assistants.append(msg)
    if idle is None:
        return None
    if idle.get("outcome") != "succeeded":
        raise AgentProtocolError("agent turn did not succeed")
    if not assistants:
        raise AgentProtocolError("turn finished without an assistant message")
    return _final_text(max(assistants, key=_created))


async def _interrupt(client: httpx.AsyncClient, ep: ServerEndpoint, base: str) -> None:
    """Best effort: ask the server to stop a timed-out turn. Never raises."""
    with contextlib.suppress(Exception):  # the caller is already raising AgentTimeout
        await _call(
            client,
            ep,
            "POST",
            f"{base}/interrupt",
            body=None,
            timeout_s=_INTERRUPT_TIMEOUT_S,
            ok=(200, 204),
        )


async def run_task(
    ep: ServerEndpoint,
    agent: str,
    skill: str,
    request: str,
    *,
    client: httpx.AsyncClient,
    deadline_s: float = DEFAULT_DEADLINE_S,
    poll_s: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> AgentRun:
    """Run ``request`` on one OpenCode ``agent`` with its ``skill``; reject every permission ask."""
    _check_request(agent, skill, request)
    start = clock()

    def remaining() -> float:
        left = deadline_s - (clock() - start)
        if left <= 0:
            raise AgentTimeout("deadline reached")
        return min(left, _PER_REQUEST_TIMEOUT_S)

    created = await _call(
        client,
        ep,
        "POST",
        "/api/session",
        body={"title": f"pedro:{agent}", "agent": agent},
        timeout_s=remaining(),
    )
    sid = _session_id(created, agent)
    base = f"/api/session/{sid}"
    try:
        await _call(
            client,
            ep,
            "POST",
            f"{base}/prompt",
            body={"text": request, "skills": [skill]},
            timeout_s=remaining(),
        )

        rejected: set[str] = set()
        while True:
            pending = _pending_permission_ids(
                await _call(
                    client, ep, "GET", f"{base}/permission", body=None, timeout_s=remaining()
                )
            )
            for pid in pending:
                if pid in rejected:
                    continue
                await _call(
                    client,
                    ep,
                    "POST",
                    f"{base}/permission/{pid}/reply",
                    body={"decision": "reject", "message": REJECT_MESSAGE},
                    timeout_s=remaining(),
                    ok=(200, 204),
                )
                rejected.add(pid)
            text = _turn_result(
                await _call(client, ep, "GET", f"{base}/message", body=None, timeout_s=remaining())
            )
            if text is not None:
                return AgentRun(
                    agent=agent,
                    session_id=sid,
                    text=text,
                    rejected_permissions=len(rejected),
                    elapsed_ms=int((clock() - start) * 1000),
                )
            remaining()  # raises AgentTimeout once the deadline has passed
            await sleep(poll_s)
    except AgentTimeout:
        await _interrupt(client, ep, base)
        raise


class Router:
    """Maps a registry agent name to its OpenCode agent and its registry skill."""

    def __init__(self, reg: Registry, ep: ServerEndpoint) -> None:
        self._skills = {a.name: a.skill for a in reg.agents}
        self._ep = ep

    async def route(self, agent: str, request: str, *, client: httpx.AsyncClient) -> AgentRun:
        skill = self._skills[agent]  # unknown -> KeyError, nothing is sent
        return await run_task(self._ep, agent, skill, request, client=client)
