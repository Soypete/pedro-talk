"""Fire due workflows and reminders: each at most once, each workflow re-authorized.

For every due fire the scheduler first **claims** it in the store (a unique fire
key, so a second tick or a restarted worker cannot repeat it), then:

- a **workflow** asks Kei again, as the configured identity, for its inner
  operation's tool (``read_email_summary`` or ``list_calendar_events``), with
  fixed default arguments. Removing that permit stops every workflow that uses
  it: the kill switch in TOOLS-PLAN 4. An allowed run delivers the read's text.
- a **reminder** is delivered. It is not a tool call (TOOLS-PLAN 2a), so Kei is
  not asked again; Kei allowed ``set_reminder`` at proposal and at confirm.

With an assistant, an allowed workflow sends it a fixed prompt instead. Nobody asked
for that run, so a proposal or draft in its result is discarded. It can take a minute,
so it runs in the background and does not hold up a reminder.

What is due is stored as a notice until a front end has taken it (``Worker`` sends it).
A ``NotificationSink`` gets it directly instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from haikeilabs.agentware.kei import tool_args_digest
from haikeilabs.agentware.middleware import PolicyEvaluator

from .assistant import Assistant, AssistantFailed
from .audit import AuditLog, event_entry
from .catalog import READ_EMAIL, ListCalendarEventsArgs, Proposal, ReadEmailSummaryArgs, _Args
from .config import Identity
from .handlers import SCHEDULED, FixtureHandlers
from .policy import authorize
from .speech import spoken_answer
from .store import Fire, Notice, Store, local_now

logger = logging.getLogger(__name__)

# What a scheduled run asks for. Fixed here, never taken from a model.
FIRE_ARGS: dict[str, _Args] = {
    "read_email_summary": ReadEmailSummaryArgs(since_hours=24),
    "list_calendar_events": ListCalendarEventsArgs(day="today"),
}
FIRE_PROMPTS = {
    "read_email_summary": "Summarize the email I received in the last 24 hours.",
    "list_calendar_events": "Summarize today's calendar.",
}
TEXT_RUN_FAILED = "I couldn't get it this time."


class NotificationSink(Protocol):
    def deliver(self, item_id: str, text: str) -> None: ...


class Scheduler:
    def __init__(
        self,
        store: Store,
        evaluator: PolicyEvaluator,
        handlers: FixtureHandlers,
        identity: Identity | None,
        sink: NotificationSink | None,
        audit: AuditLog,
        *,
        now: Callable[[], datetime] = local_now,
        assistant: Assistant | None = None,
        only_email: bool = False,
    ) -> None:
        """``only_email``: the assistant runs no other workflow than the email summary."""
        self._store = store
        self._evaluator = evaluator
        self._handlers = handlers
        self._identity = identity
        self._sink = sink
        self._audit = audit
        self._now = now
        self._assistant = assistant
        self._only_email = only_email
        self._runs: set[asyncio.Task[None]] = set()

    async def tick(self) -> list[tuple[str, str]]:
        """Handle every due fire once. Returns ``(fire key, outcome)`` pairs; an assistant's
        run is ``started`` and ends later."""
        done: list[tuple[str, str]] = []
        for fire in self._store.due(self._now()):
            correlation_id = uuid.uuid4().hex[:16]
            notice = None
            if fire.item.kind == "reminder" and self._sink is None:
                notice = _notice(fire, correlation_id, fire.item.text or "")
            if not self._store.claim_fire(fire, notice):
                continue  # another tick or process got it first
            if fire.item.kind == "workflow" and self._assistant_for(fire.item.operation):
                run = asyncio.create_task(self._finish(fire, correlation_id))
                self._runs.add(run)
                run.add_done_callback(self._runs.discard)
                outcome = "started"
            else:
                outcome = await self._fire(fire, correlation_id)
                self._store.finish_fire(fire, outcome)
            done.append((fire.key, outcome))
        return done

    def _assistant_for(self, operation: str | None) -> Assistant | None:
        return None if self._only_email and operation != READ_EMAIL else self._assistant

    async def join(self) -> None:
        """Wait for the runs that ``tick`` started."""
        await asyncio.gather(*self._runs)

    async def aclose(self) -> None:
        for run in list(self._runs):
            run.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run

    async def _finish(self, fire: Fire, correlation_id: str) -> None:
        try:
            outcome = await self._fire(fire, correlation_id)
        except Exception:
            logger.exception("scheduled run %s failed", fire.key)
            outcome = "failed"
        self._store.finish_fire(fire, outcome)

    async def _fire(self, fire: Fire, correlation_id: str) -> str:
        item = fire.item
        session = f"fire-{fire.key}"[:64]
        subject = self._identity.user_id if self._identity else ""

        def record(
            operation: str | None, digest: str | None, decision: str, reason: str, rule: str,
            outcome: str, policy_ms: int | None = None,
        ) -> None:  # fmt: skip
            self._audit.record(
                event_entry(
                    session_id=session, subject=subject, operation=operation, args_digest=digest,
                    decision=decision, reason=reason, rule=rule, outcome=outcome,
                    policy_ms=policy_ms, correlation_id=correlation_id,
                )
            )  # fmt: skip

        if item.kind == "reminder":
            # Without a sink the notice is already stored, and is delivered once it is taken.
            outcome = "due"
            if self._sink is not None:
                self._sink.deliver(item.id, f"Reminder: {item.text}")
                outcome = "delivered"
            record(None, None, "not_asked", "delivery", "", outcome)
            return outcome
        operation = item.operation or ""
        args = FIRE_ARGS.get(operation)
        if args is None:
            record(operation, None, "not_asked", "unknown_operation", "", "failed")
            return "failed"
        digest = tool_args_digest(args.model_dump())
        if self._identity is None:
            record(operation, digest, "not_asked", "missing_identity", "", "denied")
            return "denied"
        t0 = time.monotonic()
        auth = await authorize(
            self._evaluator, operation, args.model_dump(), self._identity, session
        )
        ms = int((time.monotonic() - t0) * 1000)
        if not auth.allowed:
            record(operation, digest, "deny", auth.reason, auth.rule, "denied", ms)
            return "denied"
        reason, outcome = "allow", "executed"
        if (assistant := self._assistant_for(operation)) is not None:
            text, reason = await self._ask(assistant, correlation_id, operation)
            outcome = "executed" if reason == "allow" else "failed"
        else:
            try:
                text = self._handlers.run(Proposal(operation, args))
            except Exception:
                logger.exception("scheduled %s failed", operation)
                record(operation, digest, "allow", reason, auth.rule, "failed", ms)
                return "failed"
        if self._sink is not None:
            self._sink.deliver(item.id, f"{item.id}: {text}")
        else:
            said = f"Your {SCHEDULED[operation]}: {text}"
            self._store.add_notice(_notice(fire, correlation_id, said))
        record(operation, digest, "allow", reason, auth.rule, outcome, ms)
        return outcome

    async def _ask(
        self, assistant: Assistant, correlation_id: str, operation: str
    ) -> tuple[str, str]:
        """What to say, and ``allow`` or why the run failed."""
        try:
            request = assistant.request(correlation_id, FIRE_PROMPTS[operation], now=self._now())
            result = await assistant.ask(request, wait=True)
        except AssistantFailed as exc:
            return TEXT_RUN_FAILED, exc.reason
        if result.proposal is not None or result.draft is not None:
            return TEXT_RUN_FAILED, "unasked_change"
        said = spoken_answer(result.say)
        if not said:
            return TEXT_RUN_FAILED, "unspeakable"
        return said, "allow" if result.status == "ok" else f"assistant_{result.status}"


def _notice(fire: Fire, correlation_id: str, text: str) -> Notice:
    return Notice(fire.key, fire.item.id, correlation_id, fire.item.kind, text, fire.when)
