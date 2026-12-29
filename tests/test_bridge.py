"""The proxy, end to end on loopback: fake client, fake moshi-backend, fake worker."""

from __future__ import annotations

import asyncio
import logging
import socket
import time

import pytest
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.typing import Origin

from pedro_bridge import UPSTREAM_UNAVAILABLE, FixtureLine, FixtureScript, NoStt
from pedro_bridge.stt import AudioChunk, Stt, Transcript, Work
from pedro_bridge.vad import Segment
from pedro_protocol import SttSource, UserUtterance, decode_line

from .helpers import (
    STEP_S,
    Close,
    audio,
    eventually,
    fake_upstream,
    plain,
    recv,
    running_bridge,
    strict_moshi,
)


def fixture(*lines: tuple[int, str]) -> FixtureScript:
    return FixtureScript(tuple(FixtureLine(n, t) for n, t in lines))


async def open_client(port: int, query: str = "") -> ClientConnection:
    return await connect(
        f"ws://127.0.0.1:{port}/api/chat{query}", proxy=None, compression=None, max_size=None
    )


async def next_message(ws: ClientConnection) -> bytes | str:
    return await asyncio.wait_for(ws.recv(), STEP_S)


async def test_passes_messages_through_unchanged_in_both_directions() -> None:
    async with fake_upstream() as up, running_bridge(plain(up.port), NoStt()) as t:
        query = "?text_temperature=0.7&audio_topk=250"
        client = await open_client(t.port, query)
        assert await recv(up.paths) == f"/api/chat{query}"
        big = b"\x01" + bytes(i % 251 for i in range(65_536))
        to_upstream = [audio(1), b"\x03\x00", big, b'\x04{"x":1}']
        to_client = [
            b'\x04{"instance_name":"fake"}',
            bytes(9),
            audio(7),
            b"\x02" + "héllo".encode(),
        ]
        for m in to_upstream:
            await client.send(m)
        for m in to_client:
            await up.outbox.put(m)
        for expected in to_upstream:
            assert await recv(up.received) == expected
        for expected in to_client:
            assert await next_message(client) == expected
        c = t.bridge.counters
        assert (c.client_messages, c.upstream_messages, c.client_messages_refused) == (4, 4, 0)
        await client.close()


async def test_refuses_client_messages_that_would_end_the_moshi_session() -> None:
    async with fake_upstream() as up, running_bridge(plain(up.port), NoStt()) as t:
        client = await open_client(t.port)
        await client.send("hello")
        await client.send(b"")
        await client.send(bytes([9, 1, 2]))
        await client.send(audio(1))
        assert await recv(up.received) == audio(1)
        c = t.bridge.counters
        assert (c.client_messages_refused, c.client_messages) == (3, 1)
        await client.close()


async def test_refuses_paths_other_than_api_chat() -> None:
    async with fake_upstream() as up, running_bridge(plain(up.port), NoStt()) as t:
        with pytest.raises(InvalidStatus, match="404"):
            await connect(f"ws://127.0.0.1:{t.port}/admin", proxy=None)
        assert t.bridge.counters.sessions == 0


