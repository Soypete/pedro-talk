"""Facts about Moshi's WebSocket protocol (``rust/protocol.md``, ``stream_both.rs``)."""

from __future__ import annotations

from enum import IntEnum

CHAT_PATH = "/api/chat"


class MoshiKind(IntEnum):
    """The first byte of every binary message."""

    HANDSHAKE = 0
    AUDIO = 1
    TEXT = 2
    CONTROL = 3
    METADATA = 4
    ERROR = 5
    PING = 6


PEDRO_STATE = 0x50
"""The kind byte of the bridge's own message to the client; Moshi has no such kind. Kyutai's
client logs a warning for it and goes on. ``client/moshi_client.py`` uses it for the mic."""


PEDRO_LINE = 0x51
"""The same for a line in the terminal: kind, who, whether it goes on, and the text."""


class Who(IntEnum):
    YOU = 0
    MOSHI = 1
    PEDRO = 2


class PedroState(IntEnum):
    """Why Moshi's audio arrives or not. Sent to the client when it changes."""

    NORMAL = 0
    SPEAKING = 1
    """Pedro is speaking: mic off."""
    MUTED = 2
    """Moshi is muted and nobody is speaking: mic on."""
    LISTENING = 3
    """The same, and the owner holds the talk key to answer a read-back: mic on at once."""


def pedro_state(state: PedroState) -> bytes:
    return bytes([PEDRO_STATE, state])


def pedro_line(who: Who, text: str, *, more: bool = False) -> bytes:
    """``more``: it belongs to the line before it."""
    return bytes([PEDRO_LINE, who, more]) + text.encode(errors="replace")


def kind_of(message: bytes) -> MoshiKind | None:
    """The message kind, or ``None`` for an empty or unknown-kind message."""
    if not message:
        return None
    try:
        return MoshiKind(message[0])
    except ValueError:
        return None


def forwardable_to_upstream(message: bytes) -> bool:
    """Whether ``moshi-backend`` can take this client message without ending the session.

    ``protocol.md`` says unknown kinds are discarded, but the receive loop in
    ``stream_both.rs`` (at e6a55d2) returns an error on them, which ends the
    session. Empty messages fail the same way.
    """
    return kind_of(message) is not None
