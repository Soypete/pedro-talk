"""Does Moshi remember a private introduction at the start of a session, and for how long?

    uv run python evals/handoff/intro.py --raw evals/raw/<name> [--repeats N]

LFM3 tells Moshi its name and the day. After some quiet, the owner's voice asks for one of them.
The control gets no introduction. Straight to Moshi's server, like ``handoff.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import ssl
import sys
from pathlib import Path

from handoff import FRAME, HERE, frames, live, quiet, talk

sys.path.insert(0, str(HERE.parent))

from e2e_run import tts_files
from e2e_stack import voiced, wav_pcm
from voice_hear import read_wav, say

from pedro_bridge.vad import SAMPLE_RATE, Pcm
from pedro_voice.speech import LlamaTts

INTRO = "Your name is Pedro. You are friendly. Today is Thursday, the twelfth of March."
QUESTIONS = {"name": ("What is your name?", r"\bpedro\b"),
             "day": ("What day is it today?", r"\bthursday\b")}  # fmt: skip
AFTER_S = (5.0, 30.0, 90.0)
REPLY_S = 6.0


def cut(pcm: Pcm) -> Pcm:
    first, last = voiced(pcm)
    return pcm[int(first * SAMPLE_RATE) : int(last * SAMPLE_RATE)]


async def main(argv: list[str]) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--moshi", default="wss://localhost:8998/api/chat")
    args = parser.parse_args(argv)
    ca = Path.home() / ".pedro-realtime/moshi/certs/cert.pem"
    tls = ssl.create_default_context(cafile=str(ca))
    args.raw.mkdir(parents=True, exist_ok=True)
    intro = cut(wav_pcm(await LlamaTts(tts_files()).synthesize(INTRO)))
    asked = {}
    for name, (text, _) in QUESTIONS.items():
        path = args.raw / f"{name}.wav"
        say(text, "Samantha", path)
        asked[name] = cut(read_wav(path.read_bytes()))
    plans = [(True, s) for s in AFTER_S] + [(False, AFTER_S[0])]
    rows = []
    for told, after in plans:
        for name, (_, wanted) in QUESTIONS.items():
            right = 0
            for _ in range(args.repeats):
                if await live():
                    print("stopped: Pedro is running live", file=sys.stderr)
                    return 2
                before = [quiet(1.5), *([intro] if told else []), quiet(after), asked[name]]
                pcm = frames(*before, quiet(REPLY_S))
                said, _, _ = await talk(args.moshi, tls, pcm, 0)
                ends = sum(map(len, before)) // FRAME
                reply = "".join(t for at, t in said if at >= ends).strip()
                ok = re.search(wanted, reply.lower()) is not None
                right += ok
                rows.append({"intro": told, "after_s": after, "asked": name, "right": ok,
                             "reply": reply})  # fmt: skip
            how = "introduction" if told else "no introduction"
            print(f"{how}, {after:.0f} s later, {name}: {right}/{args.repeats}", flush=True)
            (args.raw / "replies.json").write_text(json.dumps(rows, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
