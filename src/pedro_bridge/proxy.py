"""The fast loop: forward every message unchanged, fork a copy of client audio.

Forward first, copy second. The copy goes into a bounded queue with
``put_nowait``; when the queue is full the copy is dropped and counted. No
code on the forwarding path waits for speech-to-text or the worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import itertools
import logging
import os
import time
from functools import partial
from http import HTTPStatus

from websockets.asyncio.client import ClientConnection, connect
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from pedro_face.feed import configured_publisher
from pedro_protocol import UserUtterance, decode_line, encode_line
from pedro_protocol.ipc import LineWriter, OwnerSocket, offer
from pedro_voice.conversation import Turn
from pedro_worker.transcript import utc_now

from .asr import AsrError
from .config import BridgeConfig, ConfigError
from .counters import Counters
from .moshi import (
    CHAT_PATH,
    MoshiKind,
    PedroState,
    Who,
    forwardable_to_upstream,
    kind_of,
    pedro_state,
)
from .moshi_sound import MoshiSound
from .moshi_words import MoshiWords
from .relay import MoshiEar
from .result_voice import ResultVoice
from .stt import AudioChunk, LfmStt, Stt, SttDecodeError, SttFactory, Transcript
from .vad import Segment


class NoRedirectConnect(connect):
    """connect() that never follows a redirect.

    The bridge promises loopback only: one upstream address, chosen from config.
    websockets follows a 3xx handshake answer to the Location address, which could
    move the session to any host. Refusing the redirect surfaces it as a failed
    connect: the client gets the normal "upstream unavailable" close.
    """

    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


logger = logging.getLogger(__name__)

UPSTREAM_UNAVAILABLE = "upstream unavailable"
"""Close reason when ``moshi-backend`` cannot be reached."""

UPSTREAM_ENDED = "upstream ended"
STATE_POLL_S = 0.04
"""Without Moshi's stream, how often the client may hear of a change."""
"""Close reason when ``moshi-backend`` went away without a close frame."""

MAX_PATH_AND_QUERY = 2048
CLOSE_INTERNAL_ERROR = 1011
CLOSE_GRACE_S = 1.0
# Close codes that only describe a missing close frame; never sent on the wire.
_NOT_SENDABLE = frozenset({1005, 1006, 1015})

_session_seq = itertools.count(1)


