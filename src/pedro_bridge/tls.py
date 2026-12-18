"""TLS contexts. The upstream is trusted by exactly one pinned certificate."""

from __future__ import annotations

import os
import ssl
import stat
from pathlib import Path


class TlsError(ValueError):
    pass


def upstream_client_context(ca_pem: Path) -> ssl.SSLContext:
    """Trust only ``ca_pem`` (Moshi's self-signed ``cert.pem``). No system roots."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_verify_locations(cafile=str(ca_pem))
    except (OSError, ssl.SSLError) as exc:
        raise TlsError(f"{ca_pem}: cannot load certificate ({type(exc).__name__})") from exc
    return ctx


def listener_context(cert_pem: Path, key_pem: Path) -> ssl.SSLContext:
    """Serve TLS to the client. The private key must not be readable by others."""
    try:
        mode = stat.S_IMODE(os.stat(key_pem).st_mode)
    except OSError as exc:
        raise TlsError(f"{key_pem}: {exc.strerror}") from exc
    if mode & 0o077:
        raise TlsError(f"{key_pem} is readable by group or others; run chmod 600 on it")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))
    except (OSError, ssl.SSLError) as exc:
        raise TlsError(f"cannot load {cert_pem} and its key ({type(exc).__name__})") from exc
    return ctx
