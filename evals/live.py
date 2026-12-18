"""Wait while Pedro is running live on this Mac: the evals share its model servers."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time

PEDRO = r"bin/pedro-(worker|voice|bridge)( |$)|-m pedro_face( |$)|(^|[/ ])moshi_client\.py"
"""From any folder: the owner can start Pedro from a copy that nobody listed here. A test run that
names ``test_moshi_client.py`` is not Pedro."""
POLL_S = 5.0


def pedro_is_live() -> bool:
    pgrep = shutil.which("pgrep")
    if pgrep is None:
        raise RuntimeError("pgrep not found: cannot tell whether Pedro is running")
    code = subprocess.run(  # noqa: S603 - fixed argument list
        [pgrep, "-f", PEDRO], stdout=subprocess.DEVNULL, check=False, timeout=10
    ).returncode
    if code not in (0, 1):
        raise RuntimeError(f"pgrep exited {code}")
    return code == 0


def wait_while_live() -> None:
    """Call it before a request, outside any timing."""
    told = False
    while pedro_is_live():
        if not told:
            print("paused: Pedro is running live on this Mac", file=sys.stderr, flush=True)
            told = True
        time.sleep(POLL_S)
