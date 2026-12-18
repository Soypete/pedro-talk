"""A read-only reader for one local ``.ics`` file. No network, no credential.

Only ``VEVENT`` start times and summaries are read. A summary is untrusted
text: it is cleaned and capped here, it may be spoken back, and it never
goes back to the model.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path

MAX_ICS_BYTES = 1024 * 1024
MAX_SUMMARY_CHARS = 60


class CalendarError(ValueError):
    """The calendar file could not be read. The message never includes file content."""


@dataclass(frozen=True, order=True)
class Event:
    day: date
    start: time | None
    """``None`` for an all-day event."""
    summary: str


def read_events(path: Path) -> list[Event]:
    """Every event in ``path``, sorted by day, then all-day first, then start time."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CalendarError(f"calendar unreadable ({type(exc).__name__})") from exc
    if len(raw) > MAX_ICS_BYTES:
        raise CalendarError("calendar larger than 1 MiB")
    events: list[Event] = []
    fields: dict[str, tuple[str, str]] | None = None
    for line in _unfold(raw.decode("utf-8", errors="replace")):
        if line == "BEGIN:VEVENT":
            fields = {}
        elif line == "END:VEVENT":
            if fields is not None and (event := _event(fields)) is not None:
                events.append(event)
            fields = None
        elif fields is not None and ":" in line:
            head, value = line.split(":", 1)
            name, _, params = head.partition(";")
            fields.setdefault(name.upper(), (params.upper(), value))
    return sorted(events, key=lambda e: (e.day, e.start is not None, e.start or time(), e.summary))


def _unfold(text: str) -> list[str]:
    """RFC 5545 3.1: a line starting with a space or tab continues the previous one."""
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    return lines


def _event(fields: dict[str, tuple[str, str]]) -> Event | None:
    if "DTSTART" not in fields:
        return None
    params, value = fields["DTSTART"]
    try:
        if "VALUE=DATE" in params and "VALUE=DATE-TIME" not in params:
            day, start = datetime.strptime(value, "%Y%m%d").date(), None
        else:
            stamp = datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
            if value.endswith("Z"):  # UTC: show it in the Mac's local time
                stamp = stamp.replace(tzinfo=UTC).astimezone().replace(tzinfo=None)
            day, start = stamp.date(), stamp.time()
    except ValueError:
        return None  # an unreadable event is skipped, never guessed
    return Event(day, start, _clean(fields.get("SUMMARY", ("", ""))[1]))


def _clean(summary: str) -> str:
    text = summary.replace("\\n", " ").replace("\\N", " ")
    for escaped in (",", ";", "\\"):
        text = text.replace("\\" + escaped, escaped)
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if not text:
        return "(no title)"
    if len(text) > MAX_SUMMARY_CHARS:
        cut = text[: MAX_SUMMARY_CHARS - 3]
        if " " in cut:  # end on a whole word, so nothing half-spoken
            cut = cut.rsplit(" ", 1)[0]
        return cut.rstrip(" ,;:.") + "..."
    return text
