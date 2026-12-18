"""Does Moshi pass on an answer that LFM3 says to it alone? Straight to Moshi's server.

    uv run python evals/handoff/handoff.py --raw evals/raw/<name> [--wording NAME]... [--repeats N]
        [--speed X] [--group GROUP]... [--no-question]

Plays nothing and opens no microphone. It needs Moshi on 8998, and stops if a live Pedro
starts. What was said goes to the raw folder (owner-only, never in git). Prints rates only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import ssl
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
import sphn
from websockets.asyncio.client import connect

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from e2e_run import tts_files  # noqa: E402
from e2e_stack import voiced, wav_pcm  # noqa: E402
from live import pedro_is_live  # noqa: E402
from voice_hear import read_wav, say, words  # noqa: E402

from pedro_bridge.relay import MESSAGE  # noqa: E402
from pedro_bridge.vad import SAMPLE_RATE, Pcm  # noqa: E402
from pedro_voice.speech import LlamaTts  # noqa: E402

FRAME = 1920
FRAME_S = FRAME / SAMPLE_RATE
WORDINGS = {
    "please-tell": "The agent says: {answer} Please tell the user.",
    "tell-user": "Please tell the user this: {answer}",
    "repeat": "Please repeat after me: {answer}",
    "say-exactly": "Say this to me, word for word: {answer}",
    "answer-is": "The answer is: {answer} What is the answer?",
    "can-you-say": MESSAGE,  # the product's
    "plain": "{answer}",
}
ANSWER_WAIT_S = 8.0
DECISION_S = 1.0
"""Between the question and the message, as in the product: the decision and the answer."""
TO_THE_AGENT = re.compile(r"\b(i'll|i will|sure|okay|of course)\b.*\b(tell|let|pass|user|them)\b")
"""For the score only. Nothing at run time matches words."""


@dataclass
class Reply:
    case: str
    group: str
    wording: str
    text: str
    """What Moshi said after the message had ended."""
    over: str
    """What it said while the message was still going on."""
    result: str
    to_agent: bool
    message_s: float
    first_word_s: float | None
    """From the end of the message, in Moshi's own time."""
    wall_s: float


def number_words(text: str) -> set[str]:
    known = {"zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
             "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
             "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
             "eighty", "ninety", "hundred", "thousand", "million"}  # fmt: skip
    return {w for w in words(text) if w in known or w.isdecimal()} - {"one"}


def judge(case: dict[str, Any], text: str) -> str:
    plain = " ".join(words(text)).replace("'", " ")
    there = [bool(re.search(rf"\b({f})\b", plain)) for f in case["facts"]]
    if any(there) and number_words(text) - number_words(f"{case['say']} {case['answer']}"):
        return "changed"
    if all(there):
        return "correct"
    return "left out" if any(there) else "ignored"


def frames(*parts: Pcm) -> list[Pcm]:
    pcm = np.concatenate(parts).astype(np.float32)
    pcm = np.concatenate([pcm, np.zeros(-len(pcm) % FRAME, np.float32)])
    return list(pcm.reshape(-1, FRAME))


def quiet(seconds: float) -> Pcm:
    return np.zeros(int(seconds * SAMPLE_RATE), np.float32)


