"""``pedro-voice --config voice.json`` runs the local voice loop.

``--check`` validates the voice config, the worker config it points at and the
brain host, prints a summary and exits without touching audio. Exit code 2 on
a refused config.

Start the worker first (``pedro-worker --config <worker.json>``): the worker
config chooses the brain, Qwen on pedrogpt or GLM on the Sparks.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import logging
import signal
import sys
from pathlib import Path

from pedro_bridge.asr import AsrClient, AsrEndpoint
from pedro_bridge.config import ConfigError as BridgeConfigError
from pedro_face.feed import configured_publisher
from pedro_protocol.private_log import log_text, start_logging
from pedro_worker.config import ConfigError as WorkerConfigError
from pedro_worker.config import WorkerConfig

from .approval import ApprovalGate
from .brain import Brain, BrainError, check_brain
from .capture import Segmenter
from .config import ConfigError, FrontEnd, VoiceConfig, key_name
from .confirmation import StoreConfirmation
from .conversation import ConversationLog
from .link import SocketLink
from .loop import FIXED_PHRASES, VoiceLoop
from .speech import LfmTranscriber, LlamaTts, PhraseCache, TtsError

logger = logging.getLogger("pedro_voice")

MOSHI_NOT_BUILT = (
    "Moshi full-duplex mode is not built in Step 09. Run Step 04a's pedro-bridge "
    "in front of Kyutai's moshi-backend for full duplex; with "
    "--voice-config it reads held requests back and takes the same push-to-talk yes."
)


class LiveDepsMissing(RuntimeError):
    pass


def summary(config: VoiceConfig, worker: WorkerConfig, brain: Brain) -> dict[str, object]:
    return {
        "front_end": config.front_end.value,
        "brain_host": brain.host,
        "brain_model": brain.model,
        "stt_url": config.stt.url,
        "tts": "llama-tts" if config.tts is not None else None,
        "approval_window_s": config.timing.approval_window_s,
        "push_to_talk_key": config.keys.push_to_talk,
        "confirm_key": config.keys.confirm,
        "requests_need_push_to_talk": config.requests_need_push_to_talk,
        "conversation_log": worker.conversation_log is not None,
    }


async def run_live(config: VoiceConfig, worker: WorkerConfig, brain: Brain) -> dict[str, int]:
    try:
        import sounddevice as sd

        from .devices import PynputKeys, SoundDeviceMic, SoundDeviceSpeaker

        keys = PynputKeys(config.keys.push_to_talk, config.keys.confirm, config.keys.only_in)
        for kind, selected in (("input", config.input_device), ("output", config.output_device)):
            info = sd.query_devices(selected, kind)
            logger.info("audio %s: %s (%s Hz)", kind, info["name"], info["default_samplerate"])
    except ImportError as exc:
        raise LiveDepsMissing("live audio needs the extra: uv sync --extra live") from exc
    log = ConversationLog.of(worker)
    assert config.tts is not None
    endpoint = AsrEndpoint.parse(config.stt.url, config.stt.model, config.stt.timeout_s)
    transcriber = LfmTranscriber(AsrClient(endpoint))
    tts = PhraseCache(LlamaTts(config.tts))
    logger.info("synthesizing %d fixed phrases with llama-tts", len(FIXED_PHRASES))
    await tts.warm(FIXED_PHRASES)
    link = SocketLink(worker)
    await link.start()
    loop = VoiceLoop(
        face=configured_publisher(),
        link=link,
        confirmation=StoreConfirmation(worker),
        transcriber=transcriber,
        tts=tts,
        speaker=SoundDeviceSpeaker(config.output_device),
        keys=keys,
        segmenter=Segmenter(config.vad.to_vad()),
        gate=ApprovalGate(window_s=config.timing.approval_window_s),
        timing=config.timing,
        brain_host=brain.spoken,
        confirm_key=config.keys.confirm is not None,
        talk_key=key_name(config.keys.push_to_talk),
        requests_need_push_to_talk=config.requests_need_push_to_talk,
        log=log,
    )
    stop = asyncio.Event()
    running = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        running.add_signal_handler(sig, stop.set)
    keys.start()
    logger.info(
        "ready: hold %s to talk or approve; brain %s (%s); Ctrl-C to stop",
        config.keys.push_to_talk,
        brain.host,
        brain.model,
    )
    try:
        await loop.run(SoundDeviceMic(config.input_device), stop)
    finally:
        keys.stop()
        transcriber.close()
        with contextlib.suppress(OSError):
            await link.close()
    return dataclasses.asdict(loop.counters)


def main(argv: list[str] | None = None) -> int:
    start_logging()
    parser = argparse.ArgumentParser(prog="pedro-voice", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--front-end", choices=[f.value for f in FrontEnd])
    parser.add_argument("--check", action="store_true", help="validate and print a summary")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        config = VoiceConfig.load(args.config)
        if args.front_end is not None:
            config = config.model_copy(update={"front_end": FrontEnd(args.front_end)})
        worker = WorkerConfig.load(config.worker_config)
        if worker.debug.conversation_log:
            log_text()
        brain = check_brain(worker, give_up_s=config.timing.give_up_s)
    except (ConfigError, WorkerConfigError, BrainError, OSError) as exc:
        print(f"pedro-voice: {exc}", file=sys.stderr)
        return 2
    if config.front_end is FrontEnd.MOSHI:
        print(f"pedro-voice: {MOSHI_NOT_BUILT}", file=sys.stderr)
        return 2
    if worker.routing.send_or_drop:
        print(
            "pedro-voice: routing.send_or_drop is for Moshi mode only: nobody else answers chat",
            file=sys.stderr,
        )
        return 2
    if args.check:
        print(json.dumps(summary(config, worker, brain), indent=2))
        return 0
    if config.tts is None:
        print(
            "pedro-voice: tts is required to run live (see config.voice.example.json)",
            file=sys.stderr,
        )
        return 2
    try:
        counters = asyncio.run(run_live(config, worker, brain))
    except (BridgeConfigError, TtsError, LiveDepsMissing, OSError) as exc:
        print(f"pedro-voice: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(counters), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
