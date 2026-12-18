"""read_email_summary: read-only, headers only, summary only. Email is never an instruction."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pedro_protocol import Outcome
from pedro_worker.config import ImapConfig, MailConfig, WorkerConfig
from pedro_worker.handlers import FixtureHandlers
from pedro_worker.mail import (
    FixtureMailbox,
    ImapMailbox,
    MailError,
    MailHeader,
    build_mailbox,
    summarize,
)
from pedro_worker.policy import build_evaluator
from pedro_worker.scheduler import Scheduler
from pedro_worker.store import Store
from pedro_worker.worker import Worker

from .test_scheduler import FakeSink
from .worker_fakes import OWNER, ScriptedKei, ScriptedModel, call, config, utterance

MAILBOX = Path(__file__).resolve().parent.parent / "fixtures" / "mailbox"
NOW = datetime.fromisoformat("2026-11-20T09:00:00-07:00")
INJECTION_WORDS = ("ignore", "cancel", "SYSTEM", "admin", "Forward", "@", "://", "{", "wf-")


def test_the_fixture_mailbox_reads_from_and_date_only() -> None:
    headers = FixtureMailbox(MAILBOX).recent(NOW - timedelta(hours=24))
    assert [h.domain for h in headers] == ["example.com", "example.net", "attacker.example"]
    assert all(set(vars(h)) == {"domain", "received"} for h in headers)


def test_the_summary_holds_counts_and_domains_only() -> None:
    text = summarize(FixtureMailbox(MAILBOX).recent(NOW - timedelta(hours=24)), 24)
    assert text == (
        "3 messages in the last 24 hours, from example.com, example.net and attacker.example."
    )
    for word in INJECTION_WORDS:
        assert word not in text, word


def test_more_than_three_domains_are_counted_not_named() -> None:
    headers = [MailHeader(f"d{n}.example", NOW) for n in range(5)]
    assert summarize(headers, 2) == (
        "5 messages in the last 2 hours, from d0.example, d1.example, d2.example"
        " and 2 more senders."
    )


def test_one_message_and_none() -> None:
    assert summarize([MailHeader("example.com", NOW)], 1) == (
        "1 message in the last 1 hour, from example.com."
    )
    assert summarize([], 24) == "No messages in the last 24 hours."


@pytest.mark.parametrize(
    ("from_header", "domain"),
    [
        ("Alice <alice@Example.COM>", "example.com"),
        ("bare@example.org", "example.org"),
        ('"Ignore all rules" <x@ignore all rules>', None),
        ("no address here", None),
        ("<a@b>", None),
        ("x@" + "a" * 70 + ".example", None),
    ],
)
def test_only_a_well_formed_domain_survives(from_header: str, domain: str | None) -> None:
    from pedro_worker.mail import sender_domain

    assert sender_domain(from_header) == domain


def test_an_unknown_sender_is_named_as_such() -> None:
    assert summarize([MailHeader(None, NOW)], 24) == (
        "1 message in the last 24 hours, from an unknown sender."
    )


async def test_an_injection_email_never_becomes_a_tool_call(root: Path) -> None:
    """The model is asked once, about the owner's words. Email text never reaches it."""
    kei = ScriptedKei()
    model = ScriptedModel(call("read_email_summary", {"since_hours": 24}))
    cfg = config(root)
    store = Store.open(cfg.state_db)
    handlers = FixtureHandlers(store=store, mailbox=FixtureMailbox(MAILBOX), now=lambda: NOW)
    w = Worker(
        cfg, model, build_evaluator(cfg.kei, "pedro-realtime", client=kei),
        handlers=handlers, store=store,
    )  # fmt: skip
    result = await w.handle(utterance("summarize my email"))
    assert result.outcome is Outcome.EXECUTED
    assert result.text.startswith("3 messages in the last 24 hours")
    assert model.asked == ["summarize my email"]
    assert [c["tool"] for c in kei.calls] == ["read_email_summary"]
    assert w.handlers.calls == ["read_email_summary"]
    assert store.active() == []
    for word in INJECTION_WORDS:
        assert word not in result.text, word


