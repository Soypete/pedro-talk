"""The conversation log for debugging (``AGENTS.md`` rule 5), off unless the owner turns on
``debug.conversation_log``: what was said and done.

It holds what the audit log never does: the owner's words, what the assistant was sent
and answered, tool calls with their arguments, and what was said. The worker and the
voice process both write to it. The file is ``0600`` in a ``0700`` directory, secrets are
removed before anything is written, and entries older than 14 days are deleted.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import stat
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pedro_protocol.ipc import ensure_private_dir

from .redact import known_secrets, redact

logger = logging.getLogger(__name__)

RETENTION = timedelta(days=14)
PRUNE_EVERY = timedelta(hours=1)
SAVED = "Debug: this conversation is saved in %s"


def utc_now() -> datetime:
    return datetime.now(UTC)


class TranscriptLog:
    def __init__(self, path: Path, *, now: Callable[[], datetime] = utc_now) -> None:
        self._path = path.expanduser()
        self._now = now
        self._known = known_secrets(os.environ)
        ensure_private_dir(self._path.parent)
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.chmod(self._path, 0o600)
        self._prune()

    def record(self, correlation_id: str, kind: str, **fields: Any) -> None:
        now = self._now()
        if now - self._pruned_at >= PRUNE_EVERY:
            self._prune()
        entry = {
            "ts": now.isoformat(timespec="milliseconds"),
            "correlation_id": correlation_id,
            "kind": kind,
            **fields,
        }
        clean = redact(json.loads(json.dumps(entry, default=str)), self._known)
        with _locked(self._path) as fd:
            os.write(fd, (json.dumps(clean, ensure_ascii=False) + "\n").encode(errors="replace"))

    def _prune(self) -> None:
        self._pruned_at = self._now()
        prune_transcript(self._path, now=self._pruned_at)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[int]:
    """The open file, locked. Pruning replaces the file, so check that it is still the
    one at the path: otherwise a line from the other process would be lost."""
    while True:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if os.path.samestat(os.fstat(fd), os.lstat(path)):
                yield fd
                return
        finally:
            os.close(fd)


def prune_transcript(path: Path, *, now: datetime) -> None:
    """Delete the entries that are too old. The log is in time order, so they come first."""
    path = path.expanduser()
    try:
        with _locked(path) as fd, open(fd, "rb", closefd=False) as log:
            old = 0
            for line in log:
                if _written_at(line) > now - RETENTION:
                    break
                old += len(line)
            if old == 0:
                return
            log.seek(old)
            rest = path.with_name(f".{path.name}.partial")
            with contextlib.suppress(FileNotFoundError):
                rest.unlink()  # left by a crash
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with open(os.open(rest, flags, 0o600), "wb") as out:
                shutil.copyfileobj(log, out)
            os.replace(rest, path)
    except FileNotFoundError:
        pass  # nothing was ever saved
    except OSError as exc:  # a log that cannot be pruned must not stop the worker
        logger.warning("old conversation log entries stay (%s)", type(exc).__name__)


def _written_at(line: bytes) -> datetime:
    """When an entry was written. One that cannot be read counts as old."""
    try:
        at = datetime.fromisoformat(json.loads(line)["ts"])
        return at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    except (ValueError, KeyError, TypeError):
        return datetime.min.replace(tzinfo=UTC)


_PI_LOG = re.compile(r"\.?[a-z0-9][a-z0-9-]{0,63}(\.[0-9]{1,2})?\.(jsonl|partial)")
"""The names the OpenShell driver gives its copies. Nothing else is deleted."""


def prune_pi_logs(directory: Path, *, now: datetime) -> int:
    """Delete the assistant's own logs that were copied out over 14 days ago."""
    cutoff = (now - RETENTION).timestamp()
    deleted = 0
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return 0
        for entry in list(os.scandir(directory)):
            if not _PI_LOG.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime <= cutoff:
                os.unlink(entry.path)
                deleted += 1
    except FileNotFoundError:
        pass  # no run yet
    except OSError as exc:
        logger.warning("old assistant logs stay (%s)", type(exc).__name__)
    return deleted
