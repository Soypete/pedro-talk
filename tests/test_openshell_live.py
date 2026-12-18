"""Opt-in live smoke: the real SDK against the local OpenShell gateway and a stub assistant.

Skipped unless ``PEDRO_OPENSHELL_LIVE=1``. Needs the ``openshell`` extra, the local
gateway (default ``https://localhost:17670``, mTLS bundle in
``~/.config/openshell/gateways/openshell/mtls``), the stub image, and a credential
provider named ``kei-stub`` on the gateway (the driver always attaches
``kei-<agent>``)::

    podman build -t localhost/pedro-openshell-stub:test tests/fixtures/openshell-stub
    PEDRO_OPENSHELL_LIVE=1 uv run --extra openshell pytest -q tests/test_openshell_live.py

The stub's ``run-task`` answers a fixed contract result with your correlation id and
writes ``/sandbox/logs/<id>.jsonl``: no model, no network, no credentials. The test
creates sandbox ``pedro-live-stub`` the first time and reuses it after that (the driver
never deletes; remove it with ``openshell sandbox delete pedro-live-stub``).
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

import pytest

from pedro_agents.contract import AssistantRequest
from pedro_agents.openshell import OpenShellDriver, sdk_client_factory, sdk_spec
from pedro_agents.openshell_config import load_openshell_config

pytestmark = pytest.mark.skipif(
    os.environ.get("PEDRO_OPENSHELL_LIVE") != "1", reason="set PEDRO_OPENSHELL_LIVE=1"
)

FIXTURE = Path(__file__).parent / "fixtures" / "openshell-stub"
MTLS = Path(os.environ.get("PEDRO_OPENSHELL_MTLS", "~/.config/openshell/gateways/openshell/mtls"))


def _request() -> AssistantRequest:
    return AssistantRequest.model_validate(
        {
            "correlation_id": f"live-{secrets.token_hex(6)}",
            "task": "say hello",
            "context": {
                "now": "2026-12-06T15:00:00-07:00",
                "time_zone": "America/Denver",
                "history": [],
                "active": [],
            },
        }
    )


def test_live_stub_round_trip(tmp_path: Path) -> None:
    pytest.importorskip("openshell")
    doc = {
        "version": 1,
        "log_dir": str(tmp_path / "logs"),
        "gateway": {
            "endpoint": os.environ.get("PEDRO_OPENSHELL_ENDPOINT", "https://localhost:17670"),
            "ca_path": str(MTLS / "ca.crt"),
            "cert_path": str(MTLS / "tls.crt"),
            "key_path": str(MTLS / "tls.key"),
        },
        "agents": {
            "stub": {
                "sandbox": "pedro-live-stub",
                "image": os.environ.get(
                    "PEDRO_OPENSHELL_STUB_IMAGE", "localhost/pedro-openshell-stub:test"
                ),
                "policy_path": str(FIXTURE / "policy.json"),
                "start_timeout_s": 240,
                "run_timeout_s": 60,
            }
        },
    }
    path = tmp_path / "openshell.json"
    path.write_text(json.dumps(doc))
    driver = OpenShellDriver(
        load_openshell_config(path, ("stub",)),
        client_factory=sdk_client_factory,
        spec_factory=sdk_spec,
    )
    for _ in range(2):  # create, then reuse
        req = _request()
        result = driver.run("stub", req)
        assert result.status == "ok"
        assert result.say == "Stub assistant: nothing to report."
        log = tmp_path / "logs" / f"{req.correlation_id}.jsonl"
        assert json.loads(log.read_text())["correlation_id"] == req.correlation_id