class Bridge:
    """A running bridge. ``await start()``, then ``await stop()``."""

    def __init__(
        self,
        config: BridgeConfig,
        stt: SttFactory,
        socket: OwnerSocket,
        result_voice: ResultVoice | None = None,
    ) -> None:
        config.validate()
        if config.upstream is None and result_voice is None:
            raise ConfigError("without Moshi the bridge needs a voice of its own")
        self.face = configured_publisher()
        self.result_voice = result_voice
        self.config = config
        self.counters = Counters()
        self._stt = stt
        self._writer = LineWriter(socket, self.counters.writer)
        self._lines: asyncio.Queue[bytes] = asyncio.Queue(maxsize=config.utterance_queue)
        self._server: Server | None = None
        self._writer_task: asyncio.Task[None] | None = None
        self._active = 0

    @property
    def port(self) -> int:
        assert self._server is not None, "bridge not started"
        return int(next(iter(self._server.sockets)).getsockname()[1])

    async def start(self) -> None:
        await self._writer.start()
        self._writer_task = asyncio.create_task(self._write_lines())
        if self.result_voice:
            self.result_voice.face = self.face
            self.result_voice.start()
        self._server = await serve(
            self._handle,
            self.config.listen_host,
            self.config.listen_port,
            ssl=self.config.listener_ssl,
            process_request=self._check_request,
            max_size=self.config.max_message_bytes,
            compression=None,
            server_header=None,
            # Keepalive pings to the client stay on (websockets' default, 20 s): they
            # find a client that vanished. Kyutai's Python client (aiohttp, autoping on)
            # and browsers answer pings below the application. Only moshi-backend
            # can't take them; see the upstream connect below.
        )
        logger.info("bridge listening on port %d", self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        if self._writer_task is not None:
            self._writer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._writer_task
        await self._writer.close()
        if self.result_voice:
            await self.result_voice.close()

    async def _write_lines(self) -> None:
        while True:
            line = await self._lines.get()
            event = decode_line(line)
            if self.result_voice and isinstance(event, UserUtterance):
                self.result_voice.reserve(event)
            before = self._writer.counters.sent
            await self._writer.write(line)
            if self.result_voice and isinstance(event, UserUtterance):
                self.result_voice.delivered(event, self._writer.counters.sent > before)

    def _check_request(self, conn: ServerConnection, request: Request) -> Response | None:
        # A web page in a browser on this machine reaches loopback too, and a browser
        # always sends an Origin header on the upgrade. Our clients and Kyutai's Python
        # client send none: an Origin means a page, refused before any session exists.
        # The header's value is never logged.
        if request.headers.get("Origin") is not None:
            self.counters.browser_origin_refused += 1
            logger.warning("refused a WebSocket upgrade that carried an Origin header")
            return conn.respond(HTTPStatus.FORBIDDEN, "origin refused\n")
        host = conn.remote_address[0] if conn.remote_address else ""
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            logger.warning("refused a non-loopback peer")
            return conn.respond(HTTPStatus.FORBIDDEN, "loopback only\n")
        if request.path.split("?", 1)[0] != CHAT_PATH:
            return conn.respond(HTTPStatus.NOT_FOUND, "not found\n")
        if len(request.path) > MAX_PATH_AND_QUERY:
            return conn.respond(HTTPStatus.REQUEST_URI_TOO_LONG, "too long\n")
        if self._active >= self.config.max_sessions:
            self.counters.sessions_refused += 1
            return conn.respond(HTTPStatus.SERVICE_UNAVAILABLE, "session limit\n")
        return None

    async def _handle(self, client: ServerConnection) -> None:
        self._active += 1
        try:
            await self._session(client)
        finally:
            self._active -= 1

    async def _session(self, client: ServerConnection) -> None:
        self.counters.sessions += 1
        session_id = f"s-{os.getpid():x}-{next(_session_seq)}"
        started = time.monotonic()
        moshi = self.config.upstream
        upstream: ClientConnection | None = None
        # request.path holds the client's path and query (Moshi's sampling
        # settings). It is forwarded, never logged.
        assert client.request is not None
        try:
            if moshi:
                upstream = await NoRedirectConnect(
                    moshi.base + client.request.path,
                    ssl=moshi.tls,
                    server_hostname=moshi.host if moshi.tls else None,
                    proxy=None,  # websockets honours HTTPS_PROXY by default; never for loopback.
                    # No keepalive pings. websockets pings every 20 s by default, and
                    # moshi-backend (stream_both.rs, recv loop) reads every frame's data,
                    # pings included, as a Moshi message: a ping's random first byte is
                    # "unexpected msg type" and the session ends. Kyutai's client never pings.
                    ping_interval=None,
                    compression=None,
                    max_size=self.config.max_message_bytes,
                    open_timeout=self.config.upstream_connect_timeout_s,
                    user_agent_header=None,
                )
        except Exception as exc:  # refused, unreachable, timed out or a bad handshake
            self.counters.upstream_connect_failures += 1
            logger.warning("upstream connect failed (%s)", type(exc).__name__)
            await client.close(CLOSE_INTERNAL_ERROR, UPSTREAM_UNAVAILABLE)
            return

        if self.result_voice:
            self.result_voice.session_start(session_id)
            if self.result_voice.through_moshi:
                self.result_voice.ear = MoshiEar(time.monotonic)
        audio: asyncio.Queue[AudioChunk] = asyncio.Queue(maxsize=self.config.audio_queue)
        stt_task = asyncio.create_task(
            self._run_stt(self._stt.new_session(), audio, session_id, started)
        )
        to_upstream = asyncio.create_task(
            self._client_to_upstream(client, upstream, audio, started)
        )
        to_client = asyncio.create_task(
            self._upstream_to_client(upstream, client, session_id)
            if upstream
            else self._tell_state(client)
        )
        done, pending = await asyncio.wait(
            {to_upstream, to_client}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError, ConnectionClosed):
                await task
        # Both directions can finish together; the upstream side says why.
        ending = to_client.result() if to_client in done else to_upstream.result()
        if self.result_voice:
            self.result_voice.session_end(session_id)
        stt_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stt_task
        if ending in ("upstream_closed", "upstream_failed"):
            self.counters.upstream_ended_sessions += 1
        if upstream:
            await asyncio.wait_for(_quiet_close(upstream), CLOSE_GRACE_S * 2)
        await asyncio.wait_for(_quiet_close(client), CLOSE_GRACE_S * 2)
        logger.info(
            "session %s ended: %s after %ds", session_id, ending, int(time.monotonic() - started)
        )

    async def _client_to_upstream(
        self,
        client: ServerConnection,
        upstream: ClientConnection | None,
        audio: asyncio.Queue[AudioChunk],
        started: float,
    ) -> str:
        counters = self.counters
        ear = self.result_voice.ear if self.result_voice else None
        try:
            async for message in client:
                if isinstance(message, str) or not forwardable_to_upstream(message):
                    # Moshi ends the session on text frames and unknown kinds.
                    counters.client_messages_refused += 1
                    continue
                counters.client_messages += 1
                audible = kind_of(message) is MoshiKind.AUDIO
                # A private message takes the microphone's place for Moshi, never for STT below.
                for part in ear.hear(message) if ear and audible else [message]:
                    if upstream is None:
                        break
                    try:
                        await upstream.send(part)
                    except ConnectionClosed:
                        return "upstream_failed"
                if kind_of(message) is MoshiKind.AUDIO:
                    chunk = AudioChunk(
                        message[1:],
                        int((time.monotonic() - started) * 1000),
                        self.result_voice is not None and self.result_voice.push_to_talk,
                    )

                    def dropped() -> None:
                        counters.audio_fork_dropped += 1
                        if self.result_voice:
                            self.result_voice.invalidate_activity()

                    if offer(audio, chunk, dropped):
                        counters.audio_forked += 1
        except ConnectionClosed:
            return "client_gone"
        # The client sent a close frame: pass its code and reason upstream.
        code, reason = client.close_code, client.close_reason or ""
        if upstream and code is not None and code not in _NOT_SENDABLE:
            with contextlib.suppress(ConnectionClosed):
                await upstream.close(code, reason)
        return "client_closed"

    async def _tell_state(self, client: ServerConnection) -> str:
        """All that a client gets without Moshi: whether Pedro speaks, for the microphone."""
        assert self.result_voice is not None
        told = None
        try:
            while True:
                if (state := self.result_voice.moshi_state()) is not told:
                    told = state
                    await client.send(pedro_state(state))
                for line in self._shown(client):
                    await client.send(line)
                await asyncio.sleep(STATE_POLL_S)
        except ConnectionClosed:
            return "client_gone"

    def _shown(self, client: ServerConnection) -> list[bytes]:
        """What the owner's terminal shows. It can have email in it, so a web page, which can
        connect to this machine too, gets nothing: a browser always sends an ``Origin``."""
        lines = self.result_voice.take_lines() if self.result_voice else []
        if lines and client.request is not None and "Origin" in client.request.headers:
            return []
        return lines

    async def _upstream_to_client(
        self, upstream: ClientConnection, client: ServerConnection, session_id: str
    ) -> str:
        words = sound = None
        if self.result_voice:
            words = MoshiWords(
                self.result_voice.log, session_id, clock=time.monotonic, wall=utc_now,
                show=partial(self.result_voice.show, Who.MOSHI),
            )  # fmt: skip
            sound = self.result_voice.moshi = MoshiSound(time.monotonic, words.said)
        try:
            return await self._forward(upstream, client, words, sound)
        finally:
            if sound:
                sound.close()
            if words:
                words.flush()

    async def _forward(
        self,
        upstream: ClientConnection,
        client: ServerConnection,
        words: MoshiWords | None,
        sound: MoshiSound | None,
    ) -> str:
        if self.face:
            self.face.offer("moshi_reset", None)
        told = PedroState.NORMAL
        try:
            async for message in upstream:
                self.counters.upstream_messages += 1
                # Moshi streams all the time, so the client hears of a change at once.
                state = self.result_voice.moshi_state() if self.result_voice else told
                kind = kind_of(message) if isinstance(message, bytes) else None
                send = [message]
                fading = sound is not None and sound.playing and state is not PedroState.NORMAL
                if self.result_voice and sound and words and isinstance(message, bytes):
                    words.tick()
                    if kind is MoshiKind.TEXT:
                        sound.words(message[1:].decode(errors="replace"))
                        send = []  # the client gets it as a line, if it was heard
                    elif kind is MoshiKind.AUDIO:
                        gate, since = self.result_voice.moshi_gate(), self.result_voice.moshi_since
                        send = [*sound.take(message, gate, since)]
                if state is not told and not (fading and kind is not MoshiKind.AUDIO):
                    told = state
                    # Moshi's last sound fades out before the client hears that it is muted.
                    send.insert(len(send) if fading else 0, pedro_state(state))
                for part in [*send, *self._shown(client)]:
                    try:
                        await client.send(part)
                    except ConnectionClosed:
                        return "client_gone"
                    if self.face and isinstance(part, bytes) and kind_of(part) is MoshiKind.AUDIO:
                        self.face.offer("moshi", part[1:])
        except ConnectionClosed:
            pass
        if self.face:
            self.face.offer("stop", None)
        code, reason = upstream.close_code, upstream.close_reason or ""
        if code is None or code in _NOT_SENDABLE:
            await client.close(CLOSE_INTERNAL_ERROR, UPSTREAM_ENDED)
            return "upstream_failed"
        # Moshi's 360 s session limit arrives here: the client sees Moshi's close unchanged.
        await client.close(code, reason)
        return "upstream_closed"

    async def _run_stt(
        self, stt: Stt, audio: asyncio.Queue[AudioChunk], session_id: str, started: float
    ) -> None:
        """Stage 1 (decode, cut phrases) feeds stage 2 (transcribe) through a bounded queue."""
        counters = self.counters
        segments: asyncio.Queue[Segment] = asyncio.Queue(maxsize=self.config.segment_queue)
        emitter = _Emitter(self, session_id, stt)
        transcriber = asyncio.create_task(self._run_transcriber(stt, segments, emitter, started))

        def segment_dropped() -> None:
            counters.stt_segments_dropped += 1

        try:
            while True:
                chunk = await audio.get()
                # A slow engine blocks only this task's thread, never forwarding.
                try:
                    work = await asyncio.to_thread(stt.push, chunk)
                except SttDecodeError:
                    counters.stt_decode_errors += 1
                    if self.result_voice:
                        self.result_voice.invalidate_activity()
                    logger.warning("session %s: user audio did not decode; STT off", session_id)
                    continue
                if self.result_voice and isinstance(stt, LfmStt):
                    behind = time.monotonic() - started - chunk.at_ms / 1000
                    self.result_voice.activity(
                        session_id, stt.busy or behind > 0.3, speaking=stt.busy, talking=stt.talking
                    )
                for item in work:
                    if isinstance(item, Segment):
                        counters.stt_segments += 1
                        if self.result_voice:
                            last = item.ended_ms if item.arrived_ms is None else item.arrived_ms
                            self.result_voice.phrase_ended(
                                session_id, item.ended_ms, started + last / 1000
                            )
                        offer(segments, item, segment_dropped)
                    else:
                        emitter.emit(item)
        finally:
            transcriber.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await transcriber

    async def _run_transcriber(
        self, stt: Stt, segments: asyncio.Queue[Segment], emitter: _Emitter, started: float
    ) -> None:
        counters = self.counters
        while True:
            segment = await segments.get()
            asked = time.monotonic()
            voice = self.result_voice
            try:
                transcript = await asyncio.to_thread(stt.transcribe, segment)
            except AsrError as exc:
                if voice:
                    voice.phrase_settled(emitter.session_id, segment.ended_ms)
                counters.stt_request_errors += 1
                # The category is a closed set; the response body is never logged.
                logger.warning("transcription failed: %s", exc.failure.value)
                continue
            if transcript is None:
                if voice:
                    voice.phrase_settled(emitter.session_id, segment.ended_ms)
                counters.stt_transcripts_empty += 1
                continue
            stt_ms = round((time.monotonic() - asked) * 1000)
            answers = voice.approver.turn if voice and voice.approver else Turn()
            # An answer to a read-back goes to the approval gate, never to the worker.
            if voice and await voice.heard(transcript, started):
                voice.phrase_settled(emitter.session_id, segment.ended_ms)
                voice.log_heard(transcript, emitter.session_id, started, answers, stt_ms)
                continue
            seq = emitter.emit(transcript)
            if voice:
                turn = Turn(session_id=emitter.session_id, seq=seq)
                voice.log_heard(transcript, emitter.session_id, started, turn, stt_ms)


class _Emitter:
    """Numbers one session's transcripts and offers them to the worker's socket."""

    def __init__(self, bridge: Bridge, session_id: str, stt: Stt) -> None:
        self._bridge = bridge
        self.session_id = session_id
        self._source = stt.source
        self._seq = 0

    def emit(self, transcript: Transcript) -> int:
        counters = self._bridge.counters
        self._seq += 1
        counters.utterances_emitted += 1
        voice = self._bridge.result_voice
        line = encode_line(
            UserUtterance(
                session_id=self.session_id,
                seq=self._seq,
                started_ms=transcript.started_ms,
                ended_ms=transcript.ended_ms,
                text=transcript.text,
                source=self._source,
                unheard=voice.unheard(self.session_id, self._seq) if voice else (),
            )
        )

        def dropped() -> None:
            counters.utterances_dropped_queue_full += 1

        offer(self._bridge._lines, line, dropped)
        return self._seq


async def _quiet_close(conn: ClientConnection | ServerConnection) -> None:
    with contextlib.suppress(ConnectionClosed, OSError):
        await conn.close()
