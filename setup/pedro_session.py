"""Save one session: its part of the transcript and the audit log, and a readable summary.

    pedro_session.py start SESSION DEMO COMMIT
    pedro_session.py save SESSION DEMO TRANSCRIPT_OFFSET AUDIT_OFFSET

Everything stays on this Mac, for the owner only. It copies; it never changes the logs.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from pedro_voice.summary import render, render_times


def new_bytes(path: Path, offset: int) -> bytes:
    if not path.exists():
        return b""
    with path.open("rb") as f:
        f.seek(offset if offset <= path.stat().st_size else 0)  # old entries were deleted
        return f.read()


def start(out: Path, demo: Path, commit: str) -> None:
    worker = json.loads((demo / "worker.json").read_text())
    voice = json.loads((demo / "voice.json").read_text())
    info = {
        "started": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "mode": "one-voice" if worker["routing"]["one_voice"] else "moshi",
        "commit": commit,
        "brain": worker["model"]["model"],
        "talk_key_required": voice["requests_need_push_to_talk"],
    }
    (out / "session.json").write_text(json.dumps(info, indent=2))


def save(out: Path, demo: Path, transcript_offset: int, audit_offset: int) -> None:
    transcript = new_bytes(demo / "transcript.jsonl", transcript_offset)
    (out / "transcript.jsonl").write_bytes(transcript)
    (out / "audit.jsonl").write_bytes(new_bytes(demo / "audit.jsonl", audit_offset))
    text = transcript.decode(errors="replace")
    lines = render(text)
    spoken = sum(bool(line) for line in lines)
    info = json.loads((out / "session.json").read_text())
    md = [f"# Pedro session {out.name}", ""]
    md += [f"- {k}: {v}" for k, v in info.items()] + [f"- spoken lines: {spoken}", ""]
    md += [*lines, "## What each answer waited for", "", *render_times(text), ""]
    (out / "summary.md").write_text("\n".join(md))
    print(f"session saved: {out} ({spoken} spoken lines)")


def main(args: list[str]) -> None:
    os.umask(0o077)
    match args:
        case ["start", out, demo, commit]:
            start(Path(out), Path(demo), commit)
        case ["save", out, demo, transcript_offset, audit_offset]:
            save(Path(out), Path(demo), int(transcript_offset), int(audit_offset))
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
