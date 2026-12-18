"""Small unit tests: Moshi message kinds, config rules, the fixture STT engine."""

import pytest

from pedro_bridge import BridgeConfig, ConfigError, FixtureLine, FixtureScript, Upstream
from pedro_bridge.moshi import MoshiKind, forwardable_to_upstream, kind_of
from pedro_bridge.stt import AudioChunk, FixtureError, Transcript
from pedro_protocol import MAX_UTTERANCE_TEXT_BYTES


def test_classifies_by_first_byte() -> None:
    assert kind_of(b"") is None
    assert kind_of(bytes([1, 9, 9])) is MoshiKind.AUDIO
    assert kind_of(b"\x02hi") is MoshiKind.TEXT
    assert kind_of(bytes(9)) is MoshiKind.HANDSHAKE
    assert kind_of(bytes([200])) is None


def test_refuses_what_the_server_would_choke_on() -> None:
    assert forwardable_to_upstream(bytes([1, 0x4F]))
    assert forwardable_to_upstream(bytes([6]))
    assert not forwardable_to_upstream(b"")
    assert not forwardable_to_upstream(bytes([7, 1]))


def test_upstream_rules() -> None:
    assert Upstream.parse("ws://127.0.0.1:8998").base == "ws://127.0.0.1:8998"
    Upstream.parse("ws://localhost:8998/")
    Upstream.parse("ws://[::1]:8998")
    for bad in [
        "ws://192.0.2.10:8998",  # RFC 5737 documentation address: not loopback
        "ws://moshi.example:8998",
        "ws://127.0.0.1",
        "ws://127.0.0.1:8998/api/chat",
        "ws://127.0.0.1:8998?x=1",
        "ws://user:pw@127.0.0.1:8998",
        "http://127.0.0.1:8998",
        "wss://localhost:8998",  # wss without a pinned CA
    ]:
        with pytest.raises(ConfigError):
            Upstream.parse(bad)


def test_listen_must_be_loopback() -> None:
    up = Upstream.parse("ws://127.0.0.1:8998")
    BridgeConfig("127.0.0.1", 0, up).validate()
    BridgeConfig("::1", 0, up).validate()
    for host in ("0.0.0.0", "localhost", "192.0.2.10"):  # noqa: S104 - the refused case
        with pytest.raises(ConfigError, match="not loopback"):
            BridgeConfig(host, 8997, up).validate()
    with pytest.raises(ConfigError, match="audio_queue"):
        BridgeConfig("127.0.0.1", 0, up, audio_queue=0).validate()


def chunk(at_ms: int) -> AudioChunk:
    return AudioChunk(b"OggS", at_ms)


def test_emits_after_counts() -> None:
    stt = FixtureScript(
        (FixtureLine(2, "hello"), FixtureLine(4, "check my email every day at 3pm"))
    ).new_session()
    assert stt.push(chunk(0)) == []
    assert stt.push(chunk(80)) == [Transcript("hello", 0, 80)]
    assert stt.push(chunk(160)) == []
    assert stt.push(chunk(240)) == [Transcript("check my email every day at 3pm", 160, 240)]
    assert stt.push(chunk(320)) == []


def test_rejects_bad_scripts() -> None:
    for lines in [
        (FixtureLine(0, "x"),),
        (FixtureLine(3, "a"), FixtureLine(3, "b")),
        (FixtureLine(1, "  "),),
        (FixtureLine(1, "a" * (MAX_UTTERANCE_TEXT_BYTES + 1)),),
    ]:
        with pytest.raises(FixtureError):
            FixtureScript(lines)
