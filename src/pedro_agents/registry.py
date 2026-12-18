"""The checked-in agent registry: which skill-bound agents Pedro may delegate to.

``backend`` says how: ``herdr`` (default) prompts Pi agents with ``herdr agent prompt``
and reads ``<agents_root>/<agent>/out/<run_id>.json``; ``opencode`` is the earlier
OpenCode server client, kept for reference.

``agents.json`` is owner-written and reviewed in git. Every name that later reaches a
file path, a config key, or a command line is validated here against a closed pattern.
Errors carry a fixed reason category and never echo file contents.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

MAX_REGISTRY_BYTES = 64 * 1024

# OpenCode agents that already exist; a registry agent may not shadow one.
BUILTIN_AGENTS = frozenset(
    {"build", "plan", "general", "explore", "title", "summary", "compaction"}
)

AgentName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
SkillName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
CliName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
KeiGroup = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
MachineLabel = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
"""A saved herdr machine label (also used as the ssh host to read results)."""
AgentsRoot = Annotated[str, StringConstraints(pattern=r"^(/|~/)[A-Za-z0-9._/-]{0,200}$")]
"""Absolute or ``~/`` path; it reaches a remote shell through ``ssh cat``, so no
metacharacters, spaces or ``..`` segments."""


def check_agents_root(v: str) -> str:
    if ".." in v.split("/"):
        raise ValueError("agents_root must not contain '..'")
    return v


class RegistryError(ValueError):
    """A refused registry. ``reason`` is a fixed category, never file contents."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


Capability = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
"""One action an agent can be asked for (``delegate_task``'s ``action``)."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class AgentSpec(_Strict):
    name: AgentName
    description: Annotated[str, Field(min_length=1, max_length=200)]
    skill: SkillName
    kei_group: KeiGroup
    clis: Annotated[tuple[CliName, ...], Field(max_length=8)]
    mcp: Annotated[tuple[CliName, ...], Field(max_length=8)] = ()
    model: Annotated[str, Field(min_length=1, max_length=200)]
    confirm: bool = True
    """``True`` (default, and every shipped agent): a ``delegate_task`` to this agent is
    read back and held for the owner's yes (owner decision, 2026-12-06). ``False``: it
    is sent at once with a fixed acknowledgement.
    Only for read-only or draft-only agents (nothing posted or sent), and only on the
    herdr backend, whose spoken results are worker-written."""
    capabilities: Annotated[tuple[Capability, ...], Field(min_length=1, max_length=8)]
    """What the agent can be asked to do, e.g. ``search``, ``summarize``, ``draft_post``.
    The worker's ``delegate_task`` schema offers only these actions for this agent, so
    an unsupported action cannot be expressed; a call with any other fails validation.
    The agent's own skill and sandbox are the final limit."""

    @field_validator("capabilities")
    @classmethod
    def _unique(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(v)) != len(v):
            raise ValueError("capabilities must be unique")
        return v

    @field_validator("description", "model")
    @classmethod
    def _printable(cls, v: str) -> str:
        if not v.isprintable():
            raise ValueError("must be printable")
        return v

    @field_validator("name")
    @classmethod
    def _not_builtin(cls, v: str) -> str:
        if v in BUILTIN_AGENTS:
            raise ValueError("collides with an OpenCode built-in agent")
        return v


class Registry(_Strict):
    version: Literal[1]
    skills_repo: Annotated[
        str, StringConstraints(pattern=r"^https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
    ]
    skills_commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    agents: Annotated[tuple[AgentSpec, ...], Field(min_length=1, max_length=8)]
    local_port: Annotated[int, Field(ge=1024, le=65535)] = 4100
    backend: Literal["herdr", "opencode"] = "herdr"
    herdr_machine: MachineLabel | None = None
    """``herdr --machine`` label; ``None``: the local herdr server."""
    agents_root: AgentsRoot | None = None
    """Where each agent's worktree lives (``<root>/<agent>``). The herdr delegator
    refuses to start without it; skill fetching does not need it."""

    @field_validator("agents_root")
    @classmethod
    def _root(cls, v: str | None) -> str | None:
        return None if v is None else check_agents_root(v)

    @model_validator(mode="after")
    def _unique(self) -> Registry:
        if len({a.name for a in self.agents}) != len(self.agents):
            raise ValueError("duplicate agent name")
        if len({a.skill for a in self.agents}) != len(self.agents):
            raise ValueError("duplicate skill")
        if self.backend != "herdr" and any(not a.confirm for a in self.agents):
            raise ValueError("confirm: false needs the herdr backend")
        return self


def load_registry(path: Path) -> Registry:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise RegistryError("not_found") from None
    except OSError:
        raise RegistryError("unreadable") from None
    if len(raw) > MAX_REGISTRY_BYTES:
        raise RegistryError("invalid")
    try:
        # JSON mode: strict still accepts JSON arrays for tuple fields.
        return Registry.model_validate_json(raw)
    except ValidationError:
        raise RegistryError("invalid") from None


def agent_names(reg: Registry) -> tuple[str, ...]:
    return tuple(a.name for a in reg.agents)


def agent_descriptions(reg: Registry) -> dict[str, str]:
    """Each agent's owner-written description, for the model's ``delegate_task`` tool."""
    return {a.name: a.description for a in reg.agents}


def agent_capabilities(reg: Registry) -> dict[str, tuple[str, ...]]:
    """Each agent's ``capabilities``: the actions ``delegate_task`` may ask of it."""
    return {a.name: a.capabilities for a in reg.agents}


def unconfirmed_agents(reg: Registry) -> frozenset[str]:
    """Agents whose ``delegate_task`` runs without read-back (``confirm: false``)."""
    return frozenset(a.name for a in reg.agents if not a.confirm)