async def test_refuses_a_browser_origin_with_403_and_never_logs_the_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A web page on this machine reaches loopback too, and a browser always sends an Origin.

    Loopback alone does not stop a page. Our clients and Kyutai's Python client send
    no Origin header, so an Origin means a page: refuse it before any session exists,
    count the refusal and log it without repeating the header's value.
    """
    async with fake_upstream() as up, running_bridge(plain(up.port), NoStt()) as t:
        with (
            caplog.at_level(logging.WARNING, logger="pedro_bridge.proxy"),
            pytest.raises(InvalidStatus, match="403"),
        ):
            await connect(
                f"ws://127.0.0.1:{t.port}/api/chat",
                origin=Origin("https://evil.example"),
                proxy=None,
            )
        assert t.bridge.counters.sessions == 0
        assert t.bridge.counters.browser_origin_refused == 1
        records = [r for r in caplog.records if r.name == "pedro_bridge.proxy"]
        assert len(records) == 1
        assert "Origin" in records[0].getMessage()
        assert "evil.example" not in records[0].getMessage()


async def test_emits_user_utterance_from_client_audio_only() -> None:
    script = fixture((3, "check my email every day at 3pm"))
    async with fake_upstream() as up, running_bridge(plain(up.port), script) as t:
        reader, _writer = await asyncio.open_unix_connection(t.socket_path)
        await eventually(lambda: t.bridge._writer._reader is not None)
        client = await open_client(t.port)
        for _ in range(5):  # Moshi's own words: must never become an utterance.
            await up.outbox.put(b"\x02sure, I will")
        for _ in range(5):
            await next_message(client)
        for n in range(3):
            await client.send(audio(n))
        line = await asyncio.wait_for(reader.readline(), STEP_S)
        u = decode_line(line)
        assert isinstance(u, UserUtterance)
        assert u.text == "check my email every day at 3pm"
        assert u.seq == 1
        assert u.source is SttSource.FIXTURE
        assert u.session_id.startswith("s-")
        assert u.ended_ms >= u.started_ms
        await eventually(lambda: t.bridge.counters.writer.sent == 1)
        c = t.bridge.counters
        assert (c.audio_forked, c.utterances_emitted) == (3, 1)
        await client.close()


class SlowStt:
    """An engine slower than real time: 20 ms per 80 ms message would be fine, 4x not."""

    @property
    def source(self) -> SttSource:
        return SttSource.FIXTURE

    def push(self, chunk: AudioChunk) -> list[Work]:
        time.sleep(0.02)
        return []

    def transcribe(self, segment: Segment) -> Transcript | None:
        return None

    def new_session(self) -> Stt:
        return self


async def test_slow_stt_drops_and_counts_without_blocking_audio() -> None:
    def tiny_queue(c: object) -> None:
        c.audio_queue = 1  # type: ignore[attr-defined]

    async with fake_upstream() as up, running_bridge(plain(up.port), SlowStt(), tiny_queue) as t:
        client = await open_client(t.port)
        started = time.monotonic()
        for n in range(100):
            await client.send(audio(n))
        for n in range(100):
            assert await recv(up.received) == audio(n), f"frame {n} out of order or changed"
        elapsed = time.monotonic() - started
        assert elapsed < 1.5, f"forwarding waited on STT: {elapsed:.3f}s"
        c = t.bridge.counters
        assert c.audio_fork_dropped > 0
        assert c.audio_forked + c.audio_fork_dropped == 100
        assert c.client_messages == 100
        await client.close()


async def test_utterances_without_a_worker_are_dropped_and_counted() -> None:
    script = fixture((1, "one"), (2, "two"), (3, "three"))
    async with fake_upstream() as up, running_bridge(plain(up.port), script) as t:
        client = await open_client(t.port)
        for n in range(3):
            await client.send(audio(n))
        await eventually(lambda: t.bridge.counters.writer.dropped_no_listener == 3)
        assert t.bridge.counters.writer.sent == 0
        await client.close()


def dead_port() -> int:
    """A loopback port with nothing listening on it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_upstream_down_gives_the_client_a_clean_close() -> None:
    async with running_bridge(plain(dead_port()), NoStt()) as t:
        for attempt in (1, 2):
            client = await open_client(t.port)
            with pytest.raises(ConnectionClosed):
                await next_message(client)
            assert client.close_code == 1011
            assert client.close_reason == UPSTREAM_UNAVAILABLE
            assert t.bridge.counters.upstream_connect_failures == attempt


async def test_upstream_close_reaches_the_client_and_the_next_session_works() -> None:
    async with fake_upstream() as up, running_bridge(plain(up.port), NoStt()) as t:
        first = await open_client(t.port)
        await recv(up.paths)
        await up.outbox.put(Close(1000, "session limit"))
        with pytest.raises(ConnectionClosed):
            await next_message(first)
        assert (first.close_code, first.close_reason) == (1000, "session limit")
        await eventually(lambda: t.bridge.counters.upstream_ended_sessions == 1)

        second = await open_client(t.port)
        await recv(up.paths)
        await second.send(audio(42))
        assert await recv(up.received) == audio(42)
        assert t.bridge.counters.sessions == 2
        await second.close()


async def test_strict_fake_moshi_drops_the_session_on_a_ping() -> None:
    """Control for the next test: the fake really does fail on a keepalive ping."""
    async with strict_moshi() as up:
        ws = await connect(f"ws://127.0.0.1:{up.port}/api/chat", proxy=None, ping_interval=None)
        await ws.send(audio(1))
        await eventually(lambda: up.data_frames == 1)
        await ws.ping()
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), STEP_S)
        assert up.fatal == ["ping"]


