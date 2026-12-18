"""The read-back and the hand-off to Step 06's two-phase confirmation.

Nothing here is new authority. The voice process opens the worker's own
owner-only store by path (``0600`` file, ``0700`` directory) and calls the
same ``confirm_command`` that ``pedro-worker confirm <id>`` runs, so a voice
approval re-validates the stored arguments, asks Kei again, and runs the write
once with the pending id as its idempotency key, exactly like the terminal.

The read-back is built from the **stored** proposal, not from the worker's
spoken text, so Pedro reads back what will actually run. A reminder is read back
with its text and its clock time: the owner approves both.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from haikeilabs.agentware.middleware import PolicyEvaluator

from pedro_worker.__main__ import confirm_command
from pedro_worker.catalog import validate_arguments
from pedro_worker.config import ConfigError, WorkerConfig
from pedro_worker.delegate import (
    TEXT_NOT_CONFIGURED,
    AgentSlots,
    Delegation,
    configured_capabilities,
)
from pedro_worker.handlers import offer_text
from pedro_worker.store import Store, local_now


@dataclass(frozen=True, slots=True)
class ReadBack:
    pending_id: str
    operation: str
    offer: str
    """What the owner is asked to approve, from the validated stored arguments."""


@dataclass(frozen=True, slots=True)
class ConfirmOutcome:
    executed: bool
    text: str
    """Written by worker code (Step 06), safe to speak."""


class Confirmation(Protocol):
    def read_back(self, pending_id: str) -> ReadBack | None: ...

    async def confirm(
        self, pending_id: str, *, on_sending: Callable[[str], None] | None = None
    ) -> ConfirmOutcome: ...

    def decline(self, pending_id: str) -> None: ...


class StoreConfirmation:
    """Step 06's store and ``confirm_command``, opened per call by path."""

    def __init__(
        self,
        worker_config: WorkerConfig,
        *,
        evaluator: PolicyEvaluator | None = None,
        now: Callable[[], datetime] = local_now,
        delegation: Delegation | None = None,
    ) -> None:
        self._config = worker_config
        self._evaluator = evaluator
        self._delegation = delegation
        self._slots = AgentSlots()
        self._now = now

    def read_back(self, pending_id: str) -> ReadBack | None:
        store = Store.open(self._config.state_db)
        try:
            pending = store.get_pending(pending_id, now=self._now())
        finally:
            store.close()
        if pending is None:
            return None
        try:
            # The registry is re-read here: an agent removed since the proposal, or one
            # that no longer has the held action, is refused.
            capabilities = configured_capabilities(self._config.agents)
            proposal = validate_arguments(
                pending.operation, pending.args, tuple(capabilities), capabilities
            )
            offer = offer_text(proposal, pending.held_at)
        except ValueError:  # ProposalError, ConfigError, or not a write
            return None
        return ReadBack(pending.id, pending.operation, offer)

    async def confirm(
        self, pending_id: str, *, on_sending: Callable[[str], None] | None = None
    ) -> ConfirmOutcome:
        try:
            code, text = await confirm_command(
                self._config, pending_id, evaluator=self._evaluator,
                delegation=self._delegation, on_sending=on_sending, slots=self._slots,
            )  # fmt: skip
        except ConfigError:
            # The registry broke between read-back and "yes": nothing ran, and the
            # voice loop must keep listening.
            return ConfirmOutcome(False, TEXT_NOT_CONFIGURED)
        return ConfirmOutcome(code == 0, text)

    def decline(self, pending_id: str) -> None:
        store = Store.open(self._config.state_db)
        try:
            store.delete_pending(pending_id)
        finally:
            store.close()
