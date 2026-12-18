"""Authorization through Agentware's ``KeiProxyEvaluator``. Fail-closed.

With a ``kei-proxy serve`` socket configured, the client comes from
Agentware's ``select_authorization_client``: a socket that is down is a
refusal, never a fall back. With no socket configured, the worker does not
fall back to the ``kei-proxy authorize`` CLI; it denies everything.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from haikeilabs.agentware.kei import (
    REASON_CLASSES,
    AuthorizationClient,
    KeiProxyEvaluator,
    KeiProxySocketAuthorizationClient,
    select_authorization_client,
)
from haikeilabs.agentware.middleware import Action, CallerContext, Decision, PolicyEvaluator

from . import __version__
from .config import Identity, KeiConfig
from .principal import PrincipalSocketClient

RULE = "pedro-worker"
FRAMEWORK = "pedro-worker"

logger = logging.getLogger(__name__)


class DenyAll:
    """The evaluator when Kei is not configured: every operation is denied."""

    def __init__(self, reason_class: str) -> None:
        self._reason = f"pedro-worker {reason_class}"

    def evaluate(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
        return Decision(action=Action.DENY, rule=RULE, reason=self._reason)


def build_evaluator(
    kei: KeiConfig,
    source: str,
    *,
    env: Mapping[str, str] | None = None,
    client: AuthorizationClient | None = None,
) -> PolicyEvaluator:
    """``client`` is the test seam: a scripted client in offline tests."""
    if client is not None:
        return KeiProxyEvaluator(client)
    if kei.socket_path is None:
        return DenyAll("kei_not_configured")
    if kei.service_principal_name is not None:
        principal = PrincipalSocketClient(
            kei.service_principal_name,
            socket_path=str(kei.socket_path),
            timeout=kei.timeout_s,
            env=env,
        )
        return KeiProxyEvaluator(KeiProxySocketAuthorizationClient(source, principal))
    return KeiProxyEvaluator(
        select_authorization_client(
            source, socket_path=str(kei.socket_path), env=env, timeout=kei.timeout_s
        )
    )


def reason_class(decision: Decision) -> str:
    """The fixed category of a decision's reason, safe to record. Details are dropped."""
    for prefix in ("kei-proxy ", "pedro-worker "):
        if decision.reason.startswith(prefix):
            cls = decision.reason.removeprefix(prefix).split(":", 1)[0].strip()
            if prefix == "pedro-worker " or cls in REASON_CLASSES:
                return cls
    return "other"


@dataclass(frozen=True)
class Authorization:
    allowed: bool
    reason: str
    """A fixed category: ``allow``, a Kei reason class, or ``proxy_error``."""
    rule: str
    link: bool
    """Kei sent an enrollment or connect link (never logged, never spoken)."""


async def authorize(
    evaluator: PolicyEvaluator,
    operation: str,
    args: dict[str, Any],
    identity: Identity,
    session_id: str,
) -> Authorization:
    """Ask Kei about one operation as the configured identity. Fails closed.

    Used for a proposal, again at confirm, and again at every scheduled fire.
    """
    caller = CallerContext(
        user_id=identity.user_id,
        invoking_subject=identity.user_id,
        session_id=session_id,
        source=identity.source,
        framework=FRAMEWORK,
        agent_version=__version__,
    )
    try:
        # evaluate() is synchronous (the socket adapter runs its own loop in a thread).
        decision = await asyncio.to_thread(evaluator.evaluate, operation, args, caller)
    except Exception:  # an evaluator bug must never become an allow
        logger.exception("evaluator raised; denying")
        return Authorization(False, "proxy_error", "", False)
    if decision.action is not Action.ALLOW:  # DENY, and FILTER too: this worker never filters
        link = bool(decision.enrollment or decision.connect)
        return Authorization(False, reason_class(decision), decision.rule, link)
    return Authorization(True, "allow", decision.rule, False)
