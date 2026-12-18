"""The voice process takes the bridge's place on the worker's two sockets.

Protocol v3 on the same owner-only sockets as Steps 03 to 08:

* it **binds** ``utterance_socket`` and writes one ``UserUtterance`` line per
  request, as the bridge did;
* it **connects** to ``result_socket`` and reads ``AgentResult``,
  ``Notification``, ``RequestTaken`` and ``RequestHandedOver`` lines.

Only text crosses these sockets, and only the worker talks to the brain.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from typing import Protocol

from pedro_protocol import (
    MAX_LINE_BYTES,
    DecodeError,
    UserUtterance,
    WorkerEvent,
    decode_line,
    encode_line,
)
from pedro_protocol.ipc import LineWriter, OwnerSocket, check_owner_socket
from pedro_worker.config import WorkerConfig

logger = logging.getLogger(__name__)


class WorkerLink(Protocol):
    async def send(self, utterance: UserUtterance) -> bool:
        """``False`` when no worker is reading: the request went nowhere."""
        ...

    def events(self) -> AsyncIterator[WorkerEvent]: ...


class SocketLink:
    def __init__(self, worker: WorkerConfig) -> None:
        self._worker = worker
        self._writer: LineWriter | None = None
        self.lines_rejected = 0
        self.on_lost: Callable[[], None] | None = None
        """Called when the result connection ends: what the worker was doing will not arrive."""

    async def start(self) -> None:
        self._writer = LineWriter(OwnerSocket.bind(self._worker.utterance_socket))
        await self._writer.start()

    async def close(self) -> None:
        if self._writer is not None:
            await self._writer.close()

    async def send(self, utterance: UserUtterance) -> bool:
        assert self._writer is not None, "start() first"
        before = self._writer.counters.sent
        await self._writer.write(encode_line(utterance))
        return self._writer.counters.sent > before

    async def events(self) -> AsyncIterator[WorkerEvent]:
        path = self._worker.result_socket
        while True:
            try:
                check_owner_socket(path)
                reader, writer = await asyncio.open_unix_connection(path, limit=MAX_LINE_BYTES)
            except OSError as exc:
                logger.info("worker result socket not ready (%s); retrying", type(exc).__name__)
                await asyncio.sleep(self._worker.reconnect_delay_s)
                continue
            try:
                while line := await reader.readline():
                    try:
                        event = decode_line(line)
                    except DecodeError:
                        self.lines_rejected += 1
                        continue
                    if isinstance(event, WorkerEvent):
                        yield event
                    else:
                        self.lines_rejected += 1
            except (ValueError, OSError):
                self.lines_rejected += 1
            finally:
                if self.on_lost is not None:
                    self.on_lost()
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
            await asyncio.sleep(self._worker.reconnect_delay_s)
