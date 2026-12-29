"""Plain counters. Single event loop, so no locks are needed."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from pedro_protocol.ipc import WriterCounters


@dataclass
class Counters:
    sessions: int = 0
    sessions_refused: int = 0
    browser_origin_refused: int = 0
    upstream_connect_failures: int = 0
    client_messages: int = 0
    client_messages_refused: int = 0
    upstream_messages: int = 0
    upstream_ended_sessions: int = 0
    audio_forked: int = 0
    audio_fork_dropped: int = 0
    stt_segments: int = 0
    stt_segments_dropped: int = 0
    stt_transcripts_empty: int = 0
    stt_decode_errors: int = 0
    stt_request_errors: int = 0
    utterances_emitted: int = 0
    utterances_dropped_queue_full: int = 0
    writer: WriterCounters = field(default_factory=WriterCounters)

    def snapshot(self) -> dict[str, int]:
        """A flat copy, safe to print: counts only, no content."""
        flat = asdict(self)
        writer = flat.pop("writer")
        flat.update({f"utterances_{k}": v for k, v in writer.items()})
        return flat
