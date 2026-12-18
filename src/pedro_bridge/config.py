"""Bridge configuration and its safety checks."""

from __future__ import annotations

import ipaddress
import ssl
from dataclasses import dataclass, field
from urllib.parse import urlsplit


class ConfigError(ValueError):
    pass


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class Upstream:
    """Where ``moshi-backend`` listens: scheme, loopback host and port only."""

    base: str
    host: str
    tls: ssl.SSLContext | None = field(default=None, repr=False)

    @classmethod
    def parse(cls, url: str, tls: ssl.SSLContext | None = None) -> Upstream:
        def bad(why: str) -> ConfigError:
            return ConfigError(f"upstream {url!r}: {why}")

        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise bad("not a URL") from exc
        if parts.scheme == "wss" and tls is None:
            raise bad("wss needs --upstream-ca")
        if parts.scheme == "ws" and tls is not None:
            raise bad("--upstream-ca given for a ws:// URL")
        if parts.scheme not in ("ws", "wss"):
            raise bad("scheme must be ws or wss")
        if "@" in parts.netloc:
            raise bad("credentials in the URL are refused")
        host = parts.hostname or ""
        if host not in LOOPBACK_HOSTS:
            raise bad("host must be localhost, 127.0.0.1 or [::1]")
        if port is None:
            raise bad("port is required")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise bad("give only scheme, host and port; the client's path and query are forwarded")
        return cls(base=f"{parts.scheme}://{parts.netloc}", host=host, tls=tls)


@dataclass
class BridgeConfig:
    listen_host: str
    listen_port: int
    upstream: Upstream | None
    """``None``: no Moshi, Pedro is the only voice (``routing.one_voice``)."""
    listener_ssl: ssl.SSLContext | None = field(default=None, repr=False)
    audio_queue: int = 64
    utterance_queue: int = 32
    segment_queue: int = 4
    """Phrases waiting for transcription, per session. Full means drop and count."""
    max_sessions: int = 2
    max_message_bytes: int = 4 << 20
    upstream_connect_timeout_s: float = 3.0

    def validate(self) -> None:
        try:
            loopback = ipaddress.ip_address(self.listen_host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ConfigError(
                f"listen address {self.listen_host} is not loopback; "
                "this bridge only listens on 127.0.0.1 or ::1"
            )
        for name in (
            "audio_queue",
            "utterance_queue",
            "segment_queue",
            "max_sessions",
            "max_message_bytes",
        ):
            if getattr(self, name) < 1:
                raise ConfigError(f"{name} must be at least 1")
