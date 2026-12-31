"""The offline quick start in the README: examples/fixture_demo.py."""

import subprocess
import sys
from pathlib import Path

DEMO = Path(__file__).resolve().parents[1] / "examples" / "fixture_demo.py"


def test_the_scheduled_summary_fires_on_the_demo_day_whatever_the_real_date() -> None:
    # The demo's clock is fixed on its calendar's day. The workflow must be saved on that
    # clock too: saved with the real time, it is "created after" the demo's 15:00 and never fires.
    out = subprocess.run(  # noqa: S603 -- a fixed path in this repo
        [sys.executable, str(DEMO)], capture_output=True, text=True, timeout=120, check=True
    ).stdout
    assert "[('wf-1@2026-11-20', 'executed')]" in out
    assert "[('wf-1@2026-11-21', 'denied')]" in out
