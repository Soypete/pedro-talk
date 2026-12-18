"""Workflows, reminders, pending confirmations and fires, in one owner-only SQLite file.

Restart-safe: everything the worker promised lives here. Idempotent: a create
carries a key (the pending proposal's id), and a fire carries a key
(``wf-N@date`` or ``wf-N@once``) that can be claimed exactly once.

Reminder text is personal data. It is kept here (``0600`` file, ``0700``
directory). It goes back to the owner and, as part of the list of active
reminders, to the assistant (owner decision, 2026-12-06).

A due reminder is a **notice** until a front end has taken it, so it survives a
restart and a time when none is connected.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

from pedro_protocol.ipc import ensure_private_dir

PENDING_TTL_S = 120
PENDING_ID = re.compile(r"p-[0-9a-f]{8}")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    n          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL CHECK (kind IN ('workflow', 'reminder')),
    operation  TEXT,
    daily_at   TEXT,
    fire_at    REAL,
    text       TEXT,
    status     TEXT NOT NULL CHECK (status IN ('active', 'cancelled', 'done')),
    created_at REAL NOT NULL,
    key        TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS pending (
    id         TEXT PRIMARY KEY,
    operation  TEXT NOT NULL,
    args       TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fires (
    key        TEXT PRIMARY KEY,
    item       INTEGER NOT NULL REFERENCES items (n),
    claimed_at REAL NOT NULL,
    outcome    TEXT
);
CREATE TABLE IF NOT EXISTS notices (
    key            TEXT PRIMARY KEY REFERENCES fires (key),
    item           TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('workflow', 'reminder')),
    text           TEXT NOT NULL,
    due_at         REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sends (
    key        TEXT PRIMARY KEY,
    claimed_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class Item:
    id: str
    """``wf-N``: workflows and reminders share one id space (TOOLS-PLAN 2a)."""
    kind: str
    operation: str | None
    daily_at: str | None
    fire_at: datetime | None
    text: str | None


@dataclass(frozen=True)
class Pending:
    id: str
    operation: str
    args: dict[str, Any]
    expires_at: datetime

    @property
    def held_at(self) -> datetime:
        """When the owner was asked. "In 20 minutes" counts from here, not from the yes."""
        return datetime.fromtimestamp(self.expires_at.timestamp() - PENDING_TTL_S, UTC).astimezone()


@dataclass(frozen=True)
class Fire:
    key: str
    item: Item
    when: datetime


@dataclass(frozen=True)
class Notice:
    """Something due that no front end has taken yet."""

    key: str
    """The fire's key."""
    item: str
    correlation_id: str
    kind: str
    text: str
    due_at: datetime


def local_now() -> datetime:
    """Local wall-clock time, timezone-aware."""
    return datetime.now().astimezone()


def _wf(n: int) -> str:
    return f"wf-{n}"


def _number(wf_id: str) -> int | None:
    prefix, _, digits = wf_id.partition("-")
    return int(digits) if prefix == "wf" and digits.isdigit() else None


