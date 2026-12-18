"""Small live checks. Nothing they hear is saved.

pedro_checks.py permissions   what macOS allows this terminal; asks for nothing
pedro_checks.py key           does Pedro see the talk key
pedro_checks.py mic VOICE     is the microphone in voice.json loud enough, and what does LFM3 hear
pedro_checks.py lfm MODELS URL  LFM3 says a sentence into a file and listens to it
"""

from __future__ import annotations

import asyncio
import ctypes
import difflib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

SENTENCE = "Good morning. The garden gate is open, and the train leaves at seven."
MIC_S = 5


def permissions() -> dict[str, str]:
    """macOS gives these to the terminal app, so run it in the one you will use."""
    import objc  # type: ignore[import-untyped,unused-ignore]

    io = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    io.IOHIDCheckAccess.argtypes = [ctypes.c_uint32]
    io.IOHIDCheckAccess.restype = ctypes.c_uint32
    keys = {0: "allowed", 1: "BLOCKED", 2: "not asked yet"}.get(io.IOHIDCheckAccess(1), "unknown")
    names: dict[str, Any] = {}
    objc.loadBundle("AVFoundation", names, "/System/Library/Frameworks/AVFoundation.framework")
    status = names["AVCaptureDevice"].authorizationStatusForMediaType_("soun")
    mic = {0: "not asked yet", 1: "BLOCKED", 2: "BLOCKED", 3: "allowed"}.get(status, "unknown")
    return {"Microphone": mic, "Input Monitoring": keys}


def key_test() -> bool:
    from pedro_voice.devices import PynputKeys

    print("Input Monitoring:", permissions()["Input Monitoring"])
    keys = {
        "space bar": PynputKeys("space", None),
        "right Option key": PynputKeys("alt_r", None),
    }
    for k in keys.values():
        k.start()
    print("Hold the space bar for a second, then the right Option key. 15 seconds...")
    seen = dict.fromkeys(keys, False)
    end = time.monotonic() + 15
    while time.monotonic() < end and not all(seen.values()):
        for name, k in keys.items():
            if k.held and not seen[name]:
                seen[name] = True
                print(f"  {name}: works")
        time.sleep(0.02)
    for name, ok in seen.items():
        if not ok:
            print(f"  {name}: NOT seen")
    if not seen["space bar"]:
        print(
            "Allow your terminal app in System Settings > Privacy & Security > Input Monitoring, "
            "quit the terminal app, open it and try again."
        )
    return seen["space bar"]


def hear(url: str, pcm: Any) -> str:
    """What LFM3 understands, through the code that Pedro uses."""
    from pedro_bridge.asr import AsrClient, AsrEndpoint

    client = AsrClient(AsrEndpoint.parse(url, "lfm3-audio-2b", 60))
    try:
        return client.transcribe(pcm)
    finally:
        client.close()


async def _record(device: str) -> Any:
    import numpy as np

    from pedro_voice.devices import SoundDeviceMic

    blocks: list[Any] = []
    end = time.monotonic() + MIC_S
    frames = SoundDeviceMic(device).frames()
    async for pcm, _ in frames:
        blocks.append(pcm)
        if time.monotonic() >= end:
            break
    return np.concatenate(blocks)


def mic_test(voice_json: Path) -> bool:
    import numpy as np

    voice = json.loads(voice_json.read_text())
    device, limit = voice["input_device"], voice["vad"]["threshold_dbfs"]
    print("Microphone permission:", permissions()["Microphone"])
    print(f"Say a sentence into {device!r}. {MIC_S} seconds...")
    pcm = asyncio.run(asyncio.wait_for(_record(device), MIC_S + 10))
    blocks = [b for b in np.array_split(pcm, MIC_S * 20) if len(b)]
    loud = max(20 * float(np.log10(max(float(np.sqrt(np.mean(b**2))), 1e-6))) for b in blocks)
    print(f"loudest: {loud:.0f} dB. Pedro hears speech above {limit} dB.")
    if loud <= -100:
        print("That is complete silence: the microphone is muted, or macOS blocks it.")
    elif loud < limit + 6:
        print("Too quiet: come closer, or turn the input up in System Settings > Sound.")
    else:
        from pedro_bridge.asr import AsrError

        try:
            print("LFM3 heard:", hear(voice["stt"]["url"], pcm))
        except AsrError:
            print("LFM3 is not running, so there is no text (make lfm-start). The level is fine.")
        return True
    return False


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower().replace("7", "seven"))


def lfm_test(models: Path, url: str) -> bool:
    from pedro_voice.config import TtsConfig
    from pedro_voice.devices import decode_wav, resample
    from pedro_voice.speech import LlamaTts

    tts = TtsConfig(
        model=models / "LFM3-Audio-2B-Q4_K_M.gguf", mmproj=models / "mmproj-LFM3-Audio-2B-Q8_0.gguf"
    )
    began = time.monotonic()
    pcm, rate = decode_wav(asyncio.run(LlamaTts(tts).synthesize(SENTENCE)))
    said = time.monotonic()
    heard = hear(url, resample(pcm, rate, 24_000))
    done = time.monotonic()
    same = difflib.SequenceMatcher(None, words(SENTENCE), words(heard)).ratio()
    print(f"said ({said - began:.1f} s):  {SENTENCE}")
    print(f"heard ({done - said:.1f} s): {heard}")
    print(f"same words: {same:.0%}")
    return same >= 0.85


def main(args: list[str]) -> None:
    match args:
        case ["permissions"]:
            for name, state in permissions().items():
                print(f"{name}: {state}")
            return
        case ["key"]:
            ok = key_test()
        case ["mic", voice]:
            ok = mic_test(Path(voice))
        case ["lfm", models, url]:
            ok = lfm_test(Path(models), url)
        case _:
            sys.exit(__doc__)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main(sys.argv[1:])
