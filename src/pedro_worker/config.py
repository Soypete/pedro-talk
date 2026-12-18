"""Worker configuration: a JSON file the owner writes. No secrets in it.

The caller identity lives here, in runtime configuration, and nowhere else.
The model never supplies it, and neither does the transcript.
``KEI_RUNTIME_TOKEN`` comes from the environment, read by Agentware.
"""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

MAX_CONFIG_BYTES = 16 * 1024


class ConfigError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Sampling(_Strict):
    """Sampling for the proposal request. Defaults: the Step 02 fixture (Qwen, no thinking)."""

    temperature: Annotated[float, Field(ge=0, le=2)] = 0.7
    top_p: Annotated[float, Field(gt=0, le=1)] = 0.8
    top_k: Annotated[int, Field(ge=1, le=1000)] = 20
    presence_penalty: Annotated[float, Field(ge=-2, le=2)] = 1.5
    seed: Annotated[int, Field(ge=0, le=2**31 - 1)] | None = None


class ModelConfig(_Strict):
    base_url: str = "http://127.0.0.1:8081"
    model: str = "qwen3.8-27b"
    timeout_s: Annotated[float, Field(gt=0, le=120)] = 30.0
    max_tokens: Annotated[int, Field(ge=16, le=1024)] = 256
    allow_remote: bool = False
    """A non-loopback server is refused unless this is true (for example a GPU box you own)."""
    thinking: bool = False
    """Ask the chat template to think. Off in production for voice latency (D4)."""
    sampling: Sampling = Sampling()

    @model_validator(mode="after")
    def _check_url(self) -> ModelConfig:
        parts = urlsplit(self.base_url)
        if parts.scheme not in ("http", "https"):
            raise ValueError("base_url scheme must be http or https")
        if "@" in parts.netloc:
            raise ValueError("credentials in base_url are refused")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("base_url is scheme://host:port only; /v1/chat/completions is added")
        host = parts.hostname or ""
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback and not self.allow_remote:
            raise ValueError("base_url is not loopback; set allow_remote to use another machine")
        return self


class RoutingConfig(_Strict):
    """How a transcript becomes a proposal (Step 14, measured by ``evals/``).

    Nothing here matches the owner's words: what is allowed is decided by the
    catalog's schemas (agent and action enums), Kei and the owner's confirmation.
    """

    ask_first: bool = False
    """Two model calls: first, with no tools offered, ask whether the request needs an
    action at all (else the model answers directly); only then offer the tools."""
    send_or_drop: bool = False
    """Moshi mode only: first ask the model what a phrase is. A job or a question is always
    answered; anything else is left to Moshi (``pedro_worker.send_or_drop``). Off: an
    answer without a tool call counts as chat, and Moshi mode does not speak it."""
    one_voice: bool = False
    """With ``send_or_drop``: Pedro is the only voice. The model also answers small talk, the
    bridge runs without Moshi, and what is not for Pedro gets silence."""
    web_to_assistant: bool = False
    """With ``send_or_drop`` and an assistant: what must be looked up now, such as the weather,
    goes to the assistant, which can search the web. Off: the model says that it can't know."""
    guardrails: bool = True
    """Agentware guardrails in the tool loop (``pedro_worker.guardrails``): a nudge for
    an unknown tool or tool-call-shaped text (it spends a step), error thresholds per
    session and tool. They correct the model; the checks above still decide."""
    max_model_errors: Annotated[int, Field(ge=1, le=20)] = 3
    """Guardrail nudges per session and tool in ``error_window_minutes``; after that
    no more nudges are sent."""
    error_window_minutes: Annotated[int, Field(ge=1, le=60)] = 5
    max_steps: Annotated[int, Field(ge=1, le=8)] = 4
    """Model steps per utterance in the tool loop (Step 14, owner limit: 4)."""
    reply_budget_s: Annotated[float, Field(gt=0, le=60)] = 10.0
    """Wall time per utterance for the whole loop (owner limit: 10 s)."""
    decision_s: Annotated[float, Field(gt=0, le=10)] = 2.0
    """``send_or_drop``: the limit for the decision alone, with its one retry. Moshi is silent
    that long. Normal is 0.14 s, and the slowest recorded one was 0.21 s."""
    decision_down_s: Annotated[float, Field(gt=0, le=10)] = 0.5
    """The same after a decision has failed, until one works again."""

    @model_validator(mode="after")
    def _one_voice_needs_the_choice(self) -> RoutingConfig:
        if self.one_voice and not self.send_or_drop:
            raise ValueError("one_voice needs send_or_drop")
        return self


class ImapConfig(_Strict):
    """Live, read-only IMAP (Step 08). Implicit TLS on 993 only; the password is
    read from the environment variable ``password_env`` when mail is read."""

    host: Annotated[str, Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9.-]+$")]
    port: Literal[993] = 993
    username: Annotated[str, Field(min_length=1, max_length=256)]
    mailbox: Annotated[str, Field(pattern=r"^[A-Za-z0-9 ._/-]{1,64}$")] = "INBOX"
    password_env: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")] = "PEDRO_IMAP_PASSWORD"  # noqa: S105 - the variable's name, not a password
    timeout_s: Annotated[float, Field(gt=0, le=60)] = 15.0
    max_messages: Annotated[int, Field(ge=1, le=200)] = 50


