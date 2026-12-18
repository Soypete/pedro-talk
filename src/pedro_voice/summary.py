"""Make a conversation log readable: who said what, in order, and where voices overlapped.

    python summary.py conversation.jsonl
    python summary.py --times conversation.jsonl     # what each answer waited for, no words

Only the standard library, and nothing of this project: a script outside it can use a copy of
this file. The log is private, and so is what comes out.
"""

from __future__ import annotations

import json
import statistics
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

OVERLAP_S = 0.3
"""Two voices at once for less than this are not marked: the times are not that exact."""
FATES = {
    "private": "private, the owner did not hear it",
    "muted": "muted, nobody heard it",
    "held": "held back, nobody heard it",
}


@dataclass
class Line:
    speaker: str
    text: str
    start: datetime
    end: datetime
    notes: list[str] = field(default_factory=list)
    audible: bool = True
    correlation_id: str = ""


def read(text: str) -> list[dict[str, Any]]:
    """The entries. A line that cannot be read is left out."""
    out = []
    for raw in text.splitlines():
        try:
            entry = json.loads(raw)
            datetime.fromisoformat(entry["ts"])
            entry["kind"]
        except (ValueError, KeyError, TypeError):
            continue
        out.append(entry)
    return out


def spoken_lines(entries: Iterable[dict[str, Any]]) -> list[Line]:
    """Everything that was said, by its start."""
    entries = list(entries)
    requests = {
        (e.get("session_id"), e.get("seq")): e["correlation_id"]
        for e in entries
        if e["kind"] in ("utterance", "voice_result") and e.get("seq") and e["correlation_id"]
    }
    answers: dict[str, list[dict[str, Any]]] = {}
    tools: dict[str, list[str]] = {}
    for e in entries:
        if e["kind"] == "answer":
            answers.setdefault(e["correlation_id"], []).append(e)
        elif e["kind"] == "tool_call":
            tools.setdefault(e["correlation_id"], []).append(str(e.get("operation") or "tool"))
    voice = any(e["kind"] in ("voice_heard", "voice_spoken") for e in entries)
    lines = []
    for e in entries:
        cid = e["correlation_id"] or requests.get((e.get("session_id"), e.get("seq")), "")
        line = Line("", str(e.get("text") or ""), *_times(e), correlation_id=cid)
        if e["kind"] == "voice_heard" or (e["kind"] == "utterance" and not voice):
            line.speaker = "Owner"
        elif e["kind"] in ("voice_moshi", "voice_private"):
            line.speaker = "Moshi" if e["kind"] == "voice_moshi" else "Pedro to Moshi"
            line.notes += [str(e["outcome"])] if e.get("outcome") else []
            if fate := FATES.get(str(e.get("heard"))):
                line.audible = False
                line.notes.append(fate)
        elif e["kind"] == "voice_spoken" or (e["kind"] == "answer" and line.text and not voice):
            line.speaker = "Pedro"
            by = e.get("written_by")
            if by in (None, "worker"):
                wrote = [a for a in answers.get(cid, []) if a.get("text") == e.get("text")]
                by = wrote[0].get("written_by") if wrote else None
            line.notes += [f"written by {by}"] if by else []
            line.notes += [f"voice {e['voice']}"] if e.get("voice") else []
            used = tools.pop(cid, []) if e["correlation_id"] else []  # an answer has one
            line.notes += [f"tools: {', '.join(used)}"] if used else []
            if voice and not e.get("played"):
                cut = e.get("play_ms") is not None and not e.get("error")
                line.notes.append("cut short" if cut else "not heard")
                line.audible = cut
        else:
            continue
        lines.append(line)
    return sorted(lines, key=lambda x: x.start)


def _times(e: dict[str, Any]) -> tuple[datetime, datetime]:
    """When the sound started and ended; without that, when the entry was written."""
    written = datetime.fromisoformat(e["ts"])
    if e.get("started") and e.get("ended"):
        return datetime.fromisoformat(e["started"]), datetime.fromisoformat(e["ended"])
    return written - timedelta(milliseconds=e.get("play_ms") or 0), written


def overlaps(lines: list[Line]) -> None:
    """Note on each line which voices were heard at the same time."""
    for i, line in enumerate(lines):
        for other in lines[:i]:
            both = (min(line.end, other.end) - line.start).total_seconds()
            heard = line.audible and other.audible and other.speaker != line.speaker
            if heard and both >= OVERLAP_S:
                line.notes.append(f"**TWO VOICES: {both:.1f} s together with {other.speaker}**")


def render(text: str) -> list[str]:
    """Markdown lines for a whole log."""
    lines = spoken_lines(read(text))
    overlaps(lines)
    out = []
    for line in lines:
        start = line.start.astimezone()
        took = (line.end - line.start).total_seconds()
        clock = f"{start:%H:%M:%S}.{start.microsecond // 100_000}"
        notes = f" _({'; '.join(line.notes)})_" if line.notes else ""
        out += [f"**{clock} {line.speaker}** ({took:.1f} s): {line.text}{notes}", ""]
    return out


PARTS = ("heard", "decided", "answer ready", "sound made and played")


def waits(entries: Iterable[dict[str, Any]]) -> list[tuple[float, ...]]:
    """For each spoken answer, the seconds of each of ``PARTS``, one after the other. "Heard" is
    from the owner's last sound to the transcript, with the quiet that ends a phrase."""
    entries = list(entries)
    ends = {
        (e.get("session_id"), e.get("seq")): (_times(e)[1], datetime.fromisoformat(e["ts"]))
        for e in entries
        if e["kind"] == "voice_heard" and e.get("ended")
    }
    at: dict[tuple[str, str], datetime] = {}
    for e in entries:
        at.setdefault((e["kind"], e["correlation_id"]), datetime.fromisoformat(e["ts"]))
    out, seen = [], set()
    for e in entries:
        cid, owner = e["correlation_id"], ends.get((e.get("session_id"), e.get("seq")))
        steps = [at.get((kind, cid)) for kind in ("send_or_drop", "answer")]
        spoken = e["kind"] == "voice_spoken" and e.get("started")
        if not spoken or owner is None or None in steps or cid in seen:
            continue
        seen.add(cid)
        times = [*owner, *(s for s in steps if s is not None), _times(e)[0]]
        out.append(tuple((b - a).total_seconds() for a, b in pairwise(times)))
    return out


def render_times(text: str) -> list[str]:
    rows = waits(read(text))
    if not rows:
        return ["No answers with times."]
    lines = [f"{len(rows)} answers, in seconds", "", "| | Median | Slowest |", "|---|---:|---:|"]
    columns = [*zip(*rows, strict=True), tuple(sum(r) for r in rows)]
    for name, values in zip([*PARTS, "**all, from the owner's last sound**"], columns, strict=True):
        lines.append(f"| {name} | {statistics.median(values):.2f} | {max(values):.2f} |")
    return lines


if __name__ == "__main__":
    show = render_times if "--times" in sys.argv else render
    print("\n".join(show(Path(sys.argv[-1]).read_text(errors="replace"))))
