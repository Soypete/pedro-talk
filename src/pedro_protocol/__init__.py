"""Versioned events that cross the owner-only Unix socket.

One JSON object per line. Every line carries ``schema_version``. Readers
reject unknown versions, unknown event types and unknown fields, so a
reader never guesses what a writer meant.
"""

from .events import (
    MAX_EARLIER,
    MAX_LINE_BYTES,
    MAX_RESULT_TEXT_BYTES,
    MAX_UTTERANCE_TEXT_BYTES,
    SCHEMA_VERSION,
    AgentResult,
    DecodeError,
    EncodeError,
    Event,
    Notification,
    NotificationKind,
    Outcome,
    RequestHandedOver,
    RequestTaken,
    SttSource,
    UserUtterance,
    WorkerEvent,
    decode_line,
    encode_line,
)

__all__ = [
    "MAX_EARLIER",
    "MAX_LINE_BYTES",
    "MAX_RESULT_TEXT_BYTES",
    "MAX_UTTERANCE_TEXT_BYTES",
    "SCHEMA_VERSION",
    "AgentResult",
    "DecodeError",
    "EncodeError",
    "Event",
    "Notification",
    "NotificationKind",
    "Outcome",
    "RequestHandedOver",
    "RequestTaken",
    "SttSource",
    "UserUtterance",
    "WorkerEvent",
    "decode_line",
    "encode_line",
]
