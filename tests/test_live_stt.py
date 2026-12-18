"""Step 04a: live user speech-to-text through LFM3-Audio, offline.

Synthetic Ogg/Opus (tone and silence), a fake transcription server on
loopback, and the real bridge between a fake client and a fake moshi-backend.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import socket
import time
import wave

import numpy as np
import pytest
from websockets.asyncio.client import ClientConnection, connect

from pedro_bridge import (
    AsrClient,
    AsrEndpoint,
    AsrError,
    AsrFailure,
    BridgeConfig,
    ConfigError,
    EnergyVad,
    LfmSttFactory,
    Segment,
    VadConfig,
)
from pedro_bridge.stt import AudioChunk, SttDecodeError, Transcript
from pedro_protocol import MAX_UTTERANCE_TEXT_BYTES, SttSource, UserUtterance, decode_line

from .asr_fakes import Reply, fake_asr, ogg_pages, silence, tone
from .helpers import STEP_S, eventually, fake_upstream, plain, recv, running_bridge

SECRET = "pineapple seven seven three one"  # noqa: S105 - not a credential; a canary
"""What the fake server "heard". It must never appear in logs or counters."""


def lfm(url: str, timeout_s: float = 2.0, **vad: int) -> LfmSttFactory:
    endpoint = AsrEndpoint.parse(url, "lfm3-audio-2b", timeout_s)
    return LfmSttFactory(AsrClient(endpoint), VadConfig(**vad))


def phrases(*spans: tuple[str, int]) -> np.ndarray:
    return np.concatenate([tone(ms) if kind == "tone" else silence(ms) for kind, ms in spans])


# ---------- the energy VAD ----------


def test_vad_cuts_tone_and_silence_into_phrases() -> None:
    vad = EnergyVad(VadConfig(silence_gap_ms=700))
    pcm = phrases(("tone", 1000), ("silence", 1000), ("tone", 500), ("silence", 1000))
    segments: list[Segment] = []
    for i in range(0, len(pcm), 1920):  # in 80 ms pieces, like the decoder gives them
        segments += vad.feed(pcm[i : i + 1920])
    assert [(s.started_ms, s.ended_ms) for s in segments] == [(0, 1000), (1800, 2500)]
    assert len(segments[1].pcm) == 24 * 700  # 200 ms pre-roll + 500 ms of tone
    assert not vad.in_phrase


def test_vad_drops_clicks_and_keeps_waiting_through_short_pauses() -> None:
    vad = EnergyVad(VadConfig(silence_gap_ms=700, min_speech_ms=200))
    click = phrases(("tone", 100), ("silence", 1000))
    assert vad.feed(click) == []
    pause = phrases(("tone", 400), ("silence", 500), ("tone", 400))
    assert vad.feed(pause) == []  # 500 ms < 700 ms: still one phrase
    assert vad.in_phrase
    [segment] = vad.feed(silence(700))
    assert segment.ended_ms - segment.started_ms == 200 + 400 + 500 + 400


def test_vad_cuts_at_the_max_utterance() -> None:
    vad = EnergyVad(VadConfig(max_utterance_ms=15_000))
    out = vad.feed(phrases(("tone", 20_000), ("silence", 1000)))
    assert [(s.started_ms, s.ended_ms) for s in out] == [(0, 15_000), (15_000, 20_000)]


@pytest.mark.parametrize(
    "bad",
    [
        {"threshold_dbfs": 3.0},
        {"silence_gap_ms": 50},
        {"max_utterance_ms": 120_000},
        {"min_speech_ms": 20_000},
    ],
)
def test_vad_config_is_bounded(bad: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="must be"):
        VadConfig(**bad)  # type: ignore[arg-type]


# ---------- the endpoint: loopback only ----------


@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.10:8080",  # another machine
        "http://example.com:8080",  # a name that is not localhost
        "http://10.0.0.1:8080",
        "https://127.0.0.1:8080",
        "http://user:pw@127.0.0.1:8080",
        "http://127.0.0.1",
        "http://127.0.0.1:8080/v1/audio/transcriptions",
        "http://127.0.0.1:8080/?x=1",
        "ftp://127.0.0.1:8080",
    ],
)
def test_refuses_non_loopback_or_shaped_urls(url: str) -> None:
    with pytest.raises(ConfigError, match="--stt-url"):
        AsrEndpoint.parse(url, "lfm3-audio-2b")


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8080", "http://localhost:8080/", "http://[::1]:8080"]
)
def test_accepts_loopback(url: str) -> None:
    assert AsrEndpoint.parse(url, "lfm3-audio-2b").base == url.rstrip("/")


def test_refuses_bad_model_and_timeout() -> None:
    with pytest.raises(ConfigError, match="model"):
        AsrEndpoint.parse("http://127.0.0.1:8080", " ")
    with pytest.raises(ConfigError, match="timeout"):
        AsrEndpoint.parse("http://127.0.0.1:8080", "m", 0)


# ---------- the request ----------


def test_request_shape_is_multipart_wav_and_model() -> None:
    with fake_asr(Reply(body=json.dumps({"text": f"  {SECRET}\n"}).encode())) as asr:
        client = AsrClient(AsrEndpoint.parse(asr.url, "lfm3-audio-2b"))
        assert client.transcribe(tone(1000)) == SECRET
        client.close()
    [req] = asr.requests
    assert (req.method, req.path) == ("POST", "/v1/audio/transcriptions")
    assert req.content_type.startswith("multipart/form-data; boundary=")
    form = asr.requests[0].form()
    assert set(form) == {"file", "model"}
    assert form["model"][2] == b"lfm3-audio-2b"
    filename, ctype, wav = form["file"]
    assert (filename, ctype) == ("segment.wav", "audio/wav")
    with wave.open(io.BytesIO(wav)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16_000)
        assert 16_000 <= w.getnframes() < 16_600  # 1 s, plus the resampler's filter tail


def test_ignores_ambient_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    dead = dead_port()
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{dead}")
    monkeypatch.setenv("NO_PROXY", "")
    with fake_asr() as asr:
        client = AsrClient(AsrEndpoint.parse(asr.url, "m"))
        assert client.transcribe(tone(300)) == "hello"
        client.close()
    assert asr.count() == 1


def test_times_out() -> None:
    with fake_asr(Reply(delay_s=2.0)) as asr:
        client = AsrClient(AsrEndpoint.parse(asr.url, "m", timeout_s=0.3))
        started = time.monotonic()
        with pytest.raises(AsrError) as err:
            client.transcribe(tone(300))
        assert err.value.failure is AsrFailure.TIMEOUT
        assert time.monotonic() - started < 1.5
        client.close()


def test_refuses_an_oversized_response() -> None:
    with fake_asr(Reply(body=b'{"text": "' + b"a" * 100_000 + b'"}')) as asr:
        client = AsrClient(AsrEndpoint.parse(asr.url, "m"))
        with pytest.raises(AsrError) as err:
            client.transcribe(tone(300))
        assert err.value.failure is AsrFailure.OVERSIZE
        client.close()


def test_refuses_text_longer_than_the_protocol_allows() -> None:
    long = json.dumps({"text": "a" * (MAX_UTTERANCE_TEXT_BYTES + 1)}).encode()
    with fake_asr(Reply(body=long)) as asr:
        client = AsrClient(AsrEndpoint.parse(asr.url, "m"))
        with pytest.raises(AsrError) as err:
            client.transcribe(tone(300))
        assert err.value.failure is AsrFailure.OVERSIZE
        client.close()


def test_does_not_follow_redirects() -> None:
    redirect = Reply(status=307, body=b"", headers=(("Location", "/elsewhere"),))
    with fake_asr(redirect) as asr:
        client = AsrClient(AsrEndpoint.parse(asr.url, "m"))
        with pytest.raises(AsrError) as err:
            client.transcribe(tone(300))
        assert err.value.failure is AsrFailure.HTTP_STATUS
        client.close()
    assert [r.path for r in asr.requests] == ["/v1/audio/transcriptions"]


@pytest.mark.parametrize(
    ("reply", "failure"),
    [
        (Reply(status=500, body=b"{}"), AsrFailure.HTTP_STATUS),
        (Reply(body=b"not json"), AsrFailure.BAD_RESPONSE),
        (Reply(body=b'{"text": 7}'), AsrFailure.BAD_RESPONSE),
        (Reply(body=b"[]"), AsrFailure.BAD_RESPONSE),
    ],
)
def test_bad_replies_fail_with_a_category(reply: Reply, failure: AsrFailure) -> None:
    with fake_asr(reply) as asr:
        client = AsrClient(AsrEndpoint.parse(asr.url, "m"))
        with pytest.raises(AsrError) as err:
            client.transcribe(tone(300))
        assert err.value.failure is failure
        assert SECRET not in str(err.value)
        client.close()


def test_connection_refused() -> None:
    client = AsrClient(AsrEndpoint.parse(f"http://127.0.0.1:{dead_port()}", "m"))
    with pytest.raises(AsrError) as err:
        client.transcribe(tone(300))
    assert err.value.failure is AsrFailure.CONNECT
    client.close()


# ---------- the engine ----------


def test_engine_decodes_ogg_opus_and_segments() -> None:
    with fake_asr() as asr:
        factory = lfm(asr.url)
        stt = factory.new_session()
        assert stt.source is SttSource.LFM3_AUDIO
        work = []
        pcm = phrases(("tone", 800), ("silence", 1000), ("tone", 800), ("silence", 1000))
        for page in ogg_pages(pcm):
            work += stt.push(AudioChunk(page, 0))
        assert len(work) == 2
        assert all(isinstance(w, Segment) for w in work)
        assert asr.count() == 0  # push never calls the server
        first = work[0]
        assert isinstance(first, Segment)
        assert stt.transcribe(first) == Transcript("hello", first.started_ms, first.ended_ms)
        factory.close()


def test_empty_text_is_no_transcript() -> None:
    with fake_asr(Reply(body=b'{"text": "  "}')) as asr:
        factory = lfm(asr.url)
        segment = Segment(tone(500), 0, 500)
        assert factory.new_session().transcribe(segment) is None
        factory.close()


def test_garbage_audio_stops_the_engine_once() -> None:
    factory = lfm("http://127.0.0.1:9")
    stt = factory.new_session()
    with pytest.raises(SttDecodeError):
        stt.push(AudioChunk(b"not an ogg page" * 4, 0))  # sphn waits for a whole page header
    assert stt.push(AudioChunk(ogg_pages(tone(80))[0], 80)) == []
    factory.close()


# ---------- through the bridge ----------


async def open_client(port: int) -> ClientConnection:
    return await connect(
        f"ws://127.0.0.1:{port}/api/chat", proxy=None, compression=None, max_size=None
    )


async def test_bridge_emits_lfm_utterances_from_the_user_track_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    replies = [f"{SECRET} one", f"{SECRET} two"]
    user = phrases(("tone", 800), ("silence", 1000), ("tone", 800), ("silence", 1000))
    moshi = phrases(("tone", 3000), ("silence", 1000))
    with fake_asr(lambda n: Reply(body=json.dumps({"text": replies[n]}).encode())) as asr:
        factory = lfm(asr.url)
        async with fake_upstream() as up, running_bridge(plain(up.port), factory) as t:
            reader, _writer = await asyncio.open_unix_connection(t.socket_path)
            await eventually(lambda: t.bridge._writer._reader is not None)
            client = await open_client(t.port)
            # Moshi talks first: its voice reaches the client and never the STT.
            moshi_pages = ogg_pages(moshi)
            for page in moshi_pages:
                await up.outbox.put(b"\x01" + page)
            for _ in moshi_pages:
                await asyncio.wait_for(client.recv(), STEP_S)
            user_pages = ogg_pages(user)
            for page in user_pages:
                await client.send(b"\x01" + page)
            for page in user_pages:
                assert await recv(up.received) == b"\x01" + page  # forwarded unchanged
            lines = [await asyncio.wait_for(reader.readline(), STEP_S) for _ in replies]
            got = [decode_line(line) for line in lines]
            assert all(isinstance(u, UserUtterance) for u in got)
            utterances = [u for u in got if isinstance(u, UserUtterance)]
            assert [u.text for u in utterances] == replies
            assert [u.seq for u in utterances] == [1, 2]
            assert {u.source for u in utterances} == {SttSource.LFM3_AUDIO}
            assert utterances[0].started_ms == 0
            assert utterances[1].started_ms > utterances[0].ended_ms
            c = t.bridge.counters
            assert (c.stt_segments, c.utterances_emitted, c.stt_request_errors) == (2, 2, 0)
            assert asr.count() == 2  # two user phrases; Moshi's 3 s of tone sent nothing
            snapshot = json.dumps(c.snapshot())
            await client.close()
        factory.close()
    assert SECRET not in caplog.text
    assert SECRET not in snapshot


async def test_slow_transcription_drops_phrases_and_never_blocks_audio() -> None:
    def tiny(c: BridgeConfig) -> None:
        c.segment_queue = 1
        c.audio_queue = 256  # the test sends 6.6 s of pages at once; a client sends one per 80 ms

    spans: list[tuple[str, int]] = []
    for _ in range(6):
        spans += [("tone", 300), ("silence", 800)]
    with fake_asr(Reply(delay_s=1.0)) as asr:
        factory = lfm(asr.url, timeout_s=5.0)
        async with fake_upstream() as up, running_bridge(plain(up.port), factory, tiny) as t:
            client = await open_client(t.port)
            pages = ogg_pages(phrases(*spans))
            started = time.monotonic()
            for page in pages:
                await client.send(b"\x01" + page)
            for page in pages:
                assert await recv(up.received) == b"\x01" + page
            assert time.monotonic() - started < 1.0, "forwarding waited on transcription"
            c = t.bridge.counters
            await eventually(lambda: c.stt_segments == 6)
            assert c.stt_segments_dropped >= 3  # one in flight, one queued, the rest dropped
            assert c.audio_fork_dropped == 0
            await client.close()
        factory.close()


async def test_transcription_failures_are_counted_and_the_session_goes_on() -> None:
    pcm = phrases(("tone", 500), ("silence", 800), ("tone", 500), ("silence", 800))
    with fake_asr(lambda n: Reply(status=500) if n == 0 else Reply()) as asr:
        factory = lfm(asr.url)
        async with fake_upstream() as up, running_bridge(plain(up.port), factory) as t:
            client = await open_client(t.port)
            for page in ogg_pages(pcm):
                await client.send(b"\x01" + page)
            c = t.bridge.counters
            await eventually(lambda: c.stt_request_errors == 1 and c.utterances_emitted == 1)
            await client.close()
        factory.close()


async def test_undecodable_audio_turns_stt_off_but_keeps_forwarding() -> None:
    factory = lfm("http://127.0.0.1:9")
    async with fake_upstream() as up, running_bridge(plain(up.port), factory) as t:
        client = await open_client(t.port)
        for n in range(5):
            await client.send(b"\x01garbage" + bytes([n]))
        for n in range(5):
            assert await recv(up.received) == b"\x01garbage" + bytes([n])
        c = t.bridge.counters
        await eventually(lambda: c.audio_forked == 5)
        await eventually(lambda: c.stt_decode_errors == 1)
        await client.close()
    factory.close()


def dead_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
