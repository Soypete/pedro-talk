"""The owner-only socket: who may create it, and what is refused."""

from __future__ import annotations

import os
import shutil
import socket
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from pedro_protocol.ipc import OwnerSocket, SocketError, check_owner_socket

from .helpers import short_dir


@pytest.fixture
def root() -> Iterator[Path]:
    d = short_dir()
    yield d
    shutil.rmtree(d, ignore_errors=True)


def mode(p: Path) -> int:
    return stat.S_IMODE(os.lstat(p).st_mode)


def test_creates_a_0700_directory_and_a_0600_socket(root: Path) -> None:
    path = root / "run" / "bridge.sock"
    s = OwnerSocket.bind(path)
    assert mode(path.parent) == 0o700
    assert stat.S_ISSOCK(os.lstat(path).st_mode)
    assert mode(path) == 0o600
    check_owner_socket(path)
    s.close()
    assert not path.exists()


def test_refuses_a_directory_open_to_others(root: Path) -> None:
    d = root / "run"
    d.mkdir()
    d.chmod(0o755)
    with pytest.raises(SocketError, match="mode 755"):
        OwnerSocket.bind(d / "bridge.sock")


def test_refuses_a_directory_owned_by_someone_else(root: Path) -> None:
    d = root / "run"
    d.mkdir(mode=0o700)
    # Pretend to be another user rather than needing root to chown.
    with pytest.raises(SocketError, match="owned by uid"):
        OwnerSocket.bind(d / "bridge.sock", uid=os.geteuid() + 1)


def test_refuses_a_symlinked_directory(root: Path) -> None:
    real = root / "real"
    real.mkdir(mode=0o700)
    link = root / "run"
    link.symlink_to(real)
    with pytest.raises(SocketError, match="not a directory"):
        OwnerSocket.bind(link / "bridge.sock")


def test_refuses_a_regular_file_or_a_wrong_mode_socket_at_the_path(root: Path) -> None:
    d = root / "run"
    d.mkdir(mode=0o700)
    path = d / "bridge.sock"
    path.write_text("not a socket")
    with pytest.raises(SocketError, match="not a socket"):
        OwnerSocket.bind(path)
    path.unlink()
    raw = socket.socket(socket.AF_UNIX)
    raw.bind(str(path))
    path.chmod(0o666)
    with pytest.raises(SocketError, match="wrong mode"):
        OwnerSocket.bind(path)
    with pytest.raises(SocketError, match="0600 socket"):
        check_owner_socket(path)
    raw.close()


def test_replaces_a_stale_socket_but_not_a_live_one(root: Path) -> None:
    path = root / "run" / "bridge.sock"
    live = OwnerSocket.bind(path)
    with pytest.raises(SocketError, match="in use"):
        OwnerSocket.bind(path)
    live.sock.close()  # Simulate a crash: the file stays, nobody listens.
    assert path.exists()
    replaced = OwnerSocket.bind(path)
    assert mode(path) == 0o600
    replaced.close()
