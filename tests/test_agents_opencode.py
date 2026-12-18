"""OpenCode server client + router, against recorded OpenCode 2.3.2 bodies (offline)."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from pedro_agents.opencode import (
    AgentProtocolError,
    AgentRun,
    AgentTimeout,
    AgentUnavailable,
    InvalidRequest,
    Router,
    ServerEndpoint,
    run_task,
)
from pedro_agents.registry import load_registry

FIX = Path(__file__).parent / "fixtures" / "opencode"
REG = load_registry(Path(__file__).parent / "fixtures" / "agents.opencode.json")
PW = "s3cret-pw"
EP = ServerEndpoint("http://127.0.0.1:4100", PW)
SID = "ses_dbe224f17ffeVydj4dmXgN0VaD"
PER = "per_241de364a001Yzqm34ssOjKQEM"


def fx(name: str) -> bytes:
    return (FIX / name).read_bytes()


class Server:
    """A scripted OpenCode server: records every request, answers from fixtures."""

    def __init__(
        self,
        messages: list[bytes] | None = None,
        permissions: list[bytes] | None = None,
        session_agent: str | None = None,
    ) -> None:
        self.session_agent = session_agent  # None: echo the requested agent
        self.calls: list[tuple[str, str, bytes, str]] = []
        self.messages = messages if messages is not None else [fx("message.list.done.json")]
        self.permissions = (
            permissions if permissions is not None else [fx("permission.list.empty.json")]
        )
        self.interrupt_fails = False
        self.n_msg = 0
        self.n_perm = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.method, path, req.content, req.headers.get("authorization", "")))
        if req.method == "POST" and path == "/api/session":
            body = json.loads(fx("session.create.json"))
            body["data"]["agent"] = self.session_agent or json.loads(req.content)["agent"]
            return httpx.Response(200, json=body)
        if req.method == "POST" and path == f"/api/session/{SID}/prompt":
            return httpx.Response(200, content=fx("prompt.accepted.json"))
        if req.method == "GET" and path == f"/api/session/{SID}/permission":
            body = self.permissions[min(self.n_perm, len(self.permissions) - 1)]
            self.n_perm += 1
            return httpx.Response(200, content=body)
        if req.method == "GET" and path == f"/api/session/{SID}/message":
            body = self.messages[min(self.n_msg, len(self.messages) - 1)]
            self.n_msg += 1
            return httpx.Response(200, content=body)
        if req.method == "POST" and path == f"/api/session/{SID}/interrupt":
            if self.interrupt_fails:
                return httpx.Response(500)
            return httpx.Response(200, json={"interrupted": True})
        if req.method == "POST" and path == f"/api/session/{SID}/permission/{PER}/reply":
            return httpx.Response(204)
        return httpx.Response(404, json={"_tag": "NotFound"})

    @property
    def paths(self) -> list[str]:
        return [p for _, p, _, _ in self.calls]


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


class _RealClock:
    """Real time, so a genuinely stalled transport is bounded by the real deadline."""

    t = 0.0

    def now(self) -> float:
        return time.monotonic()

    async def sleep(self, s: float) -> None:
        await asyncio.sleep(s)


async def go(
    srv: Any,
    agent: str = "dinner",
    skill: str = "dinner",
    request: str = "plan dinner",
    ep: ServerEndpoint = EP,
    clock: Clock | None = None,
    **kw: Any,
) -> AgentRun:
    clock = clock or Clock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(srv)) as client:
        return await run_task(
            ep, agent, skill, request, client=client, clock=clock.now, sleep=clock.sleep, **kw
        )


async def test_run_task_happy_path() -> None:
    srv = Server()
    run = await go(srv)
    assert run.text == "pong"  # the final assistant text part only; reasoning excluded
    assert run.agent == "dinner"
    assert run.session_id == SID
    assert run.rejected_permissions == 0
    first = srv.calls[0]
    assert first[:2] == ("POST", "/api/session")
    assert json.loads(first[2]) == {"title": "pedro:dinner", "agent": "dinner"}
    want = "Basic " + base64.b64encode(f"opencode:{PW}".encode()).decode()
    assert all(c[3] == want for c in srv.calls)
    prompt = next(c for c in srv.calls if c[1].endswith("/prompt"))
    assert json.loads(prompt[2]) == {"text": "plan dinner", "skills": ["dinner"]}


async def test_polls_until_idle() -> None:
    running = json.dumps({"data": [], "cursor": {"previous": None, "next": None}}).encode()
    srv = Server(messages=[running, running, fx("message.list.done.json")])
    clock = Clock()
    run = await go(srv, clock=clock, poll_s=0.5)
    assert run.text == "pong"
    assert clock.sleeps == [0.5, 0.5]


async def test_router_uses_registry_skill() -> None:
    srv = Server()
    async with httpx.AsyncClient(transport=httpx.MockTransport(srv)) as client:
        run = await Router(REG, EP).route("calendar", "what is on today", client=client)
    assert json.loads(srv.calls[0][2])["agent"] == "calendar"
    prompt = next(c for c in srv.calls if c[1].endswith("/prompt"))
    assert json.loads(prompt[2])["skills"] == ["calendar"]
    assert run.text == "pong"


async def test_router_unknown_agent_never_sends() -> None:
    srv = Server()
    async with httpx.AsyncClient(transport=httpx.MockTransport(srv)) as client:
        for name in ("build", "nope", "../x", ""):
            with pytest.raises(KeyError):
                await Router(REG, EP).route(name, "hello", client=client)
    assert srv.calls == []


async def test_permission_request_is_rejected() -> None:
    srv = Server(
        messages=[fx("message.list.permission.json"), fx("message.list.done.json")],
        permissions=[
            fx("permission.list.json"),
            fx("permission.list.json"),
            fx("permission.list.empty.json"),
        ],
    )
    run = await go(srv)
    replies = [c for c in srv.calls if c[1].endswith(f"/permission/{PER}/reply")]
    assert len(replies) == 1  # the same pending request is never answered twice
    assert json.loads(replies[0][2]) == {
        "decision": "reject",
        "message": "not permitted for this agent",
    }
    assert run.rejected_permissions == 1
    assert run.text == "pong"


async def test_connect_error_is_unavailable() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    with pytest.raises(AgentUnavailable):
        await go(boom)


async def test_deadline_raises_timeout() -> None:
    running = json.dumps({"data": [], "cursor": {"previous": None, "next": None}}).encode()
    srv = Server(messages=[running])
    clock = Clock()
    with pytest.raises(AgentTimeout):
        await go(srv, clock=clock, deadline_s=5.0, poll_s=1.0)
    assert clock.t >= 5.0


async def test_read_timeout_is_timeout() -> None:
    def slow(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(AgentTimeout):
        await go(slow)


def test_refuses_non_loopback_base_url() -> None:
    for bad in (
        "http://10.0.0.5:4100",
        "https://127.0.0.1:4100",
        "http://localhost:4100",
        "http://127.0.0.1:4100/x",
        "http://127.0.0.1@evil.example:4100",
        "http://127.0.0.1",
    ):
        with pytest.raises(ValueError, match="base_url"):
            ServerEndpoint(bad, PW)


def test_endpoint_never_shows_password() -> None:
    assert PW not in repr(EP)
    assert PW not in str(EP)
    assert PW not in f"{EP!r}"
    assert "***" in repr(EP)


async def test_never_calls_shell_route() -> None:
    srv = Server(
        messages=[fx("message.list.permission.json"), fx("message.list.done.json")],
        permissions=[fx("permission.list.json"), fx("permission.list.empty.json")],
    )
    await go(srv)
    allowed = {
        ("POST", "/api/session"),
        ("POST", f"/api/session/{SID}/prompt"),
        ("GET", f"/api/session/{SID}/message"),
        ("GET", f"/api/session/{SID}/permission"),
        ("POST", f"/api/session/{SID}/permission/{PER}/reply"),
        ("POST", f"/api/session/{SID}/interrupt"),
    }
    assert {(m, p) for m, p, _, _ in srv.calls} <= allowed
    assert not any(p.endswith(("/shell", "/command", "/fork")) for p in srv.paths)


async def test_oversize_response_refused() -> None:
    big = b'{"data":[],"pad":"' + b"x" * (64 * 1024 + 10) + b'"}'
    srv = Server(messages=[big])
    with pytest.raises(AgentProtocolError, match="too large"):
        await go(srv)


@pytest.mark.parametrize(
    "bad", ["x" * 501, "", "see https://evil.example", "line\nbreak", "tab\there"]
)
async def test_bad_request_text_refused_before_any_http(bad: str) -> None:
    srv = Server()
    with pytest.raises(InvalidRequest):
        await go(srv, request=bad)
    assert srv.calls == []


async def test_request_at_limit_is_allowed() -> None:
    assert (await go(Server(), request="x" * 500)).text == "pong"


@pytest.mark.parametrize("agent", ["build", "Dinner", "../x", "a b", "d" * 33, "1d", ""])
async def test_run_task_refuses_bad_agent_name(agent: str) -> None:
    srv = Server()
    with pytest.raises(InvalidRequest):
        await go(srv, agent=agent)
    assert srv.calls == []


async def test_session_agent_mismatch_is_protocol_error() -> None:
    with pytest.raises(AgentProtocolError):
        await go(Server(session_agent="build"))


@pytest.mark.parametrize("status", [401, 404, 500, 302])
async def test_unexpected_status_is_protocol_error(status: int) -> None:
    with pytest.raises(AgentProtocolError):
        await go(lambda req: httpx.Response(status))


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"data": 1}', b'{"data":{"id":"../etc"}}'])
async def test_unparseable_session_is_protocol_error(body: bytes) -> None:
    with pytest.raises(AgentProtocolError):
        await go(lambda req: httpx.Response(200, content=body))


@pytest.mark.parametrize(
    "body",
    [
        b'{"data": {}}',
        b'{"data": [1]}',
        b'{"data": [{"type": 5}]}',
        b'{"data": [{"type":"idle","outcome":"weird"}]}',
        b'{"data": [{"type":"idle","outcome":"succeeded"}]}',  # done, but no assistant text
        b'{"data": [{"type":"idle","outcome":"failed"}]}',
    ],
)
async def test_bad_message_list_is_protocol_error(body: bytes) -> None:
    with pytest.raises(AgentProtocolError):
        await go(Server(messages=[body]))


async def test_tool_output_and_reasoning_excluded() -> None:
    msgs = {
        "data": [
            {"id": "msg_1", "type": "idle", "outcome": "succeeded", "time": {"created": 3}},
            {
                "id": "msg_2",
                "type": "assistant",
                "time": {"created": 2},
                "agent": "dinner",
                "model": {},
                "finish": "stop",
                "content": [
                    {"type": "reasoning", "text": "SECRET THOUGHTS"},
                    {"type": "text", "text": "Here is dinner."},
                    {
                        "type": "tool",
                        "id": "t",
                        "name": "shell",
                        "state": {"status": "completed"},
                        "time": {"created": 1},
                    },
                    {"type": "text", "text": "Enjoy."},
                ],
            },
            {
                "id": "msg_0",
                "type": "assistant",
                "time": {"created": 1},
                "agent": "dinner",
                "model": {},
                "finish": "tool-calls",
                "content": [{"type": "text", "text": "OLD TURN"}],
            },
        ],
        "cursor": {"previous": None, "next": None},
    }
    run = await go(Server(messages=[json.dumps(msgs).encode()]))
    assert run.text == "Here is dinner.\nEnjoy."


def _running() -> bytes:
    return json.dumps({"data": [], "cursor": {"previous": None, "next": None}}).encode()


def _interrupts(srv: Server) -> list[tuple[str, str, bytes, str]]:
    return [c for c in srv.calls if c[1].endswith("/interrupt")]


async def test_deadline_posts_interrupt() -> None:
    srv = Server(messages=[_running()])
    with pytest.raises(AgentTimeout):
        await go(srv, deadline_s=3.0, poll_s=1.0)
    assert len(_interrupts(srv)) == 1


async def test_interrupt_failure_still_raises_timeout() -> None:
    srv = Server(messages=[_running()])
    srv.interrupt_fails = True
    with pytest.raises(AgentTimeout):
        await go(srv, deadline_s=3.0, poll_s=1.0)
    assert len(_interrupts(srv)) == 1


async def test_read_timeout_after_session_posts_interrupt() -> None:
    inner = Server()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/message"):
            raise httpx.ReadTimeout("slow", request=req)
        return inner(req)

    with pytest.raises(AgentTimeout):
        await go(handler)
    assert len(_interrupts(inner)) == 1


async def test_no_interrupt_when_session_never_created() -> None:
    srv = Server()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/session":
            raise httpx.ReadTimeout("slow", request=req)
        return srv(req)

    with pytest.raises(AgentTimeout):
        await go(handler)
    assert srv.calls == []


async def test_stalled_server_is_cut_off_by_wall_clock() -> None:
    inner = Server()

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/message"):
            await asyncio.sleep(30)  # a server that never finishes answering
        return inner(req)

    t0 = time.monotonic()
    with pytest.raises(AgentTimeout):
        await go(handler, deadline_s=0.3, clock=_RealClock())  # type: ignore[arg-type]
    assert time.monotonic() - t0 < 5
    assert len(_interrupts(inner)) == 1


async def test_prompt_timeout_posts_interrupt() -> None:
    inner = Server()

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/prompt"):
            await asyncio.sleep(30)  # the prompt may have been accepted; we never saw the reply
        return inner(req)

    with pytest.raises(AgentTimeout):
        await go(handler, deadline_s=0.3, clock=_RealClock())  # type: ignore[arg-type]
    assert len(_interrupts(inner)) == 1


async def test_deadline_between_session_and_prompt_posts_interrupt() -> None:
    inner = Server()
    clock = Clock()

    def handler(req: httpx.Request) -> httpx.Response:
        resp = inner(req)
        if req.url.path == "/api/session":
            clock.t += 10  # session creation ate the whole budget
        return resp

    with pytest.raises(AgentTimeout):
        await go(handler, deadline_s=5.0, clock=clock)
    assert len(_interrupts(inner)) == 1
    assert not any(c[1].endswith("/prompt") for c in inner.calls)
