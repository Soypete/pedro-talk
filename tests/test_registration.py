"""The catalog is registered with kei-proxy before the worker serves, or it does not serve."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from haikeilabs.agentware.kei import KeiProxySocketError

from pedro_worker.__main__ import serve
from pedro_worker.catalog import tool_specs
from pedro_worker.registration import RegistrationError, register_catalog

from .worker_fakes import config


class Registrar:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.manifests: list[Mapping[str, Any]] = []

    async def register_tools(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        self.manifests.append(manifest)
        if self.error is not None:
            raise self.error
        return {}


async def test_register_catalog_sends_the_whole_v4_manifest() -> None:
    registrar = Registrar()
    await register_catalog(registrar)
    [manifest] = registrar.manifests
    assert manifest["schema"] == "kei.tool-manifest/v4"
    assert manifest["sync_mode"] == "replace"  # a tool no longer in the catalog is removed
    assert [tool["name"] for tool in manifest["tools"]] == [spec.name for spec in tool_specs()]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (KeiProxySocketError("proxy_unavailable", "socket /secret/path down"), "proxy_unavailable"),
        (
            KeiProxySocketError("deny", "bad token", code="invalid_runtime_token"),
            "invalid_runtime_token",
        ),
        (RuntimeError("anything else, with detail"), "registration_failed"),
    ],
)
async def test_a_failed_registration_raises_a_fixed_reason(error: Exception, reason: str) -> None:
    with pytest.raises(RegistrationError) as info:
        await register_catalog(Registrar(error))
    assert info.value.reason == reason
    assert "secret" not in str(info.value)
    assert "detail" not in str(info.value)


async def test_serve_refuses_to_start_when_registration_fails(root: Path) -> None:
    cfg = config(root).model_copy(
        update={"kei": config(root).kei.model_copy(update={"socket_path": root / "kei.sock"})}
    )
    registrar = Registrar(KeiProxySocketError("proxy_unavailable", "down"))
    with pytest.raises(RegistrationError):
        await serve(cfg, registrar=registrar)
    assert not cfg.result_socket.exists()  # nothing was bound, no utterance was read
