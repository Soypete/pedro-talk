"""Fakes for the offline tests: a fake moshi-backend and a bridge on loopback."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import ssl
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path

from websockets.asyncio.server import ServerConnection, serve
from websockets.frames import Frame, Opcode
from websockets.http11 import Request
from websockets.server import ServerProtocol

from pedro_bridge import Bridge, BridgeConfig, SttFactory, Upstream
from pedro_protocol.ipc import OwnerSocket

STEP_S = 3.0


@dataclass(frozen=True)
class Close:
    code: int
    reason: str


@dataclass
class FakeUpstream:
    """Records what it receives; sends what the test puts in ``outbox``."""

    port: int = 0
    paths: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    received: asyncio.Queue[bytes | str] = field(default_factory=asyncio.Queue)
    outbox: asyncio.Queue[bytes | Close] = field(default_factory=asyncio.Queue)

    async def handle(self, conn: ServerConnection) -> None:
        assert conn.request is not None
        await self.paths.put(conn.request.path)

        async def pump_out() -> None:
            while True:
                item = await self.outbox.get()
                if isinstance(item, Close):
                    await conn.close(item.code, item.reason)
                    return
                await conn.send(item)

        sender = asyncio.create_task(pump_out())
        try:
            async for message in conn:
                await self.received.put(message)
        finally:
            sender.cancel()


@contextlib.asynccontextmanager
async def fake_upstream(tls: ssl.SSLContext | None = None) -> AsyncIterator[FakeUpstream]:
    up = FakeUpstream()
    async with serve(up.handle, "127.0.0.1", 0, ssl=tls, compression=None, max_size=None) as srv:
        up.port = next(iter(srv.sockets)).getsockname()[1]
        yield up


def short_dir() -> Path:
    """A short temporary directory: macOS limits socket paths to 104 bytes."""
    return Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp"))


@dataclass
class RunningBridge:
    bridge: Bridge
    socket_path: Path
    port: int


@contextlib.asynccontextmanager
async def running_bridge(
    upstream: Upstream,
    stt: SttFactory,
    tweak: Callable[[BridgeConfig], None] | None = None,
    listener_ssl: ssl.SSLContext | None = None,
) -> AsyncIterator[RunningBridge]:
    root = short_dir()
    socket_path = root / "run" / "bridge.sock"
    config = BridgeConfig("127.0.0.1", 0, upstream, listener_ssl=listener_ssl)
    if tweak is not None:
        tweak(config)
    bridge = Bridge(config, stt, OwnerSocket.bind(socket_path))
    await bridge.start()
    try:
        yield RunningBridge(bridge, socket_path, bridge.port)
    finally:
        await bridge.stop()
        shutil.rmtree(root, ignore_errors=True)


def plain(port: int) -> Upstream:
    return Upstream.parse(f"ws://127.0.0.1:{port}")


def audio(n: int) -> bytes:
    """A fake client audio message: kind byte 1, then a stand-in Ogg page."""
    return b"\x01OggS" + bytes([n % 256]) * 8


async def recv[T](queue: asyncio.Queue[T]) -> T:
    return await asyncio.wait_for(queue.get(), STEP_S)


async def eventually(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + STEP_S
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


@dataclass
class StrictMoshi:
    """A fake moshi-backend as strict as the real one about frames.

    moshi-backend reads the data of every frame it receives, pings included, and
    ends the session when the first byte is not a known kind (0 to 6). This fake
    does the same at the frame level, so it sees pings that a websockets server
    would answer silently. ``fatal`` names the frame that ended a session.
    """

    port: int = 0
    data_frames: int = 0
    fatal: list[str] = field(default_factory=list)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        proto = ServerProtocol(max_size=None)
        try:
            while data := await reader.read(65_536):
                proto.receive_data(data)
                for event in proto.events_received():
                    if isinstance(event, Request):
                        proto.send_response(proto.accept(event))
                    elif isinstance(event, Frame) and self._is_fatal(event):
                        return  # like Moshi: the receive loop bails and the socket drops
                for chunk in proto.data_to_send():
                    writer.write(chunk)
                await writer.drain()
                if proto.close_expected():
                    return  # the close handshake is done; the server closes TCP first
        finally:
            writer.close()

    def _is_fatal(self, frame: Frame) -> bool:
        if frame.opcode is Opcode.PING:
            # Moshi fails on most pings: the payload is 4 random bytes, so the first is
            # rarely 0 to 6. Failing on every ping keeps the test deterministic.
            self.fatal.append("ping")
            return True
        if frame.opcode not in (Opcode.BINARY, Opcode.TEXT, Opcode.CONT) or not frame.data:
            return False
        if frame.data[0] > MAX_MOSHI_KIND:
            self.fatal.append(f"kind {frame.data[0]}")
            return True
        self.data_frames += 1
        return False


MAX_MOSHI_KIND = 6


@contextlib.asynccontextmanager
async def strict_moshi() -> AsyncIterator[StrictMoshi]:
    up = StrictMoshi()
    server = await asyncio.start_server(up.handle, "127.0.0.1", 0)
    up.port = server.sockets[0].getsockname()[1]
    try:
        yield up
    finally:
        server.close()
        await server.wait_closed()
