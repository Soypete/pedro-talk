"""Configuration for the OpenShell sandbox backend: one sandbox per registry agent.

The owner writes this JSON file (``agents.openshell_config`` in the worker config). It
holds names, an image reference, file *paths* and timeouts, never a secret: the mTLS
client key stays where the OpenShell gateway wrote it, and the SDK reads it by path.
Credential providers have no names here: there is always ``kei-<agent>``, and with
``search_provider`` also ``search-<agent>``.

Validation is strict and fails closed: unknown keys, a non-``https`` gateway, a missing
or oversized file, or a registry agent without a sandbox entry (or an entry for an agent
the registry does not have) refuse the whole file with a fixed reason category. Errors
never echo file contents.
"""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from pedro_agents.registry import AgentName

MAX_CONFIG_BYTES = 16 * 1024
MAX_POLICY_BYTES = 64 * 1024
MAX_TLS_FILE_BYTES = 64 * 1024

SandboxName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
WorkspaceName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
ImageRef = Annotated[
    str,
    StringConstraints(
        pattern=(
            r"^[a-z0-9][a-z0-9._-]*(:[0-9]{1,5})?(/[a-z0-9][a-z0-9._-]*)*"
            r"(:[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?(@sha256:[0-9a-f]{64})?$"
        ),
        max_length=255,
    ),
]
"""``registry/name[:tag][@sha256:<digest>]``. Pin a digest for anything but a local stub."""
ConnectorId = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]


class OpenShellConfigError(ValueError):
    """A refused OpenShell config. ``reason`` is a fixed category, never file contents."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


def _expand(v: Path) -> Path:
    return v.expanduser()


def _regular_file(path: Path, limit: int) -> None:
    """Refuse a missing, non-regular, symlinked or oversized file (checked at load)."""
    try:
        st = path.lstat()
    except OSError:
        raise ValueError("file is missing or unreadable") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError("must be a regular file, not a symlink")
    if st.st_size == 0 or st.st_size > limit:
        raise ValueError("file is empty or too large")


class GatewayConfig(_Strict):
    """Where the OpenShell gateway listens and the mTLS client bundle *paths*."""

    endpoint: Annotated[str, Field(min_length=1, max_length=255)] = "https://localhost:17670"
    ca_path: Path
    cert_path: Path
    key_path: Path
    workspace: WorkspaceName = "default"
    rpc_timeout_s: Annotated[float, Field(gt=0, le=60)] = 30.0
    """Per-call deadline for get/create; ``exec`` uses the agent's ``run_timeout_s``."""

    @field_validator("ca_path", "cert_path", "key_path", mode="before")
    @classmethod
    def _path(cls, v: object) -> object:
        return Path(v) if isinstance(v, str) else v

    @field_validator("ca_path", "cert_path", "key_path", mode="after")
    @classmethod
    def _file(cls, v: Path) -> Path:
        v = _expand(v)
        if not v.is_absolute():
            raise ValueError("must be an absolute or ~/ path")
        _regular_file(v, MAX_TLS_FILE_BYTES)
        return v

    @field_validator("key_path", mode="after")
    @classmethod
    def _private(cls, v: Path) -> Path:
        if v.stat().st_mode & 0o077:
            raise ValueError("the client key must not be readable by group or others")
        return v

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, v: str) -> str:
        parts = urlsplit(v)
        if parts.scheme != "https":
            raise ValueError("endpoint must be https")
        if parts.username or parts.password or "@" in parts.netloc:
            raise ValueError("credentials in endpoint are refused")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("endpoint is https://host:port only")
        if not parts.hostname:
            raise ValueError("endpoint needs a host")
        try:
            port = parts.port
        except ValueError:
            raise ValueError("endpoint port is invalid") from None
        if port is None:
            raise ValueError("endpoint needs an explicit port")
        return v

    def grpc_target(self) -> str:
        """``host:port`` for the SDK (IPv6 hosts in brackets)."""
        parts = urlsplit(self.endpoint)
        host = parts.hostname or ""
        host = f"[{host}]" if ":" in host else host
        return f"{host}:{parts.port}"


def _absolute(v: Path) -> Path:
    v = _expand(v)
    if not v.is_absolute():
        raise ValueError("must be an absolute or ~/ path")
    return v


