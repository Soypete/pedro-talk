"""Owner-only Unix sockets for event lines.

The socket's directory must be ``0700`` and owned by the running user, and
the socket itself is ``0600``. Both ends check this. The permissions keep
other local users out; they say nothing about who spoke into the microphone.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

WRITE_DEADLINE_S = 0.5
"""A reader that does not take a line within this time is dropped."""

SUN_PATH_MAX = 104
"""``sun_path`` length on macOS. Linux allows 108; we use the smaller one."""


class SocketError(OSError):
    """The socket path or its directory is not safe to use."""


def _euid(uid: int | None) -> int:
    return os.geteuid() if uid is None else uid


def ensure_private_dir(directory: Path, *, uid: int | None = None) -> None:
    """Create ``directory`` as ``0700``, or check that it already is ``0700`` and ours.

    Symlinks are refused, so the check is on the directory itself.
    """
    expected = _euid(uid)
    try:
        meta = os.lstat(directory)
    except FileNotFoundError:
        os.mkdir(directory, 0o700)
        meta = os.lstat(directory)
    if not stat.S_ISDIR(meta.st_mode):
        raise SocketError(f"{directory} is not a directory (symlinks are refused)")
    if meta.st_uid != expected:
        raise SocketError(f"{directory} is owned by uid {meta.st_uid}, expected {expected}")
    mode = stat.S_IMODE(meta.st_mode)
    if mode != 0o700:
        raise SocketError(f"{directory} has mode {mode:o}, expected 700")


def check_owner_socket(path: Path, *, uid: int | None = None) -> None:
    """Check, before connecting, that ``path`` is a ``0600`` socket of ours in a private dir."""
    expected = _euid(uid)
    _check_parent(path, uid=expected, create=False)
    meta = os.lstat(path)
    if not stat.S_ISSOCK(meta.st_mode):
        raise SocketError(f"{path} is not a socket")
    if meta.st_uid != expected or stat.S_IMODE(meta.st_mode) != 0o600:
        raise SocketError(f"{path} is not a 0600 socket owned by uid {expected}")


def _check_parent(path: Path, *, uid: int, create: bool) -> None:
    parent = path.parent
    if str(parent) in ("", "."):
        raise SocketError(f"socket path {path} has no parent directory")
    if create:
        ensure_private_dir(parent, uid=uid)
        return
    meta = os.lstat(parent)
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != uid or stat.S_IMODE(meta.st_mode) != 0o700:
        raise SocketError(f"{parent} is not a 0700 directory owned by uid {uid}")


def _clear_stale_socket(path: Path, uid: int) -> None:
    try:
        meta = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(meta.st_mode):
        raise SocketError(f"{path} exists and is not a socket")
    if meta.st_uid != uid:
        raise SocketError(f"{path} exists with the wrong owner")
    if stat.S_IMODE(meta.st_mode) != 0o600:
        raise SocketError(f"{path} exists with the wrong mode")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(path))
    except OSError:
        os.unlink(path)  # Nobody is listening: a stale socket from a crash.
        return
    finally:
        probe.close()
    raise SocketError(f"{path} is in use by another process")


class OwnerSocket:
    """A bound, listening ``0600`` Unix socket. ``close()`` removes the file."""

    def __init__(self, path: Path, sock: socket.socket) -> None:
        self.path = path
        self.sock = sock

    @classmethod
    def bind(cls, path: Path, *, uid: int | None = None) -> OwnerSocket:
        expected = _euid(uid)
        if len(os.fsencode(path)) >= SUN_PATH_MAX:
            raise SocketError(f"socket path is longer than {SUN_PATH_MAX - 1} bytes")
        _check_parent(path, uid=expected, create=True)
        _clear_stale_socket(path, expected)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            os.chmod(path, 0o600)
            meta = os.lstat(path)
            if stat.S_IMODE(meta.st_mode) != 0o600 or meta.st_uid != expected:
                raise SocketError(f"{path} is not 0600 and ours after bind")
            sock.listen(4)
            sock.setblocking(False)
        except BaseException:
            sock.close()
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            raise
        return cls(path, sock)

    def close(self) -> None:
        self.sock.close()
        with contextlib.suppress(FileNotFoundError):
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                os.unlink(self.path)


@dataclass
class WriterCounters:
    sent: int = 0
    dropped_no_listener: int = 0
    dropped_write_error: int = 0


class LineWriter:
    """Serves one reader on an :class:`OwnerSocket` and writes lines to it.

    A newer reader replaces the older one. With no reader, a line is dropped
    and counted. A reader that stalls past :data:`WRITE_DEADLINE_S` is dropped.
    """

    def __init__(self, owner_socket: OwnerSocket, counters: WriterCounters | None = None) -> None:
        self._socket = owner_socket
        self.counters = counters if counters is not None else WriterCounters()
        self._reader: asyncio.StreamWriter | None = None
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(self._on_connect, sock=self._socket.sock)

    def _on_connect(self, _reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._reader is not None:
            logger.info("reader reconnected; replacing the previous connection")
            self._reader.close()
        else:
            logger.info("reader connected")
        self._reader = writer

    async def write(self, line: bytes) -> None:
        conn = self._reader
        if conn is None or conn.is_closing():
            self.counters.dropped_no_listener += 1
            return
        try:
            conn.write(line)
            await asyncio.wait_for(conn.drain(), WRITE_DEADLINE_S)
        except (TimeoutError, OSError):
            logger.info("reader write failed; dropping the connection")
            self.counters.dropped_write_error += 1
            conn.close()
            if self._reader is conn:
                self._reader = None
            return
        self.counters.sent += 1

    async def run(self, lines: asyncio.Queue[bytes]) -> None:
        """Write every line from ``lines`` until cancelled."""
        while True:
            await self.write(await lines.get())

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.close()
        if self._server is not None:
            self._server.close()
        self._socket.close()


def offer[T](queue: asyncio.Queue[T], item: T, on_drop: Callable[[], None]) -> bool:
    """Put ``item`` without waiting. When the queue is full, call ``on_drop``."""
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        on_drop()
        return False
    return True
