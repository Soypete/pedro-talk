"""A fake ``kei-proxy serve`` on a Unix socket, with kei-proxy 0.14.0's own rules.

The rules come from ``runtime/socket_authorize.go`` and ``runtime/tool_manifest.go`` at
``proxy-v0.14.0``, so a request the real daemon refuses is refused here too. The tool
manifest is the exception: only v4 is taken, which needs kei-proxy 0.17.0 or later. That
release still upgrades a v3 manifest; this fake refuses it, because v3 is going away.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, UnixStreamServer
from typing import Any

TOKEN = "placeholder-not-a-token"  # noqa: S105 - the fake daemon's, not a secret
PRINCIPAL = "sp-pedro-test"
SOURCE = re.compile(r"[a-z][a-z0-9_]{0,63}")
SERVICE = re.compile(r"\S{1,64}")
SESSION_FIELDS = {
    "schema", "agent_id", "service_principal_id", "service_principal_name",
    "user_id", "email", "status", "enrollment", "source", "external_id",
}  # fmt: skip
NOT_WITH_A_PRINCIPAL = {"user_id", "email", "status", "enrollment", "source", "external_id"}
AUTHORIZE_FIELDS = {
    "schema", "tool", "action", "resource", "agent_id", "connector", "span_id", "parent_span",
    "delegation_depth", "framework", "tool_args_digest", "tool_args", "tool_context",
    "mcp_manifest_hash", "on_behalf_of", "shell_command", "caller", "binding_version",
}  # fmt: skip

Answer = tuple[int, dict[str, Any]]


@dataclass
class KeiDaemon:
    permits: set[str] = field(default_factory=set)
    """Tools the principal may use."""
    denies: set[str] = field(default_factory=set)
    """Tools a policy denies. Any other tool is ``unmatched``."""
    sessions_last: bool = True
    """``False``: every session is gone by the time it is used."""
    subject_type: str = "service_principal"
    session_bodies: list[dict[str, Any]] = field(default_factory=list)
    authorize_bodies: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    live: dict[str, str] = field(default_factory=dict)

    def expire_sessions(self) -> None:
        """What 30 idle minutes do."""
        self.live.clear()

    def answer(self, method: str, path: str, body: dict[str, Any], session: str) -> Answer:
        if (method, path) == ("PUT", "/v1/session"):
            return self._session(body)
        if (method, path) == ("POST", "/v1/authorize"):
            return self._authorize(body, session)
        if (method, path) == ("POST", "/v1/tools:register"):
            return self._register(body)
        return error(404, "not_found")

    def _session(self, body: dict[str, Any]) -> Answer:
        self.session_bodies.append(body)
        if body.get("schema") != "kei.session/v2" or not body.keys() <= SESSION_FIELDS:
            return error(400, "invalid_request")
        session_id = f"ks_{len(self.session_bodies)}"
        opened = {"schema": "kei.session/v2", "session_id": session_id, "idle_ttl_seconds": 1800}
        if "service_principal_name" in body:
            if body.keys() & NOT_WITH_A_PRINCIPAL or body["service_principal_name"] != PRINCIPAL:
                return error(400, "invalid_session")
            opened["subject_type"] = self.subject_type
            subject = "principal"
        elif body.get("source") and body.get("external_id"):
            opened["status"] = "unlinked"
            subject = "unlinked"
        else:
            return error(400, "invalid_session")
        if self.sessions_last:
            self.live[session_id] = subject
        return 201, opened

    def _authorize(self, body: dict[str, Any], session: str) -> Answer:
        self.authorize_bodies.append(body)
        if body.get("schema") != "kei.authorize-request/v1" or not body.keys() <= AUTHORIZE_FIELDS:
            return error(400, "invalid_request")
        if session not in self.live:
            return decision("deny", "session_not_found")
        if self.live[session] != "principal":
            return decision("deny", "subject_unlinked")
        if body["tool"] in self.denies:
            return decision("deny", "policy_denied")
        if body["tool"] in self.permits:
            return decision("permit", "")
        return decision("unmatched", "no_matching_policy")

    def _register(self, body: dict[str, Any]) -> Answer:
        tools = body.get("tools") or []
        valid = (
            body.get("schema") == "kei.tool-manifest/v4"
            and body.keys() <= {"schema", "sync_mode", "tools"}
            and body.get("sync_mode", "replace") in {"replace", "merge"}
            and tools
        )
        if not valid or not all(
            SOURCE.fullmatch(tool["source"]) and SERVICE.fullmatch(tool["service"])
            for tool in tools
        ):
            return error(400, "invalid_manifest")
        self.tools = tools
        return 200, {"synced": len(tools)}


def error(status: int, code: str) -> Answer:
    return status, {"error": {"message": code, "type": "runtime_error", "code": code}}


def decision(answer: str, reason_code: str) -> Answer:
    return 200, {
        "schema": "kei.authorize-response/v1",
        "decision": answer,
        "reason_code": reason_code,
        "bundle_state": "ready",
    }


class _Server(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True


@contextmanager
def serving(daemon: KeiDaemon, path: Path) -> Iterator[KeiDaemon]:
    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                status, answer = error(401, "invalid_runtime_token")
            else:
                session = self.headers.get("X-Kei-Session") or ""
                status, answer = daemon.answer(self.command, self.path, json.loads(raw), session)
            out = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_PUT = do_POST = _handle

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with _Server(str(path), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield daemon
        finally:
            server.shutdown()
            thread.join()
            path.unlink()
