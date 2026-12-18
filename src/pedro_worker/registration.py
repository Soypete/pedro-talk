"""Register the catalog with ``kei-proxy serve`` before serving. Fail closed.

The worker registers its ToolSpecs (a ``kei.tool-manifest/v3`` document) over
the runtime socket before it reads its first utterance. If that fails, it does
not serve. The error keeps a fixed reason only, never the daemon's detail text.
"""

from __future__ import annotations

from haikeilabs.agentware.kei import KeiProxySocketError
from haikeilabs.agentware.toolspec import ToolRegistrar, serialize_tool_specs_v3

from .catalog import Capabilities, tool_specs


class RegistrationError(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"tool registration with kei-proxy failed ({reason}); not serving")
        self.reason = reason


async def register_catalog(
    registrar: ToolRegistrar,
    agents: tuple[str, ...] = (),
    capabilities: Capabilities | None = None,
) -> None:
    try:
        await registrar.register_tools(serialize_tool_specs_v3(tool_specs(agents, capabilities)))
    except KeiProxySocketError as exc:
        raise RegistrationError(exc.code or exc.reason_class) from exc
    except Exception as exc:  # anything else is still a refusal to serve
        raise RegistrationError("registration_failed") from exc