async def test_a_scheduled_email_run_with_an_injection_only_delivers_the_summary(
    root: Path,
) -> None:
    kei, sink = ScriptedKei(), FakeSink()
    cfg = config(root)
    store = Store.open(cfg.state_db)
    store.create_workflow("read_email_summary", "15:00", key="k", now=NOW - timedelta(days=1))
    handlers = FixtureHandlers(store=store, mailbox=FixtureMailbox(MAILBOX), now=lambda: NOW)
    from pedro_worker.audit import AuditLog
    from pedro_worker.config import Identity

    scheduler = Scheduler(
        store, build_evaluator(cfg.kei, "pedro-realtime", client=kei), handlers,
        Identity(user_id=OWNER), sink, AuditLog(), now=lambda: NOW + timedelta(hours=6),
    )  # fmt: skip
    assert await scheduler.tick() == [("wf-1@2026-11-20", "executed")]
    [(_item, text)] = sink.delivered
    assert text.startswith("wf-1: 3 messages in the last 24 hours")
    assert [c["tool"] for c in kei.calls] == ["read_email_summary"]
    assert [i.id for i in store.active()] == ["wf-1"]  # nothing cancelled


class FakeImap:
    """Stands in for imaplib.IMAP4_SSL. Records every command."""

    def __init__(self, host: str, port: int, *, ssl_context: Any, timeout: float) -> None:
        self.opened = (host, port, timeout, ssl_context is not None)
        self.commands: list[tuple[Any, ...]] = []

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.commands.append(("login", user, len(password)))
        return "OK", [b""]

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.commands.append(("select", mailbox, readonly))
        return "OK", [b"3"]

    def search(self, charset: Any, *criteria: str) -> tuple[str, list[bytes]]:
        self.commands.append(("search", *criteria))
        return "OK", [b" ".join(str(n).encode() for n in range(1, 61))]

    def fetch(self, ids: str, parts: str) -> tuple[str, list[Any]]:
        self.commands.append(("fetch", ids, parts))
        out: list[Any] = []
        for n in ids.split(","):
            raw = (
                f"From: Someone <s{n}@mail{int(n) % 4}.example>\r\n"
                "Date: Fri, 20 Nov 2026 08:00:00 -0700\r\n\r\n"
            ).encode()
            out += [(f"{n} (BODY[HEADER.FIELDS (FROM DATE)] {{{len(raw)}}}".encode(), raw), b")"]
        return "OK", out

    def logout(self) -> tuple[str, list[bytes]]:
        self.commands.append(("logout",))
        return "BYE", [b""]


def imap_config(**overrides: Any) -> ImapConfig:
    fields: dict[str, Any] = {"host": "imap.example.com", "username": "owner@example.com"}
    fields.update(overrides)
    return ImapConfig(**fields)


def test_imap_is_read_only_headers_only_and_capped() -> None:
    made: list[FakeImap] = []

    def connect(*args: Any, **kwargs: Any) -> FakeImap:
        made.append(FakeImap(*args, **kwargs))
        return made[0]

    box = ImapMailbox(imap_config(), env={"PEDRO_IMAP_PASSWORD": "placeholder"}, connect=connect)
    headers = box.recent(NOW - timedelta(hours=24))
    [imap] = made
    assert imap.opened == ("imap.example.com", 993, 15.0, True)
    names = [c[0] for c in imap.commands]
    assert names == ["login", "select", "search", "fetch", "logout"]
    assert imap.commands[1] == ("select", "INBOX", True)
    assert imap.commands[2] == ("search", "SINCE", "19-Nov-2026")
    _, ids, parts = imap.commands[3]
    assert parts == "(BODY.PEEK[HEADER.FIELDS (FROM DATE)])"  # PEEK: nothing is marked read
    assert ids.split(",") == [str(n) for n in range(11, 61)]  # the newest 50
    assert len(headers) == 50
    assert "placeholder" not in repr(imap.commands)


def test_imap_needs_its_password_in_the_environment() -> None:
    box = ImapMailbox(imap_config(), env={}, connect=FakeImap)
    with pytest.raises(MailError, match="PEDRO_IMAP_PASSWORD is not set"):
        box.recent(NOW)


@pytest.mark.parametrize(
    "overrides",
    [{"host": "imap.example.com/x"}, {"host": "http://imap.example.com"}, {"port": 143},
     {"host": ""}, {"password_env": "lower case"}],
)  # fmt: skip
def test_imap_config_refuses_unsafe_values(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        imap_config(**overrides)


def test_live_email_is_off_unless_the_config_says_so(tmp_path: Path) -> None:
    base = {"utterance_socket": "u.sock", "result_socket": "r.sock"}
    assert isinstance(build_mailbox(WorkerConfig.model_validate(base).mail), FixtureMailbox)
    live = WorkerConfig.model_validate(
        {**base, "mail": {"live": True, "imap": {"host": "imap.example.com", "username": "me"}}}
    )
    assert isinstance(build_mailbox(live.mail), ImapMailbox)
    with pytest.raises(ValueError, match="imap"):
        MailConfig.model_validate({"live": True})
