"""Handlers. Reads run at once; writes run only from a confirmed proposal.

The calendar reads a local ``.ics`` file; email is read-only headers (Step 08).
Workflows and reminders live in the SQLite store (Step 06). Every text here is
written by worker code. Reminder text is in the offer that the owner approves, and in
no result.
The one exception is a confirmed ``delegate_task`` (Step 14): the background
agent's answer is spoken, capped like every result.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from pedro_protocol import MAX_RESULT_TEXT_BYTES

from .calendar import Event, read_events
from .catalog import (
    CancelWorkflowArgs,
    DelegateTaskArgs,
    ListCalendarEventsArgs,
    ListWorkflowsArgs,
    Proposal,
    ReadEmailSummaryArgs,
    ScheduleWorkflowArgs,
    SetReminderArgs,
)
from .delegate import (
    TEXT_AGENT_FAILED,
    TEXT_ALREADY_SENT,
    TEXT_NOT_CONFIGURED,
    TEXT_SENDING,
    AgentSlots,
    DelegationFailed,
    Delegator,
)
from .mail import Mailbox, summarize
from .store import Item, Store, local_now

SCHEDULED = {"read_email_summary": "email summary", "list_calendar_events": "calendar"}


def describe(proposal: Proposal) -> str:
    """What a write proposal would do, from its validated arguments only. A reminder also
    needs the time it was held at: ``offer_text``."""
    args = proposal.arguments
    if isinstance(args, ScheduleWorkflowArgs):
        return (
            f"a workflow that reads your {SCHEDULED[args.operation]} every day at {args.daily_at}"
        )
    if isinstance(args, CancelWorkflowArgs):
        return f"cancelling {args.workflow_id}"
    if isinstance(args, DelegateTaskArgs):
        return _describe_hand_off(args)
    raise ValueError(f"{proposal.operation} has no description")


ACTION_PHRASES = {"draft_post": "draft a post"}
"""How a capability is spoken; any other is its name with spaces."""


def _describe_hand_off(args: DelegateTaskArgs) -> str:
    """The agent, the action and the whole request, as one question.

    A request that already starts with the action is not said twice:
    "Ask socials to draft a post about the Go meetup?". Otherwise the request
    follows in quotes: 'Ask podcast-inbox to search: "any guest emails"?'.
    """
    action = ACTION_PHRASES.get(args.action, args.action.replace("_", " "))
    # The request comes from the model: its double quotes cannot close ours.
    request = " ".join(args.request.replace('"', "'").split())
    if f"{request.lower()} ".startswith(f"{action} "):
        return f"Ask {args.agent} to {action}{request[len(action) :].rstrip(' .?!')}?"
    return f'Ask {args.agent} to {action}: "{request}"?'


def offer_text(proposal: Proposal, held_at: datetime) -> str:
    """The sentence that offers a held write, in the worker's text and in the read-back.

    A reminder has its text and its clock time: the owner approves both. ``delegate_task``
    is its own question; every other write is "I can set up ...".
    """
    args = proposal.arguments
    if isinstance(args, SetReminderArgs):
        end = "" if args.text.endswith((".", "!", "?")) else "."
        return f"Remind you {spoken_time(reminder_time(args, held_at), held_at)}: {args.text}{end}"
    description = describe(proposal)
    if isinstance(args, DelegateTaskArgs):
        return description
    return f"I can set up {description}."


def spoken_time(when: datetime, now: datetime) -> str:
    """Such as "at 3:20 pm", "tomorrow at 7 am", "on Sunday, December 13 at 3 pm"."""
    when, now = when.astimezone(), now.astimezone()  # each with its own offset
    minutes = f":{when.minute:02d}" if when.minute else ""
    clock = f"at {when.hour % 12 or 12}{minutes} {'am' if when.hour < 12 else 'pm'}"
    days = (when.date() - now.date()).days
    if days == 0:
        return clock
    if days == 1:
        return f"tomorrow {clock}"
    return f"on {when:%A}, {when:%B} {when.day} {clock}"


_SENTENCE_END = re.compile(r"[.!?](?=\s)")  # not the point in "1.5 cups"
_LIST_NUMBER = re.compile(r"\s*\d+\.")


def cap_spoken(text: str, limit: int = MAX_RESULT_TEXT_BYTES) -> str:
    """Cap ``text`` at ``limit`` UTF-8 bytes, after the last full sentence that fits.

    A list number ("2.") is not a sentence. With no sentence end, ``cut_marked``.
    """
    raw = text.encode()
    if len(raw) <= limit:
        return text
    fits = len(raw[:limit].decode(errors="ignore"))
    end = 0
    for match in _SENTENCE_END.finditer(text):
        if match.end() > fits:
            break
        if not _LIST_NUMBER.fullmatch(text, end, match.end()):
            end = match.end()
    return text[:end] if end else cut_marked(text, limit)


def cut_marked(text: str, limit: int) -> str:
    """Cap ``text`` at ``limit`` UTF-8 bytes, ending in "..." when cut: for an offer the
    owner approves, where a cut must show.

    Never splits a multibyte character: a partial one at the cut is dropped.
    """
    raw = text.encode()
    if len(raw) <= limit:
        return text
    return raw[: limit - 3].decode(errors="ignore") + "..."


def run_delegation(delegator: Delegator, args: DelegateTaskArgs) -> str:
    """Call the delegator; cap its answer. Every failure becomes ``DelegationFailed``.

    Touches no store, so it may run on a worker thread.
    """
    try:
        return cap_spoken(delegator.delegate(args.agent, args.request))
    except DelegationFailed:
        raise
    except Exception as exc:  # any Delegator: a type name for the audit, nothing more
        raise DelegationFailed(TEXT_AGENT_FAILED, type(exc).__name__) from None


def reminder_time(args: SetReminderArgs, now: datetime) -> datetime:
    """``in_minutes`` from ``now``, or the next ``at``, in the machine's time zone.

    ``astimezone()`` finds the offset that is in force at that moment. The one of ``now`` is
    an hour off after a clock change. A time that the change skips is moved an hour later.
    """
    if args.in_minutes is not None:
        return (now + timedelta(minutes=args.in_minutes)).astimezone()
    assert args.at is not None  # the model validator guarantees exactly one
    at = time.fromisoformat(args.at)
    today = now.astimezone().date()
    # ``fold=1`` is the second of two equal clock times, when the clock is set back.
    for fold in (0, 1):
        when = datetime.combine(today, at.replace(fold=fold)).astimezone()
        if when > now:
            return when
    return datetime.combine(today + timedelta(days=1), at).astimezone()


@dataclass
class FixtureHandlers:
    """Reads and confirmed writes. ``calls`` lets tests see what ran."""

    store: Store | None = None
    """Workflows and reminders. Without one, ``list_workflows`` sees nothing and writes fail."""
    calls: list[str] = field(default_factory=list)
    calendar_path: Path | None = None
    """A local ``.ics`` file (D5). Without one, the calendar is empty."""
    today: Callable[[], date] = date.today
    mailbox: Mailbox | None = None
    """Read-only mail (Step 08). Without one, the mailbox is empty."""
    now: Callable[[], datetime] = local_now
    delegator: Delegator | None = None
    """Background agents (Step 14). Without one, ``delegate_task`` is "not configured"."""
    slots: AgentSlots = field(default_factory=AgentSlots)
    """The agents already working on a confirmed hand-off; shared by one voice process."""

    def run(self, proposal: Proposal) -> str:
        """Run a read. A write raises: it must go through confirmation."""
        self.calls.append(proposal.operation)
        args = proposal.arguments
        if isinstance(args, ListWorkflowsArgs):
            return self._list_workflows()
        if isinstance(args, ListCalendarEventsArgs):
            return self._list_events(args)
        if isinstance(args, ReadEmailSummaryArgs):
            since = self.now() - timedelta(hours=args.since_hours)
            headers = [] if self.mailbox is None else self.mailbox.recent(since)
            return summarize(headers, args.since_hours)
        raise AssertionError(f"{proposal.operation} is not a read")

    def apply_write(self, proposal: Proposal, *, key: str, now: datetime) -> str:
        """Run a confirmed write. ``key`` makes a retried confirm a no-op."""
        self.calls.append(proposal.operation)
        store = self._store()
        args = proposal.arguments
        if isinstance(args, ScheduleWorkflowArgs):
            wf = store.create_workflow(args.operation, args.daily_at, key=key, now=now)
            return f"Saved as {wf}: your {SCHEDULED[args.operation]} every day at {args.daily_at}."
        if isinstance(args, SetReminderArgs):
            when = reminder_time(args, now)
            store.create_reminder(when, args.text, key=key, now=now)
            # "Tomorrow" counts from now, and ``now`` is when the change was held.
            return f"Saved. I'll remind you {spoken_time(when, self.now())}."
        if isinstance(args, CancelWorkflowArgs):
            if not store.cancel(args.workflow_id):
                return f"There is no active {args.workflow_id}."
            return f"Cancelled {args.workflow_id}."
        if isinstance(args, DelegateTaskArgs):
            return self._delegate(store, args, key=key, now=now)
        raise AssertionError(f"{proposal.operation} is not a write")

    async def apply_delegate(
        self,
        args: DelegateTaskArgs,
        *,
        key: str,
        now: datetime,
        on_sending: Callable[[str], None] | None = None,
    ) -> str:
        """A confirmed ``delegate_task`` without blocking the caller's event loop.

        The send is claimed here, on the loop thread (the store is not shared across
        threads); only the delegator runs on a worker thread. ``on_sending`` hears
        the fixed "Sending that to ..." text before the wait.
        """
        self.calls.append("delegate_task")
        with self.slots.hold(args.agent):  # busy: refused before anything is claimed or sent
            delegator = self._claim_send(self._store(), args, key=key, now=now)
            if on_sending is not None:
                on_sending(TEXT_SENDING.format(agent=args.agent))
            return await asyncio.to_thread(run_delegation, delegator, args)

    def _delegate(self, store: Store, args: DelegateTaskArgs, *, key: str, now: datetime) -> str:
        """Send once per confirmation key. Every failure raises ``DelegationFailed``."""
        return run_delegation(self._claim_send(store, args, key=key, now=now), args)

    def _claim_send(
        self, store: Store, args: DelegateTaskArgs, *, key: str, now: datetime
    ) -> Delegator:
        if self.delegator is None:
            raise DelegationFailed(TEXT_NOT_CONFIGURED, "not_configured")
        if not store.claim_send(key, now=now):
            raise DelegationFailed(TEXT_ALREADY_SENT, "already_sent")
        return self.delegator

    def _store(self) -> Store:
        if self.store is None:
            raise RuntimeError("no store configured")
        return self.store

    def _list_workflows(self) -> str:
        items = [] if self.store is None else self.store.active()
        if not items:
            return "You have no workflows or reminders."
        now = self.now()
        return f"You have {len(items)}: " + "; ".join(_spoken_item(i, now) for i in items) + "."

    def _list_events(self, args: ListCalendarEventsArgs) -> str:
        today = self.today()
        if args.day == "today":
            day, label = today, "today"
        elif args.day == "tomorrow":
            day, label = today + timedelta(days=1), "tomorrow"
        else:
            day = date.fromisoformat(args.day)
            label = f"on {day.isoformat()}"
        events = [] if self.calendar_path is None else read_events(self.calendar_path)
        found = [e for e in events if e.day == day]
        if not found:
            return f"You have no events {label}."
        shown = ", ".join(_spoken(e) for e in found[: args.limit])
        more = len(found) - args.limit
        noun = "event" if len(found) == 1 else "events"
        tail = f", and {more} more" if more > 0 else ""
        sentence = f"You have {len(found)} {noun} {label}: {shown}{tail}"
        return sentence if sentence.endswith("...") else sentence + "."


def _spoken_item(item: Item, now: datetime) -> str:
    if item.kind == "workflow" and item.operation is not None:
        return f"{item.id} {SCHEDULED.get(item.operation, item.operation)} daily at {item.daily_at}"
    when = spoken_time(item.fire_at, now) if item.fire_at is not None else "at ?"
    return f"{item.id} a reminder {when}"  # the reminder text is not spoken here


def _spoken(event: Event) -> str:
    when = "all day" if event.start is None else event.start.strftime("%H:%M")
    return f"{when} {event.summary}"
