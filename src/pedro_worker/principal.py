"""Sign in to kei-proxy as the worker's own service principal.

The session response must identify the subject as a service principal. Authorization,
the single reopen on ``session_not_found``, and token handling stay Agentware's. The
cached session uses Agentware's service-principal identity so retries invalidate the
same cache entry.
"""

from __future__ import annotations

from collections.abc import Mapping

from haikeilabs.agentware.kei import (
    KeiProxyServicePrincipalIdentity,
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
        key = (KIND, "name", self._principal)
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
        session = KeiProxySocketSession(
            "", "", session_id, KeiProxyServicePrincipalIdentity(name=self._principal)
        )
        self._sessions[key] = session
        return session