class Store:
    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    @classmethod
    def open(cls, path: Path) -> Store:
        ensure_private_dir(path.parent)
        # O_NOFOLLOW: a planted symlink is refused, not followed.
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        db = sqlite3.connect(path, isolation_level=None, timeout=5)
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA secure_delete = ON")  # a deleted text is overwritten
        db.executescript(_SCHEMA)
        for suffix in ("-wal", "-shm"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists():
                os.chmod(sidecar, 0o600)
        return cls(db)

    def close(self) -> None:
        self._db.close()

    # Items ------------------------------------------------------------------

    def create_workflow(self, operation: str, daily_at: str, *, key: str, now: datetime) -> str:
        return self._create(
            "workflow", key, now, operation=operation, daily_at=daily_at, fire_at=None, text=None
        )

    def create_reminder(self, fire_at: datetime, text: str, *, key: str, now: datetime) -> str:
        return self._create(
            "reminder",
            key,
            now,
            operation=None,
            daily_at=None,
            fire_at=fire_at.timestamp(),
            text=text,
        )

    def _create(self, kind: str, key: str, now: datetime, **cols: Any) -> str:
        self._db.execute(
            "INSERT OR IGNORE INTO items (kind, operation, daily_at, fire_at, text, status,"
            " created_at, key) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
            (kind, cols["operation"], cols["daily_at"], cols["fire_at"], cols["text"],
             now.timestamp(), key),
        )  # fmt: skip
        (n,) = self._db.execute("SELECT n FROM items WHERE key = ?", (key,)).fetchone()
        return _wf(n)

    def cancel(self, wf_id: str) -> bool:
        n = _number(wf_id)
        if n is None:
            return False
        cur = self._db.execute(
            "UPDATE items SET status = 'cancelled' WHERE n = ? AND status = 'active'", (n,)
        )
        return cur.rowcount == 1

    def active(self) -> list[Item]:
        rows = self._db.execute(
            "SELECT n, kind, operation, daily_at, fire_at, text FROM items"
            " WHERE status = 'active' ORDER BY n"
        ).fetchall()
        return [_item(row) for row in rows]

    def get(self, wf_id: str) -> Item | None:
        n = _number(wf_id)
        row = self._db.execute(
            "SELECT n, kind, operation, daily_at, fire_at, text FROM items"
            " WHERE n = ? AND status = 'active'",
            (n,),
        ).fetchone()
        return None if row is None else _item(row)

    # Pending confirmations -------------------------------------------------------

    def add_pending(self, operation: str, args: dict[str, Any], *, now: datetime) -> Pending:
        """Hold one proposal. A new one discards any other (at most one pending)."""
        pending = Pending(
            id=f"p-{secrets.token_hex(4)}",
            operation=operation,
            args=args,
            expires_at=datetime.fromtimestamp(now.timestamp() + PENDING_TTL_S, UTC).astimezone(),
        )
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute("DELETE FROM pending")
            self._db.execute(
                "INSERT INTO pending (id, operation, args, expires_at) VALUES (?, ?, ?, ?)",
                (pending.id, operation, json.dumps(args), pending.expires_at.timestamp()),
            )
        return pending

    def get_pending(self, pending_id: str, *, now: datetime) -> Pending | None:
        """The pending proposal, unless it is missing or expired (expired is deleted)."""
        self._db.execute("DELETE FROM pending WHERE expires_at <= ?", (now.timestamp(),))
        row = self._db.execute(
            "SELECT id, operation, args, expires_at FROM pending WHERE id = ?", (pending_id,)
        ).fetchone()
        if row is None:
            return None
        return Pending(
            row[0], row[1], json.loads(row[2]), datetime.fromtimestamp(row[3], UTC).astimezone()
        )

    def delete_pending(self, pending_id: str) -> None:
        self._db.execute("DELETE FROM pending WHERE id = ?", (pending_id,))

    # Sends -------------------------------------------------------------------

    def claim_send(self, key: str, *, now: datetime) -> bool:
        """Claim a hand-off to a background agent before sending it. ``False``: already sent.

        ``key`` is the confirmation's pending id, so a retried confirm never re-sends.
        """
        cur = self._db.execute(
            "INSERT OR IGNORE INTO sends (key, claimed_at) VALUES (?, ?)", (key, now.timestamp())
        )
        return cur.rowcount == 1

    # Fires -------------------------------------------------------------------

    def due(self, now: datetime) -> list[Fire]:
        """Fires due at ``now`` (local, aware) that nobody has claimed.

        A workflow is due once per local day, at or after ``daily_at``, and never
        for a time before it was created. Missed days are not caught up.
        """
        fires: list[Fire] = []
        claimed = {k for (k,) in self._db.execute("SELECT key FROM fires")}
        rows = self._db.execute(
            "SELECT n, kind, operation, daily_at, fire_at, text, created_at FROM items"
            " WHERE status = 'active' ORDER BY n"
        ).fetchall()
        for row in rows:
            item, created = _item(row[:6]), row[6]
            if item.kind == "workflow" and item.daily_at is not None:
                hh, mm = map(int, item.daily_at.split(":"))
                when = datetime.combine(now.date(), time(hh, mm), tzinfo=now.tzinfo)
                key = f"{item.id}@{now.date().isoformat()}"
            elif item.fire_at is not None:
                when, key = item.fire_at, f"{item.id}@once"
            else:
                continue
            if when <= now and when.timestamp() > created and key not in claimed:
                fires.append(Fire(key, item, when))
        return fires

    def claim_fire(self, fire: Fire, notice: Notice | None = None) -> bool:
        """Claim a fire before acting on it. ``False``: it was already claimed.

        Claiming first makes a fire at most once: a crash after the claim loses
        that run rather than repeating it. A reminder's ``notice`` is stored in the
        same transaction, so a crash cannot lose the reminder.
        """
        n = _number(fire.item.id)
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            cur = self._db.execute(
                "INSERT OR IGNORE INTO fires (key, item, claimed_at) VALUES (?, ?, ?)",
                (fire.key, n, fire.when.timestamp()),
            )
            if cur.rowcount == 1 and fire.item.kind == "reminder":
                self._db.execute("UPDATE items SET status = 'done' WHERE n = ?", (n,))
            if cur.rowcount == 1 and notice is not None:
                self._insert_notice(notice)
        return cur.rowcount == 1

    def finish_fire(self, fire: Fire, outcome: str) -> None:
        self._db.execute("UPDATE fires SET outcome = ? WHERE key = ?", (outcome, fire.key))

    # Notices -----------------------------------------------------------------

    def add_notice(self, notice: Notice) -> None:
        """A workflow's result. It replaces an older one that nobody has taken."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute("DELETE FROM notices WHERE item = ?", (notice.item,))
            self._insert_notice(notice)

    def _insert_notice(self, n: Notice) -> None:
        self._db.execute(
            "INSERT INTO notices (key, item, correlation_id, kind, text, due_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (n.key, n.item, n.correlation_id, n.kind, n.text, n.due_at.timestamp()),
        )

    def notices(self) -> list[Notice]:
        """What no front end has taken yet, oldest first."""
        rows = self._db.execute(
            "SELECT key, item, correlation_id, kind, text, due_at FROM notices ORDER BY due_at, key"
        ).fetchall()
        return [
            Notice(key, item, cid, kind, text, datetime.fromtimestamp(due).astimezone())
            for key, item, cid, kind, text, due in rows
        ]

    def notice_taken(self, key: str) -> None:
        self._db.execute("DELETE FROM notices WHERE key = ?", (key,))


def _item(row: tuple[Any, ...]) -> Item:
    n, kind, operation, daily_at, fire_at, text = row
    when = None if fire_at is None else datetime.fromtimestamp(fire_at).astimezone()
    return Item(_wf(n), kind, operation, daily_at, when, text)