async def test_bridge_never_pings_moshi_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live run 2026-11-05: every bridged session died at 20 s, websockets' ping interval.

    The test shortens websockets' default interval to 0.1 s instead of waiting
    20 s. If the bridge relied on the default, the fake Moshi would drop the
    session within the first few messages.
    """
    defaults = connect.__init__.__kwdefaults__
    assert defaults is not None
    monkeypatch.setitem(defaults, "ping_interval", 0.1)
    monkeypatch.setitem(defaults, "ping_timeout", 0.1)
    async with strict_moshi() as up, running_bridge(plain(up.port), NoStt()) as t:
        client = await open_client(t.port)
        for n in range(10):  # 1 s of messages: ten ping intervals
            await client.send(audio(n))
            await asyncio.sleep(0.1)
        await eventually(lambda: up.data_frames == 10)
        assert up.fatal == []
        assert t.bridge.counters.upstream_ended_sessions == 0
        await client.close()


def ogg_page(seq: int, payload: bytes) -> bytes:
    """A stand-in Ogg page: capture pattern, a page counter, then the packet."""
    return b"OggS" + seq.to_bytes(4, "big") + payload


async def test_moshi_audio_reaches_the_client_whole_in_order_and_on_time() -> None:
    """Live run 2026-11-05: through the bridge the client printed [LAG] and played nothing.

    Moshi sends one kind-1 Ogg page per 80 ms frame; its first message also
    carries the OpusHead and OpusTags pages, without which the client decodes
    nothing. This streams that shape, with text in between, while the client
    streams audio back, the fork transcribes it and a worker reads the socket.
    Every audio byte must arrive, in order, without delay added by the bridge.
    """
    script = fixture((5, "check my email every day at 3pm"), (15, "cancel workflow one"))
    pages = [
        b"\x01" + ogg_page(0, b"OpusHead") + ogg_page(1, b"OpusTags") + ogg_page(2, bytes(160)),
        *(b"\x01" + ogg_page(n, bytes([n % 256]) * 160) for n in range(3, 27)),
    ]
    async with fake_upstream() as up, running_bridge(plain(up.port), script) as t:
        reader, _writer = await asyncio.open_unix_connection(t.socket_path)
        await eventually(lambda: t.bridge._writer._reader is not None)
        client = await open_client(t.port)

        async def microphone() -> None:
            for n in range(len(pages)):
                await client.send(audio(n))
                await asyncio.sleep(0.08)

        async def moshi() -> list[float]:
            sent_at = []
            for n, page in enumerate(pages):
                sent_at.append(time.monotonic())
                await up.outbox.put(page)
                if n % 5 == 0:
                    await up.outbox.put(b"\x02 hello")
                await asyncio.sleep(0.08)
            return sent_at

        mic = asyncio.create_task(microphone())
        speaker = asyncio.create_task(moshi())
        received: list[bytes] = []
        delays: list[float] = []
        while len(received) < len(pages):
            message = await next_message(client)
            assert isinstance(message, bytes)
            if message[0] == 1:
                received.append(message)
                delays.append(time.monotonic())
        sent_at = await speaker
        await mic
        assert received == pages  # every byte, in order, headers first
        added = max(got - sent for got, sent in zip(delays, sent_at, strict=True))
        assert added < 0.04, f"audio delayed by {added * 1000:.1f} ms (a frame is 80 ms)"
        line = decode_line(await asyncio.wait_for(reader.readline(), STEP_S))
        assert isinstance(line, UserUtterance)
        assert line.text == "check my email every day at 3pm"  # the fork kept working
        c = t.bridge.counters
        assert (c.audio_fork_dropped, c.client_messages_refused) == (0, 0)
        assert c.upstream_messages == len(pages) + 5  # the pages and 5 text messages
        await client.close()


class RedirectUpstream:
    """A raw TCP server that answers the upgrade with a 302 to another local port."""

    def __init__(self, target_port: int) -> None:
        self.port = 0
        self.target_port = target_port
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        async def reply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readline()
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
            writer.write(
                b"HTTP/1.1 302 Found\r\n"
                + f"Location: ws://127.0.0.1:{self.target_port}/api/chat\r\n".encode()
                + b"Content-Length: 0\r\n\r\n"
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        self._server = await asyncio.start_server(reply, "127.0.0.1", 0)
        self.port = next(iter(self._server.sockets)).getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


async def test_upstream_redirect_is_refused_and_the_target_sees_nothing() -> None:
    """websockets' connect() follows a 3xx handshake answer to the Location address.

    The bridge promises loopback only. A fake upstream answering 302 must not move
    the session: the client gets 1011 "upstream unavailable" and the redirect
    target sees no connection at all.
    """
    async with fake_upstream() as up:
        red = RedirectUpstream(up.port)
        await red.start()
        try:
            async with running_bridge(plain(red.port), NoStt()) as t:
                client = await open_client(t.port)
                with pytest.raises(ConnectionClosed):
                    await next_message(client)
                assert (client.close_code, client.close_reason) == (1011, UPSTREAM_UNAVAILABLE)
                assert t.bridge.counters.upstream_connect_failures == 1
                assert up.paths.empty()  # the redirect target saw no connection
        finally:
            await red.stop()
