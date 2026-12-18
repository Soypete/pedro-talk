"""Every voice module can be the first one a process imports."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import pedro_voice

MODULES = sorted(
    f"pedro_voice.{p.stem}"
    for p in Path(pedro_voice.__file__).parent.glob("*.py")
    if p.stem != "__init__"
)


@pytest.mark.parametrize("module", [*MODULES, "pedro_bridge", "pedro_bridge.result_voice"])
def test_a_module_can_be_imported_first(module: str) -> None:
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed module name
        [sys.executable, "-c", f"import {module}"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr[-400:]
