"""``pedro-bridge`` command line. Exit code 2 on any refused setting."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from pedro_protocol.ipc import OwnerSocket
from pedro_protocol.private_log import log_text, start_logging

from .asr import AsrClient, AsrEndpoint
from .config import BridgeConfig, Upstream
from .proxy import Bridge
from .result_voice import Approval, ResultVoice
from .stt import FixtureScript, LfmSttFactory, NoStt, SttFactory
from .timings import PHRASE_QUIET_MS
from .tls import listener_context, upstream_client_context
from .vad import VadConfig

logger = logging.getLogger("pedro_bridge")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="pedro-bridge", description=__doc__)
    p.add_argument("--listen-host", default="127.0.0.1")
    p.add_argument("--listen-port", type=int, default=8997)
    p.add_argument("--upstream", default="wss://localhost:8998")
    p.add_argument("--upstream-ca", type=Path, help="Moshi's cert.pem; the only trusted cert")
    p.add_argument("--tls-cert", type=Path)
    p.add_argument("--tls-key", type=Path)
    p.add_argument("--socket", type=Path, required=True, help="owner-only utterance socket")
    p.add_argument("--voice-config", type=Path, help="enable result voice using this voice config")
    p.add_argument("--stt", choices=["none", "fixture", "lfm"], default="none")
    p.add_argument("--stt-fixture", type=Path)
    p.add_argument("--stt-url", default="http://127.0.0.1:8080", help="loopback server, lfm only")
    p.add_argument(
        "--answers",
        choices=["aloud", "through-moshi"],
        default="aloud",
        help="who says an answer in the model's own words: Pedro's voice, or Moshi after Pedro "
        "told it privately (needs --voice-config and routing.send_or_drop)",
    )
    p.add_argument("--stt-model", default="lfm3-audio-2b")
    p.add_argument("--stt-timeout", type=float, default=10.0, help="seconds per phrase")
    p.add_argument(
        "--stt-silence-ms", type=int, default=PHRASE_QUIET_MS, help="quiet that ends a phrase"
    )
    p.add_argument("--stt-max-utterance-ms", type=int, default=15_000)
    p.add_argument("--stt-threshold-dbfs", type=float, default=-45.0, help="speech loudness")
    p.add_argument("--audio-queue", type=int, default=64)
    p.add_argument("--segment-queue", type=int, default=4)
    p.add_argument("--utterance-queue", type=int, default=32)
    return p.parse_args(argv)


def build(args: argparse.Namespace, *, one_voice: bool = False) -> tuple[BridgeConfig, SttFactory]:
    """Turn arguments into a checked config. Raises ``ValueError`` on anything unsafe.
    ``one_voice``: without Moshi, so its address and certificate do not matter."""
    upstream = None
    if not one_voice:
        upstream_tls = upstream_client_context(args.upstream_ca) if args.upstream_ca else None
        upstream = Upstream.parse(args.upstream, upstream_tls)
    config = BridgeConfig(
        listen_host=args.listen_host,
        listen_port=args.listen_port,
        upstream=upstream,
        audio_queue=args.audio_queue,
        segment_queue=args.segment_queue,
        utterance_queue=args.utterance_queue,
    )
    if (args.tls_cert is None) != (args.tls_key is None):
        raise ValueError("--tls-cert and --tls-key go together")
    if args.tls_cert is not None:
        config.listener_ssl = listener_context(args.tls_cert, args.tls_key)
    else:
        logger.warning("no --tls-cert: serving plain ws://")
    config.validate()
    stt: SttFactory
    if args.stt == "none":
        stt = NoStt()
    elif args.stt == "fixture":
        if args.stt_fixture is None:
            raise ValueError("--stt fixture needs --stt-fixture")
        stt = FixtureScript.load(args.stt_fixture)
    else:
        endpoint = AsrEndpoint.parse(args.stt_url, args.stt_model, args.stt_timeout)
        vad = VadConfig(
            threshold_dbfs=args.stt_threshold_dbfs,
            silence_gap_ms=args.stt_silence_ms,
            max_utterance_ms=args.stt_max_utterance_ms,
        )
        stt = LfmSttFactory(AsrClient(endpoint), vad)
    return config, stt


async def serve(
    config: BridgeConfig,
    stt: SttFactory,
    socket_path: Path,
    result_voice: ResultVoice | None = None,
) -> dict[str, int]:
    bridge = Bridge(config, stt, OwnerSocket.bind(socket_path), result_voice)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await bridge.start()
    logger.info("ready; Ctrl-C to stop")
    try:
        await stop.wait()
    finally:
        await bridge.stop()
    return bridge.counters.snapshot()


def main(argv: list[str] | None = None) -> int:
    start_logging()
    # httpx logs one INFO line per transcription request; the bridge's counters cover it.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args = parse_args(argv)
    try:
        voice = None
        keys = None
        if not args.voice_config:
            config, stt = build(args)
        else:
            if args.stt != "lfm":
                raise ValueError("--voice-config requires --stt lfm for pause detection")
            from pedro_voice.approval import ApprovalGate
            from pedro_voice.config import VoiceConfig, key_name
            from pedro_voice.confirmation import StoreConfirmation
            from pedro_voice.conversation import ConversationLog
            from pedro_voice.devices import PynputKeys, SoundDeviceSpeaker
            from pedro_voice.speech import LlamaTts, PhraseCache
            from pedro_worker.config import WorkerConfig

            from .level import Leveled

            voice_config = VoiceConfig.load(args.voice_config)
            worker = WorkerConfig.load(voice_config.worker_config)
            if worker.debug.conversation_log:
                log_text()
            one_voice = worker.routing.one_voice
            if one_voice and args.answers == "through-moshi":
                raise ValueError("routing.one_voice has no Moshi for --answers through-moshi")
            config, stt = build(args, one_voice=one_voice)
            if one_voice:
                logger.info("one voice: Moshi's server is not used")
            if worker.utterance_socket != args.socket.expanduser():
                raise ValueError("--socket must match the worker utterance_socket")
            if voice_config.tts is None:
                raise ValueError("voice config needs tts")
            config.max_sessions = 1
            try:
                import sounddevice as sd

                keys = PynputKeys(
                    voice_config.keys.push_to_talk,
                    voice_config.keys.confirm,
                    voice_config.keys.only_in,
                )
            except ImportError as exc:
                raise ValueError(
                    "result voice and approval keys need the extra: uv sync --extra live"
                ) from exc
            # Only the output: the Moshi client owns the microphone.
            info = sd.query_devices(voice_config.output_device, "output")
            logger.info("audio output: %s (%s Hz)", info["name"], info["default_samplerate"])
            log = ConversationLog.of(worker)
            voice = ResultVoice(
                worker,
                PhraseCache(Leveled(LlamaTts(voice_config.tts))),
                SoundDeviceSpeaker(voice_config.output_device),
                None,
                Approval(
                    ApprovalGate(window_s=voice_config.timing.approval_window_s),
                    StoreConfirmation(worker),
                    keys,
                    confirm_key=voice_config.keys.confirm is not None,
                    talk_key=key_name(voice_config.keys.push_to_talk),
                ),
                log,
                through_moshi=args.answers == "through-moshi",
            )
            keys.start()
        try:
            counters = asyncio.run(serve(config, stt, args.socket, voice))
        finally:
            if keys is not None:
                keys.stop()
            if isinstance(stt, LfmSttFactory):
                stt.close()
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"pedro-bridge: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(counters), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
