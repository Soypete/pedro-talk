"""``pedro-worker confirm <id>``: the owner's out-of-band confirmation (TOOLS-PLAN D1).

A spoken "yes" is untrusted audio, so a write is confirmed from a terminal. The
confirm command opens the same owner-only store (``0600`` file in a ``0700``
directory) and, for the pending proposal:

1. refuses it if it is missing or expired (nothing else happens);
2. re-validates the stored arguments against the closed catalog;
3. asks Kei again, as the configured identity -- except for ``delegate_task``: the
   worker does not ask Kei about hand-offs; the Pi agents are the governed side;
4. runs the write with the pending id as its idempotency key;
5. deletes the pending proposal and records one audit entry.

A ``delegate_task`` that fails (agent down, timeout, unreadable answer, not
configured) is deleted too, and audited with outcome ``error`` and an exception
type name: a hand-off is at most once.

A denied or invalid proposal is deleted too: confirming it again finds nothing.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from haikeilabs.agentware.kei import tool_args_digest
from haikeilabs.agentware.middleware import PolicyEvaluator
from haikeilabs.agentware.middleware.guardrails import StepNotAllowedError

from pedro_protocol import Outcome

from .audit import AuditLog, event_entry
from .catalog import (
    CREATE_OPERATIONS,
    DELEGATE_TASK,
    Capabilities,
    DelegateTaskArgs,
    ProposalError,
    validate_arguments,
)
from .config import WorkerConfig
from .delegate import DelegationFailed
from .guardrails import (
    STEP_CONFIRMED,
    STEP_HANDOFF_CHECKED,
    STEP_READ_BACK,
    step_enforcer,
)
from .handlers import FixtureHandlers
from .policy import authorize
from .ratelimit import MAX_ACTIVE_ITEMS
from .store import Store, local_now

TEXT_NO_PENDING = (
    "There is no pending request with that id; it may have expired. Nothing was changed."
)
TEXT_NOT_CONFIGURED = "I haven't been set up with an owner yet, so nothing was changed."
TEXT_CONFIRM_DENIED = "I'm no longer allowed to do that, so nothing was changed."
TEXT_CONFIRM_INVALID = "That request is no longer valid, so nothing was changed."
TEXT_CONFIRM_LIMIT = "You already have the maximum number of workflows and reminders."
TEXT_CONFIRM_FAILED = "That didn't work, and nothing was changed."


@dataclass(frozen=True)
class ConfirmResult:
    outcome: Outcome
    text: str


class Confirmer:
    def __init__(
        self,
        config: WorkerConfig,
        store: Store,
        evaluator: PolicyEvaluator,
        handlers: FixtureHandlers,
        audit: AuditLog,
        *,
        now: Callable[[], datetime] = local_now,
        agents: tuple[str, ...] = (),
        capabilities: Capabilities | None = None,
    ) -> None:
        self._config = config
        self._agents = agents
        self._capabilities = capabilities
        self._store = store
        self._evaluator = evaluator
        self._handlers = handlers
        self._audit = audit
        self._now = now

    async def confirm(
        self, pending_id: str, *, on_sending: Callable[[str], None] | None = None
    ) -> ConfirmResult:
        """``on_sending`` hears "Sending that to the <agent> agent." before a delegation waits."""
        session = f"confirm-{pending_id}"[:64]
        identity = self._config.identity
        subject = identity.user_id if identity else ""

        def done(
            outcome: Outcome,
            text: str,
            reason: str,
            *,
            audit_outcome: str | None = None,
            operation: str | None = None,
            digest: str | None = None,
            decision: str = "not_asked",
            rule: str = "",
            policy_ms: int | None = None,
        ) -> ConfirmResult:
            self._audit.record(
                event_entry(
                    session_id=session, subject=subject, operation=operation,
                    args_digest=digest, decision=decision, reason=reason, rule=rule,
                    outcome=audit_outcome or outcome.value, policy_ms=policy_ms,
                )
            )  # fmt: skip
            return ConfirmResult(outcome, text)

        if identity is None:
            return done(Outcome.DENIED, TEXT_NOT_CONFIGURED, "missing_identity")
        now = self._now()
        pending = self._store.get_pending(pending_id, now=now)
        if pending is None:
            return done(Outcome.DENIED, TEXT_NO_PENDING, "no_pending")
        op, digest = pending.operation, tool_args_digest(pending.args)
        try:
            proposal = validate_arguments(op, pending.args, self._agents, self._capabilities)
        except ProposalError:
            self._store.delete_pending(pending.id)
            return done(
                Outcome.INVALID_PROPOSAL, TEXT_CONFIRM_INVALID, "invalid_arguments", operation=op
            )
        if op in CREATE_OPERATIONS and len(self._store.active()) >= MAX_ACTIVE_ITEMS:
            self._store.delete_pending(pending.id)
            return done(
                Outcome.DENIED, TEXT_CONFIRM_LIMIT, "rate_limited", operation=op, digest=digest
            )
        decision, rule, policy_ms = "not_asked", "", None
        if op != DELEGATE_TASK:
            t0 = time.monotonic()
            auth = await authorize(self._evaluator, op, pending.args, identity, session)
            policy_ms = int((time.monotonic() - t0) * 1000)
            if not auth.allowed:
                self._store.delete_pending(pending.id)
                return done(
                    Outcome.DENIED, TEXT_CONFIRM_DENIED, auth.reason, operation=op, digest=digest,
                    decision="deny", rule=auth.rule, policy_ms=policy_ms,
                )  # fmt: skip
            decision, rule = "allow", auth.rule
        reason = "allow" if decision == "allow" else "confirmed"
        # Agentware StepEnforcer: a write runs only after read-back and confirmation.
        # The pending item exists only because it was read back (and, for a hand-off,
        # because its check passed before it was held); this call is the confirmation.
        steps = step_enforcer()
        steps.mark_step_complete(session, STEP_READ_BACK)
        steps.mark_step_complete(session, STEP_CONFIRMED)
        if op == DELEGATE_TASK:
            steps.mark_step_complete(session, STEP_HANDOFF_CHECKED)
        try:
            steps.validate_execution(session, op)
        except StepNotAllowedError:
            return done(Outcome.DENIED, TEXT_CONFIRM_DENIED, "step_not_allowed", operation=op,
                        digest=digest, decision=decision, rule=rule)  # fmt: skip
        try:
            if isinstance(proposal.arguments, DelegateTaskArgs):
                # Claimed on this thread; the agent call runs off the event loop.
                text = await self._handlers.apply_delegate(
                    proposal.arguments, key=pending.id, now=now, on_sending=on_sending
                )
            else:
                text = self._handlers.apply_write(proposal, key=pending.id, now=pending.held_at)
        except DelegationFailed as exc:
            self._store.delete_pending(pending.id)
            return done(
                Outcome.FAILED, exc.spoken, exc.kind, audit_outcome="error", operation=op,
                digest=digest, decision=decision, rule=rule, policy_ms=policy_ms,
            )  # fmt: skip
        except Exception:
            return done(
                Outcome.FAILED, TEXT_CONFIRM_FAILED, reason, operation=op, digest=digest,
                decision=decision, rule=rule, policy_ms=policy_ms,
            )  # fmt: skip
        self._store.delete_pending(pending.id)
        return done(
            Outcome.EXECUTED, text, reason, operation=op, digest=digest,
            decision=decision, rule=rule, policy_ms=policy_ms,
        )  # fmt: skip
