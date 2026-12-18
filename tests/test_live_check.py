"""What counts as a live Pedro, for the evals that must stop for one."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "evals"))

from live import PEDRO


@pytest.mark.parametrize(
    "command",
    [
        "/a/step14-try/.venv/bin/python /a/step14-try/.venv/bin/pedro-worker --config c.json",
        "/anywhere/else/.venv/bin/pedro-bridge",
        "python3 -m pedro_face --port 1",
        "python client/moshi_client.py",
        "python moshi_client.py --url x",
        "/a/client/moshi_client.py",
    ],
)
def test_pedro_is_live_from_any_folder(command: str) -> None:
    assert re.search(PEDRO, command)


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest -q tests/test_moshi_client.py tests/test_moshi_hold.py",
        "pytest /a/tests/test_moshi_client.py",
        "pytest tests/test_pedro_face.py",
    ],
)
def test_a_test_run_is_not_pedro(command: str) -> None:
    assert not re.search(PEDRO, command)
