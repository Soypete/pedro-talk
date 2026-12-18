"""Read-only email: headers only, summary only (Step 08).

Email is written by anyone, so every byte of it is untrusted. This module reads
the ``From`` and ``Date`` headers and nothing else: no subject, no body, no
display name. The summary it makes holds only a count, a time window and
sender **domains** that match a strict hostname pattern, so no sentence an
attacker writes can reach the spoken result. Nothing from email is ever sent to
the model: the worker asks the model once, about the owner's words, before any
tool runs.

Live IMAP (``mail.live``) uses implicit TLS on port 993 with certificate
checks, selects the mailbox read-only, searches by date, and fetches with
``BODY.PEEK`` so no message is marked read. It never stores, copies, moves,
deletes or appends.
"""

from __future__ import annotations

import contextlib
import imaplib
import os
import re
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from email.parser import BytesHeaderParser
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol

from .config import ImapConfig, MailConfig

MAX_FIXTURE_FILES = 200
MAX_MESSAGE_BYTES = 256 * 1024
MAX_HEADER_BYTES = 4 * 1024
MAX_NAMED_SENDERS = 3
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DOMAIN = re.compile(
    r"^(?=.{1,63}$)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$"
)


class MailError(RuntimeError):
    """Mail could not be read. The message is a fixed category, never server text."""


@dataclass(frozen=True)
class MailHeader:
    domain: str | None
    """The sender's domain, or ``None`` when it is not a well-formed hostname."""
    received: datetime


class Mailbox(Protocol):
    def recent(self, since: datetime) -> list[MailHeader]:
        """Messages received at or after ``since``, newest first."""
        ...


def sender_domain(from_header: str) -> str | None:
    _, address = parseaddr(from_header)
    if address.count("@") != 1:
        return None
    domain = address.rsplit("@", 1)[1].lower()
    return domain if _DOMAIN.fullmatch(domain) else None


def _header(raw: bytes) -> MailHeader | None:
    message = BytesHeaderParser().parsebytes(raw[:MAX_HEADER_BYTES])
    try:
        received = parsedate_to_datetime(str(message.get("Date", "")))
    except (TypeError, ValueError):
        return None  # an undated message is skipped, never guessed
    if received.tzinfo is None:
        received = received.astimezone()
    return MailHeader(sender_domain(str(message.get("From", ""))), received)


def _newest_first(headers: list[MailHeader], since: datetime) -> list[MailHeader]:
    kept = [h for h in headers if h.received >= since]
    return sorted(kept, key=lambda h: h.received, reverse=True)


class FixtureMailbox:
    """``.eml`` files in one directory (the offline mailbox). ``None``: an empty mailbox."""

    def __init__(self, directory: Path | None) -> None:
        self._directory = directory

    def recent(self, since: datetime) -> list[MailHeader]:
        if self._directory is None:
            return []
        try:
            paths = sorted(self._directory.glob("*.eml"))[:MAX_FIXTURE_FILES]
            raws = [p.read_bytes()[:MAX_MESSAGE_BYTES] for p in paths]
        except OSError as exc:
            raise MailError(f"fixture mailbox unreadable ({type(exc).__name__})") from exc
        return _newest_first([h for raw in raws if (h := _header(raw)) is not None], since)


class ImapMailbox:
    def __init__(
        self,
        config: ImapConfig,
        *,
        env: Mapping[str, str] | None = None,
        connect: Callable[..., Any] = imaplib.IMAP4_SSL,
    ) -> None:
        self._config = config
        self._env = os.environ if env is None else env
        self._connect = connect

    def recent(self, since: datetime) -> list[MailHeader]:
        cfg = self._config
        password = self._env.get(cfg.password_env, "")
        if not password:
            raise MailError(f"{cfg.password_env} is not set")
        try:
            imap = self._connect(
                cfg.host, cfg.port, ssl_context=ssl.create_default_context(), timeout=cfg.timeout_s
            )
        except (OSError, imaplib.IMAP4.error) as exc:
            raise MailError(f"imap connect failed ({type(exc).__name__})") from exc
        try:
            return _newest_first(self._read(imap, password, since), since)
        except (OSError, imaplib.IMAP4.error, ValueError) as exc:
            raise MailError(f"imap read failed ({type(exc).__name__})") from exc
        finally:
            with contextlib.suppress(Exception):  # logout is best effort; the read already ended
                imap.logout()

    def _read(self, imap: Any, password: str, since: datetime) -> list[MailHeader]:
        cfg = self._config
        _ok(imap.login(cfg.username, password), "login")
        _ok(imap.select(cfg.mailbox, readonly=True), "select")
        day = f"{since.day:02d}-{_MONTHS[since.month - 1]}-{since.year}"  # not locale-dependent
        data = _ok(imap.search(None, "SINCE", day), "search")
        ids = (data[0] or b"").split()[-cfg.max_messages :]
        if not ids:
            return []
        if not all(i.isdigit() for i in ids):
            raise MailError("imap search returned a malformed id")
        fetched = _ok(
            imap.fetch(",".join(i.decode() for i in ids), "(BODY.PEEK[HEADER.FIELDS (FROM DATE)])"),
            "fetch",
        )
        headers: list[MailHeader] = []
        for part in fetched:
            is_header = isinstance(part, tuple) and len(part) == 2 and isinstance(part[1], bytes)
            if is_header and (h := _header(part[1])) is not None:
                headers.append(h)
        return headers


def _ok(answer: tuple[str, list[Any]], step: str) -> list[Any]:
    status, data = answer
    if status != "OK":
        raise MailError(f"imap {step} refused")
    return data


def build_mailbox(config: MailConfig) -> Mailbox:
    if config.live and config.imap is not None:
        return ImapMailbox(config.imap)
    return FixtureMailbox(config.fixture_dir)


def summarize(headers: list[MailHeader], since_hours: int) -> str:
    """Counts and sender domains only. Never a subject, a name or a body."""
    hours = "1 hour" if since_hours == 1 else f"{since_hours} hours"
    if not headers:
        return f"No messages in the last {hours}."
    count = "1 message" if len(headers) == 1 else f"{len(headers)} messages"
    senders: list[str] = []
    for h in headers:
        name = h.domain or "an unknown sender"
        if name not in senders:
            senders.append(name)
    if len(senders) > MAX_NAMED_SENDERS:
        rest = len(senders) - MAX_NAMED_SENDERS
        named = ", ".join(senders[:MAX_NAMED_SENDERS])
        who = f"{named} and {rest} more sender{'s' if rest > 1 else ''}"
    elif len(senders) == 1:
        who = senders[0]
    else:
        who = ", ".join(senders[:-1]) + " and " + senders[-1]
    return f"{count} in the last {hours}, from {who}."
