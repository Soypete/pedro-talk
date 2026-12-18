"""wss on both sides, with certificates made in the test (trustme)."""

from __future__ import annotations

import asyncio
import shutil
import ssl
from collections.abc import Iterator
from pathlib import Path

import pytest
import trustme
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from pedro_bridge import UPSTREAM_UNAVAILABLE, NoStt, Upstream
from pedro_bridge.tls import TlsError, listener_context, upstream_client_context

from .helpers import STEP_S, audio, fake_upstream, recv, running_bridge, short_dir


@pytest.fixture
def certs() -> Iterator[Path]:
    d = short_dir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def write_localhost_cert(ca: trustme.CA, d: Path, name: str) -> tuple[Path, Path]:
    leaf = ca.issue_cert("localhost")
    cert, key = d / f"{name}-cert.pem", d / f"{name}-key.pem"
    cert.write_bytes(b"".join(blob.bytes() for blob in leaf.cert_chain_pems))
    key.write_bytes(leaf.private_key_pem.bytes())
    key.chmod(0o600)
    return cert, key


def server_ctx(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


async def test_wss_on_both_sides_with_a_pinned_certificate(certs: Path) -> None:
    moshi_ca, bridge_ca = trustme.CA(), trustme.CA()
    up_cert, up_key = write_localhost_cert(moshi_ca, certs, "moshi")
    ca_file = certs / "moshi-ca.pem"
    moshi_ca.cert_pem.write_to_path(str(ca_file))
    br_cert, br_key = write_localhost_cert(bridge_ca, certs, "bridge")
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    bridge_ca.configure_trust(client_ctx)

    async with (
        fake_upstream(server_ctx(up_cert, up_key)) as up,
        running_bridge(
            Upstream.parse(f"wss://localhost:{up.port}", upstream_client_context(ca_file)),
            NoStt(),
            listener_ssl=listener_context(br_cert, br_key),
        ) as t,
    ):
        client = await connect(
            f"wss://localhost:{t.port}/api/chat", ssl=client_ctx, proxy=None, compression=None
        )
        await client.send(audio(3))
        assert await recv(up.received) == audio(3)
        await up.outbox.put(audio(4))
        assert await asyncio.wait_for(client.recv(), STEP_S) == audio(4)
        await client.close()


async def test_an_unpinned_upstream_certificate_is_refused(certs: Path) -> None:
    trusted, other = trustme.CA(), trustme.CA()
    ca_file = certs / "trusted-ca.pem"
    trusted.cert_pem.write_to_path(str(ca_file))
    up_cert, up_key = write_localhost_cert(other, certs, "impostor")
    async with (
        fake_upstream(server_ctx(up_cert, up_key)) as up,
        running_bridge(
            Upstream.parse(f"wss://localhost:{up.port}", upstream_client_context(ca_file)),
            NoStt(),
        ) as t,
    ):
        client = await connect(f"ws://127.0.0.1:{t.port}/api/chat", proxy=None)
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(client.recv(), STEP_S)
        assert (client.close_code, client.close_reason) == (1011, UPSTREAM_UNAVAILABLE)
        assert up.paths.empty()


def test_a_private_key_readable_by_others_is_refused(certs: Path) -> None:
    cert, key = write_localhost_cert(trustme.CA(), certs, "bridge")
    key.chmod(0o644)
    with pytest.raises(TlsError, match="chmod 600"):
        listener_context(cert, key)