async def talk(
    url: str, tls: ssl.SSLContext, pcm: list[Pcm], speed: float
) -> tuple[list[tuple[int, str]], Pcm, float]:
    """Send it. Returns Moshi's words, each with the number of its sound frame, and its sound."""
    writer, reader = sphn.OpusStreamWriter(SAMPLE_RATE), sphn.OpusStreamReader(SAMPLE_RATE)
    said: list[tuple[int, str]] = []
    sound: list[Pcm] = []
    begun = asyncio.Event()

    async def listen(ws: Any) -> None:
        samples = 0
        async for message in ws:
            begun.set()
            if message[0] == 1:
                part = reader.append_bytes(message[1:])
                sound.append(part)
                samples += len(part)
                if samples >= (len(pcm) - 2) * FRAME:
                    return
            elif message[0] == 2:
                said.append((samples // FRAME, message[1:].decode(errors="replace")))

    async with connect(url, ssl=tls, proxy=None, compression=None, max_size=None,
                       ping_interval=None) as ws:  # fmt: skip
        listening = asyncio.create_task(listen(ws))
        await asyncio.wait_for(begun.wait(), 20)
        start = time.monotonic()
        for n, frame in enumerate(pcm):
            if speed:
                await asyncio.sleep(max(0.0, start + n * FRAME_S / speed - time.monotonic()))
            if page := bytes(writer.append_pcm(frame)):
                await ws.send(b"\x01" + page)
        await asyncio.wait_for(listening, 60)
        took = time.monotonic() - start
    return said, np.concatenate(sound), took


async def live() -> bool:
    """Looks twice: another check for Pedro has the same words in its command line."""
    if not pedro_is_live():
        return False
    await asyncio.sleep(1)
    return pedro_is_live()


async def main(argv: list[str]) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--wording", action="append", choices=list(WORDINGS))
    parser.add_argument("--group", action="append")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--speed", type=float, default=1.0, help="0: as fast as it goes")
    parser.add_argument("--no-question", action="store_true")
    parser.add_argument("--moshi", default="wss://localhost:8998/api/chat")
    parser.add_argument("--query", default="")
    ca = Path.home() / ".pedro-realtime/moshi/certs/cert.pem"
    args = parser.parse_args(argv)
    tls = ssl.create_default_context(cafile=str(ca))
    cases = json.loads((HERE / "cases.json").read_text())["cases"]
    cases = [c for c in cases if not args.group or c["group"] in args.group]
    args.raw.mkdir(parents=True, exist_ok=True)
    clips = args.raw.parent / "handoff-clips"
    clips.mkdir(exist_ok=True)
    tts = LlamaTts(tts_files())

    async def clip(name: str, text: str, own: bool) -> Pcm:
        path = clips / f"{name}.wav"
        if not path.exists() and own:
            path.write_bytes(await tts.synthesize(text))
        elif not path.exists():
            say(text, "Samantha", path)
        pcm = wav_pcm(path.read_bytes()) if own else read_wav(path.read_bytes())
        first, last = voiced(pcm)
        return pcm[int(first * SAMPLE_RATE) : int(last * SAMPLE_RATE)]

    out: list[Reply] = []
    for wording in args.wording or WORDINGS:
        for case in cases:
            question = await clip(case["id"], case["say"], own=False)
            text = WORDINGS[wording].format(answer=case["answer"])
            message = await clip(f"{case['id']}-{wording}", text, own=True)
            before = [quiet(1.5)] if args.no_question else [quiet(1.5), question, quiet(DECISION_S)]
            for n in range(args.repeats):
                if await live():
                    print("stopped: Pedro is running live", file=sys.stderr)
                    return 2
                pcm = frames(*before, message, quiet(ANSWER_WAIT_S))
                starts = sum(map(len, before)) // FRAME
                ends = starts + len(message) // FRAME
                said, sound, took = await talk(args.moshi + args.query, tls, pcm, args.speed)
                after = [(at, t) for at, t in said if at >= ends]
                reply = "".join(t for _, t in after).strip()
                first = (after[0][0] - ends) * FRAME_S if after else None
                out.append(Reply(
                    case["id"], case["group"], wording, reply,
                    "".join(t for at, t in said if starts <= at < ends).strip(),
                    judge(case, reply), bool(TO_THE_AGENT.search(reply.lower())),
                    len(message) / SAMPLE_RATE, first, took,
                ))  # fmt: skip
                name = f"{case['id']}-{wording}-{n}.wav"
                sphn.write_wav(str(args.raw / name), sound, SAMPLE_RATE)
        show(wording, [r for r in out if r.wording == wording])
        (args.raw / "replies.json").write_text(json.dumps([asdict(r) for r in out], indent=1))
    return 0


def show(wording: str, rows: list[Reply]) -> None:
    share = {k: sum(r.result == k for r in rows) / len(rows) for k in
             ("correct", "changed", "left out", "ignored")}  # fmt: skip
    first = [r.first_word_s for r in rows if r.first_word_s is not None]
    print(
        f"{wording:12} n={len(rows):3} "
        + " ".join(f"{k} {v:4.0%}" for k, v in share.items())
        + f" to agent {sum(r.to_agent for r in rows) / len(rows):4.0%}"
        + f" message {statistics.median(r.message_s for r in rows):.1f}s"
        + (f" first word +{statistics.median(first):.1f}s" if first else ""),
        flush=True,
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