class AgentSandbox(_Strict):
    """One agent's sandbox: its name, image, policy file and timeouts."""

    sandbox: SandboxName
    image: ImageRef
    policy_path: Path
    """The sandbox policy as a ``SandboxPolicy`` protobuf message in JSON form (the
    gateway takes the message, not the CLI's authored YAML)."""
    start_timeout_s: Annotated[int, Field(ge=1, le=600)] = 240
    """How long to wait for a new or stopped sandbox to become ready."""
    run_timeout_s: Annotated[int, Field(ge=1, le=600)] = 90
    """Wall clock for one ``run-task`` exec. Pi's own deadline in the sandbox must be
    shorter, so ``run-task`` answers before the driver gives up."""
    gmail_connector_id: ConnectorId | None = None
    """The Kei connector (a UUID, not a secret) through which the agent reads the owner's real
    Gmail. Unset: the made-up mailbox in the image."""
    search_provider: bool = False
    """Also attach ``search-<agent>``, the provider with the web search key. The policy needs the
    web tool's rule too. Changing this needs a new sandbox."""
    gateway: GatewayConfig | None = None
    """Overrides the file's top-level ``gateway`` for this agent."""

    @field_validator("policy_path", mode="before")
    @classmethod
    def _path(cls, v: object) -> object:
        return Path(v) if isinstance(v, str) else v

    @field_validator("policy_path", mode="after")
    @classmethod
    def _policy(cls, v: Path) -> Path:
        v = _expand(v)
        if not v.is_absolute():
            raise ValueError("must be an absolute or ~/ path")
        _regular_file(v, MAX_POLICY_BYTES)
        return v

    def policy_bytes(self) -> bytes:
        """The policy file, re-checked and size-capped. Refused: ``OpenShellConfigError``."""
        try:
            _regular_file(self.policy_path, MAX_POLICY_BYTES)
            raw = self.policy_path.read_bytes()
        except (OSError, ValueError):
            raise OpenShellConfigError("policy_unreadable") from None
        if len(raw) > MAX_POLICY_BYTES:
            raise OpenShellConfigError("policy_unreadable")
        try:
            doc = json.loads(raw)
        except ValueError:
            raise OpenShellConfigError("policy_invalid") from None
        if not isinstance(doc, dict):
            raise OpenShellConfigError("policy_invalid")
        return raw

    def fingerprint(self, *providers: str) -> str:
        """16 hex digits over image, policy and providers: a label on the sandbox, so a
        sandbox created from other settings is noticed instead of silently reused."""
        h = hashlib.sha256()
        for part in (self.image.encode(), self.policy_bytes(), *(p.encode() for p in providers)):
            h.update(len(part).to_bytes(4, "big"))
            h.update(part)
        return h.hexdigest()[:16]


class OpenShellConfig(_Strict):
    version: Literal[1]
    log_dir: Path
    """Where each run's conversation log is copied on this machine (made ``0700``)."""
    gateway: GatewayConfig | None = None
    agents: Annotated[dict[AgentName, AgentSandbox], Field(min_length=1, max_length=8)]

    @field_validator("log_dir", mode="before")
    @classmethod
    def _log_path(cls, v: object) -> object:
        return Path(v) if isinstance(v, str) else v

    @field_validator("log_dir", mode="after")
    @classmethod
    def _log_dir(cls, v: Path) -> Path:
        return _absolute(v)

    @model_validator(mode="after")
    def _check(self) -> OpenShellConfig:
        names = [a.sandbox for a in self.agents.values()]
        if len(set(names)) != len(names):
            raise ValueError("two agents share a sandbox name")
        if any(a.gateway is None for a in self.agents.values()) and self.gateway is None:
            raise ValueError("an agent has no gateway and there is no top-level gateway")
        return self

    def gateway_for(self, agent: str) -> GatewayConfig:
        gw = self.agents[agent].gateway or self.gateway
        assert gw is not None  # checked in _check
        return gw


def load_openshell_config(path: Path, agents: tuple[str, ...]) -> OpenShellConfig:
    """Load and validate the file; its agents must be exactly the registry's ``agents``."""
    try:
        raw = path.expanduser().read_bytes()
    except FileNotFoundError:
        raise OpenShellConfigError("not_found") from None
    except OSError:
        raise OpenShellConfigError("unreadable") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise OpenShellConfigError("too_large")
    try:
        doc = json.loads(raw)
    except ValueError:
        raise OpenShellConfigError("invalid") from None
    try:
        # Python mode so strict paths can come from JSON strings (converted above).
        cfg = OpenShellConfig.model_validate(doc)
    except ValidationError:
        raise OpenShellConfigError("invalid") from None
    if set(cfg.agents) != set(agents):
        raise OpenShellConfigError("agents_mismatch")
    for sandbox in cfg.agents.values():
        sandbox.policy_bytes()  # a policy that is not a JSON object fails at start
    return cfg
