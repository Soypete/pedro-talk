"""Shared fixtures."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from .helpers import short_dir


@pytest.fixture(autouse=True)
def home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A throwaway home: the example configs name files in the owner's ``~/.pedro-realtime``."""
    d = short_dir()
    (d / ".pedro-realtime").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(d))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def root() -> Iterator[Path]:
    """A short private directory: Unix socket paths are limited to 104 bytes."""
    d = short_dir()
    yield d
    shutil.rmtree(d, ignore_errors=True)
