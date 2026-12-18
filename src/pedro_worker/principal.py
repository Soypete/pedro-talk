"""Sign in to kei-proxy as the worker's own service principal.

Agentware 0.20.0 opens sessions only for a ``source`` and ``external_id``, and kei-proxy
refuses both in a principal session. Only opening the session differs, so this replaces
that one step. Authorize, the single reopen on ``session_not_found``, the token (read from
the environment on each request) and the error classes stay Agentware's. It uses
Agentware's ``_send`` and ``_sessions``, so check it when that version changes.
"""

from __future__ import annotations

from collections.abc import Mapping

from haikeilabs.agentware.kei import (
    KeiProxySocketAuthorizeClient,
    KeiProxySocketError,
    KeiProxySocketIdentity,
    KeiProxySocketSession,
)

SESSION_SCHEMA = "kei.session/v2"
KIND = "service_principal"


class PrincipalSocketClient(KeiProxySocketAuthorizeClient):
    """Every session is the configured principal's, whoever the caller names."""

    def __init__(
        self,
        principal: str,
        *,
        socket_path: str,
        timeout: float,
        env: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(socket_path=socket_path, timeout=timeout, env=env)
        self._principal = principal

    async def open_session(self, identity: KeiProxySocketIdentity) -> KeiProxySocketSession:
        """The principal's session. ``identity`` is the local user and is never sent."""
        key = (KIND, self._principal)
        if (cached := self._sessions.get(key)) is not None:
            return cached
        response = await self._send(
            "PUT",
            "/v1/session",
            json_body={"schema": SESSION_SCHEMA, "service_principal_name": self._principal},
        )
        if response.status_code != 201:
            raise KeiProxySocketError(
                "proxy_error", f"the daemon refused the principal ({response.status_code})"
            )
        try:
            body = response.json()
        except ValueError:
            body = None
        session_id = body.get("session_id") if isinstance(body, dict) else None
        if (
            not isinstance(body, dict)
            or body.get("schema") != SESSION_SCHEMA
            or body.get("subject_type") != KIND
            or not isinstance(session_id, str)
            or not session_id
        ):
            raise KeiProxySocketError("malformed_response", "not a service principal session")
        session = KeiProxySocketSession(*key, session_id)
        self._sessions[key] = session
        return session
