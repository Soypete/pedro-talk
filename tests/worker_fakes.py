"""Scripted stand-ins for the background model and kei-proxy."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from haikeilabs.agentware.kei import KeiProxyAuthorizeError

from pedro_protocol import SttSource, UserUtterance
from pedro_worker.config import Identity, RoutingConfig, WorkerConfig
from pedro_worker.model import ModelError

OWNER = "owner-test"


def call(name: str, args: Any) -> list[dict[str, Any]]:
    """One OpenAI-style tool call, the shape llama-server returns."""
    raw = args if isinstance(args, str) else json.dumps(args)
    return [{"id": "c1", "type": "function", "function": {"name": name, "arguments": raw}}]


SCHEDULE_3PM = call("schedule_workflow", {"operation": "read_email_summary", "daily_at": "15:00"})


@dataclass
class ScriptedModel:
    """Returns an assistant message (or raises ``ModelError`` when ``fail``).

    ``answer`` is shorthand for a message whose only payload is ``tool_calls``;
    ``message`` gives the whole message (content, reasoning fields, ...).
    """

    answer: Any = None
    fail: bool = False
    message: dict[str, Any] | None = None
    asked: list[str] = field(default_factory=list)

    async def propose(self, utterance: str, session_id: str = "") -> dict[str, Any]:
        self.asked.append(utterance)
        if self.fail:
            raise ModelError("scripted failure")
        if self.message is not None:
            return self.message
        return {"role": "assistant", "content": None, "tool_calls": self.answer}


@dataclass
class ScriptedKei:
    """An Agentware ``AuthorizationClient``: answers like ``kei-proxy`` would, or raises."""

    answer: dict[str, Any] = field(default_factory=lambda: {"decision": "permit"})
    error: KeiProxyAuthorizeError | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    def authorize(
        self,
        user_id: str,
        tool: str,
        action: str,
        resource: str,
        *,
        span_id: str = "",
        invoking_subject: str = "",
        parent_span: str = "",
        delegation_depth: int = 0,
        agent_version: str = "",
        framework: str = "",
        tool_args_digest: str = "",
        resources: list[str] | None = None,
        workspace_id: str = "",
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "user_id": user_id,
                "tool": tool,
                "action": action,
                "invoking_subject": invoking_subject,
                "framework": framework,
                "tool_args_digest": tool_args_digest,
            }
        )
        if self.error is not None:
            raise self.error
        return self.answer


def config(
    root: Path, *, identity: bool = True, audit: bool = False
) -> WorkerConfig:
    return WorkerConfig(
        routing=RoutingConfig(),
        utterance_socket=root / "run" / "bridge.sock",
        result_socket=root / "run" / "results.sock",
        audit_log=root / "audit" / "worker.jsonl" if audit else None,
        state_db=root / "state" / "pedro.sqlite3",
        identity=Identity(user_id=OWNER) if identity else None,
        reconnect_delay_s=0.05,
    )


def utterance(text: str = "check my email every day at 3pm", seq: int = 1) -> UserUtterance:
    return UserUtterance("s-test-1", seq, 100, 2400, text, SttSource.FIXTURE)


def per_utterance(entries: Any) -> list[Any]:
    """The one per-utterance audit entry of each utterance (``step`` is None); the
    tool loop also writes one entry per tool call, linked by ``correlation_id``."""
    return [e for e in entries if getattr(e, "step", None) is None]