class MailConfig(_Strict):
    live: bool = False
    """Read the owner's mailbox over IMAP. Off: read ``fixture_dir`` (or nothing)."""
    fixture_dir: Path | None = None
    imap: ImapConfig | None = None

    @model_validator(mode="after")
    def _live_needs_imap(self) -> MailConfig:
        if self.live and self.imap is None:
            raise ValueError("mail.live needs mail.imap")
        return self

    @field_validator("fixture_dir", mode="after")
    @classmethod
    def _expand(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None


class Identity(_Strict):
    """Who the worker acts for. Injected into every Kei request; never model-provided."""

    user_id: Annotated[str, Field(min_length=1, max_length=128)]
    source: Annotated[str, Field(min_length=1, max_length=64)] = "pedro-realtime"


class KeiConfig(_Strict):
    socket_path: Path | None = None
    """The ``kei-proxy serve`` socket. Without it, every operation is denied."""

    timeout_s: Annotated[float, Field(gt=0, le=30)] = 5.0

    service_principal_name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{1,47}$")] | None = None
    """Sign in to Kei as this service principal. Without it, the session is for
    ``identity.source`` and ``identity.user_id``."""


class AgentsConfig(_Strict):
    """Background agents (Step 14). The registry names the agents ``delegate_task`` may
    reach. The OpenCode server password is read from the environment variable
    ``password_env`` when the worker starts; it is never written in this file."""

    registry_path: Path
    password_env: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")] = "PEDRO_AGENT_PASSWORD"  # noqa: S105 - the variable's name, not a password

    @field_validator("registry_path", mode="after")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return value.expanduser()


class AssistantConfig(_Strict):
    """One assistant in an OpenShell sandbox. It answers every request, instead of the worker's
    own model and tools. With ``routing.send_or_drop`` it only gets what is about email."""

    openshell_config: Path
    """The sandbox settings (``pedro_agents.openshell_config``). Its only agent is ``agent``."""
    agent: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")] = "assistant"
    drafts_dir: Path = Path("~/.pedro-realtime/drafts")
    """Where a drafted post is saved (``0600`` files in a ``0700`` directory)."""
    deadline_s: Annotated[float, Field(gt=0, le=600)] = 95.0
    """When the owner is told that it took too long. More than the sandbox's
    ``run_timeout_s`` (90) and less than the voice's ``give_up_s`` (100)."""
    requests_per_hour: Annotated[int, Field(ge=1, le=1000)] = 60
    """The worker cannot know why a front end sent something, so it limits how much."""

    @field_validator("openshell_config", "drafts_dir", mode="after")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return value.expanduser()


class DebugConfig(_Strict):
    conversation_log: bool = False
    """Save every conversation on this machine. Off: no conversation text is written to any
    log, by the worker, the voice or the assistant's sandbox."""


class WorkerConfig(_Strict):
    utterance_socket: Path
    result_socket: Path
    audit_log: Path | None = None
    state_db: Path = Path("~/.pedro-realtime/state/pedro.sqlite3")
    """The SQLite store: workflows, reminders, pending confirmations (``0600``)."""
    schedule_tick_s: Annotated[float, Field(gt=0, le=300)] = 30.0
    """How often the scheduler looks for due workflows and reminders."""
    mail: MailConfig = MailConfig()
    calendar_ics: Path | None = None
    """A local ``.ics`` file for ``list_calendar_events`` (read-only, D5). Unset: no events."""
    model: ModelConfig = ModelConfig()
    routing: RoutingConfig = RoutingConfig()
    identity: Identity | None = None
    kei: KeiConfig = KeiConfig()
    agents: AgentsConfig | None = None
    """Background agents for ``delegate_task``. Unset: the tool is not offered."""
    assistant: AssistantConfig | None = None
    """Hand every request to the assistant, or with ``routing.send_or_drop`` only email.
    Unset: the worker's own model and tools."""
    transcript_log: Path | None = None
    """Where ``debug.conversation_log`` saves: a ``0600`` JSON Lines log of each conversation
    (utterance, reasoning text, model text, tool calls, tool results), without secrets and
    for 14 days. By itself it turns nothing on.
    Reasoning is never spoken and never in the audit log (only its length and digest)."""
    debug: DebugConfig = DebugConfig()
    show_conversation: bool = True
    """Show the You and Pedro lines in the client's terminal. They are never saved."""
    queue_size: Annotated[int, Field(ge=1, le=1024)] = 8
    reconnect_delay_s: Annotated[float, Field(gt=0, le=60)] = 1.0

    @field_validator(
        "utterance_socket", "result_socket", "audit_log", "calendar_ics", "state_db", mode="after"
    )
    @classmethod
    def _expand(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None

    @model_validator(mode="after")
    def _assistant_needs(self) -> WorkerConfig:
        if self.debug.conversation_log and self.transcript_log is None:
            raise ValueError("debug.conversation_log needs transcript_log: where to save")
        if self.assistant is not None and self.agents is not None:
            raise ValueError("assistant replaces agents: set only one of them")
        if self.routing.web_to_assistant and not self.email_to_assistant:
            raise ValueError("web_to_assistant needs assistant and send_or_drop")
        return self

    @property
    def conversation_log(self) -> Path | None:
        """The file to save conversations in. ``None``: they are not saved."""
        return self.transcript_log if self.debug.conversation_log else None

    @property
    def email_to_assistant(self) -> bool:
        """Moshi mode with an assistant: the worker's model sorts as usual and hands only
        email to the assistant."""
        return self.assistant is not None and self.routing.send_or_drop

    @classmethod
    def load(cls, path: Path) -> WorkerConfig:
        raw = path.read_bytes()
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigError("config file larger than 16 KiB")
        try:
            return cls.model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ConfigError(f"invalid config: {_summary(exc)}") from exc


def _summary(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first["loc"])
        return f"{loc}: {first['msg']}" if loc else first["msg"]
    return type(exc).__name__
