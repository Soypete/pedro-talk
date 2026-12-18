"""Render the one OpenCode config that serves every registry agent.

Nothing is allowed unless Kei allows it for *that agent's own* group. Everything
else is denied: a headless server has nobody to answer an "ask".
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from pedro_agents.policycheck import PolicyChecker, targets
from pedro_agents.registry import BUILTIN_AGENTS, AgentSpec, Registry
from pedro_voice.brain import private_host


class RenderError(Exception):
    """Refusal to render. ``denied`` lists ``"<agent>:<target>"``; ``reason`` is fixed."""

    def __init__(self, reason: str, denied: list[str] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.denied = denied or []


def _check_model_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        raise RenderError("model_url_invalid") from None
    if parts.scheme not in ("http", "https") or not host:
        raise RenderError("model_url_invalid")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise RenderError("model_url_invalid")
    if not parts.path.rstrip("/").endswith("/v1"):
        raise RenderError("model_url_invalid")
    if not private_host(host):
        raise RenderError("model_url_not_private")


def _denied(agent: AgentSpec, checker: PolicyChecker) -> list[str]:
    return [f"{agent.name}:{t}" for t in targets(agent) if not checker.allowed(t, agent.kei_group)]


def agent_block(agent: AgentSpec, checker: PolicyChecker) -> dict[str, Any]:
    if agent.mcp:
        raise RenderError("mcp_unsupported", [f"{agent.name}:mcp:{m}" for m in agent.mcp])
    denied = _denied(agent, checker)
    if denied:
        raise RenderError("target_denied", denied)
    bash: dict[str, str] = {"*": "deny"}
    for cli in agent.clis:
        bash[cli] = "allow"
        bash[f"{cli} *"] = "allow"
    return {
        "mode": "primary",
        "description": agent.description,
        "model": f"spark/{agent.model}",
        "prompt": f"Use only the {agent.skill} skill.",
        "permission": {
            "*": "deny",
            "bash": bash,
            "skill": {"*": "deny", agent.skill: "allow"},
        },
    }


def render_config(reg: Registry, checker: PolicyChecker, *, model_base_url: str) -> dict[str, Any]:
    _check_model_url(model_base_url)
    if any(a.mcp for a in reg.agents):
        raise RenderError(
            "mcp_unsupported",
            [f"{a.name}:mcp:{m}" for a in reg.agents for m in a.mcp],
        )
    denied = [d for a in reg.agents for d in _denied(a, checker)]
    if denied:
        raise RenderError("target_denied", denied)
    agents: dict[str, Any] = {name: {"disable": True} for name in sorted(BUILTIN_AGENTS)}
    for a in reg.agents:
        agents[a.name] = agent_block(a, checker)
    models: dict[str, dict[str, Any]] = {a.model: {} for a in reg.agents}
    return {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "spark": {
                "npm": "@ai-sdk/openai-compatible",
                "options": {"baseURL": model_base_url},
                "models": models,
            }
        },
        "permission": {"*": "deny"},
        "agent": agents,
        "mcp": {},
        "autoupdate": False,
        "share": "disabled",
    }
