from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pedro_agents.registry import RegistryError, agent_names, load_registry

SHIPPED = Path(__file__).resolve().parent / "fixtures" / "agents.opencode.json"
"""The OpenCode-era registry; test_herdr.py checks the shipped agents.json."""


def _doc() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(SHIPPED.read_text())
    return data


def _load(tmp_path: Path, doc: dict[str, Any]) -> Any:
    p = tmp_path / "agents.json"
    p.write_text(json.dumps(doc))
    return load_registry(p)


def test_load_shipped_registry() -> None:
    reg = load_registry(SHIPPED)
    assert agent_names(reg) == ("dinner", "calendar")
    assert reg.skills_commit == "0" * 40


def test_duplicate_agent_name_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][1]["name"] = "dinner"
    with pytest.raises(RegistryError) as e:
        _load(tmp_path, doc)
    assert e.value.reason == "invalid"


def test_duplicate_skill_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][1]["skill"] = "dinner"
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_builtin_agent_name_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][0]["name"] = "build"
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_bad_skill_name_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][0]["skill"] = "../x"
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_bad_cli_name_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][0]["clis"] = ["rm -rf"]
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_bad_mcp_name_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][0]["mcp"] = ["a b"]
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_bad_kei_group_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][0]["kei_group"] = "Bad Group"
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_description_bounds(tmp_path: Path) -> None:
    for bad in ("", "x" * 201, "line\nbreak"):
        doc = _doc()
        doc["agents"][0]["description"] = bad
        with pytest.raises(RegistryError):
            _load(tmp_path, doc)


def test_non_github_repo_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["skills_repo"] = "https://gitlab.com/a/b"
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_bad_commit_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["skills_commit"] = "main"
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_extra_field_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][0]["shell"] = "bash"
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_agent_count_and_port_bounds(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"] = []
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)
    doc = _doc()
    doc["local_port"] = 80
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_missing_and_malformed_files(tmp_path: Path) -> None:
    with pytest.raises(RegistryError) as e:
        load_registry(tmp_path / "nope.json")
    assert e.value.reason == "not_found"
    bad = tmp_path / "bad.json"
    bad.write_text("{secret-token")
    with pytest.raises(RegistryError) as e2:
        load_registry(bad)
    assert e2.value.reason == "invalid"
    assert "secret" not in str(e2.value)


def test_agent_name_underscore_rejected(tmp_path: Path) -> None:
    doc = _doc()
    doc["agents"][0]["name"] = "my_agent"
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)


def test_skill_name_contract(tmp_path: Path) -> None:
    for ok in ("Dinner_2", "a" * 64):
        doc = _doc()
        doc["agents"][0]["skill"] = ok
        assert _load(tmp_path, doc).agents[0].skill == ok
    doc = _doc()
    doc["agents"][0]["skill"] = "a" * 65
    with pytest.raises(RegistryError):
        _load(tmp_path, doc)
