"""The catalog as Agentware ToolSpecs, a Kei v3 manifest, and OpenAI tool schemas."""

from __future__ import annotations

import json

import pytest
from haikeilabs.agentware.toolspec import MANIFEST_SCHEMA, parse_manifest_v3

from pedro_worker.__main__ import main
from pedro_worker.catalog import CATALOG, tool_definitions, tool_specs

WRITES = {"schedule_workflow", "set_reminder", "cancel_workflow"}


def test_every_catalog_tool_is_a_harness_executed_toolspec() -> None:
    specs = tool_specs()
    assert [s.name for s in specs] == list(CATALOG)
    for spec in specs:
        assert (spec.service, spec.source) == ("pedro-realtime", "pedro_realtime")
        assert spec.operation_class == ("write" if spec.name in WRITES else "read")
        assert spec.route == {
            "harness_executor": {"executor": "pedro_worker", "registration": spec.name}
        }
        assert spec.parameters["additionalProperties"] is False


def test_export_manifest_prints_a_valid_v3_manifest(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--export-manifest"]) == 0
    out = capsys.readouterr().out
    manifest = json.loads(out)
    assert manifest["schema"] == MANIFEST_SCHEMA
    assert [s.name for s in parse_manifest_v3(out)] == list(CATALOG)


def test_export_tools_prints_the_model_tool_schemas(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--export-tools"]) == 0
    assert json.loads(capsys.readouterr().out) == tool_definitions()


def test_serving_still_needs_a_config(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        main([])
    assert info.value.code == 2
    assert "--config" in capsys.readouterr().err
