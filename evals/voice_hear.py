"""Speak the voice cases, let LFM3 hear them, and write the eval suites.

    case text -> macOS ``say`` (several voices) -> WAV -> the bridge's own ``AsrClient``
    -> the transcript LFM3 really returned -> ``agentware.eval-suite.v1`` suites

``voice_cases.json`` is the sidecar: the spoken text, the voices and the expectations.
The suite schema has no field for audio, so nothing about it goes into a suite. Two
suites are written with the same expectations per case:

* ``typed.suite.json``: the case text itself, as if it had been heard perfectly;
* ``spoken.suite.json``: one case per phrase and voice, with the real transcript.

``heard.jsonl`` records every clip: transcript, word error rate, speech-to-text time.
Audio is written to ``evals/audio/`` (git-ignored) and made again on every run. Nothing
is played. Run it through ``evals/run-voice.sh``.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np
from build_routing_suite import build, render, user_message
from live import wait_while_live

from pedro_agents.registry import agent_names, load_registry
from pedro_bridge.asr import AsrClient, AsrEndpoint, AsrError
from pedro_bridge.vad import SAMPLE_RATE, Pcm

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "evals" / "voice_cases.json"
AUDIO = ROOT / "evals" / "audio"
TTS_TIMEOUT_S = 60

Synthesize = Callable[[str, str, Path], None]
"""``(text, voice name, WAV path)``: the seam the offline tests replace."""
Transcribe = Callable[[Pcm], str]


@dataclass(frozen=True)
class Heard:
    """One clip and what speech-to-text made of it."""

    case: str
    group: str
    voice: str
    text: str
    transcript: str
    """Empty when nothing was heard; ``error`` then says why, if speech-to-text failed."""
    error: str
    wer: float
    stt_ms: int
    audio_ms: int
    audio_sha256: str

    @property
    def variant(self) -> str:
        return f"{self.case}.{self.voice}"


def load_cases(path: Path = CASES) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text())
    return data


# Word error rate ----------------------------------------------------------------

_NUMBERS = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty",
)  # fmt: skip


def words(text: str) -> list[str]:
    """Lower case, no punctuation, and 0..20 and ``+`` as words, so "3 PM" and "three p.m."
    are the same speech. Contractions are not expanded: "what's" for "what is" counts."""
    text = text.lower().replace("\u2019", "'").replace("+", " plus ")
    text = re.sub(r"\b([ap])\.\s?m\b\.?", r"\1m", text)
    text = re.sub(r"(\d)([a-z])", r"\1 \2", text)
    found = re.findall(r"[a-z0-9']+", text)
    return [_NUMBERS[int(w)] if w.isdecimal() and int(w) <= 20 else w for w in found]


def word_error_rate(said: str, heard: str) -> float:
    """Word-level edit distance over the number of words said. Can exceed 1."""
    ref, hyp = words(said), words(heard)
    row = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        previous, row[0] = row[0], i
        for j, h in enumerate(hyp, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (r != h))
    return row[-1] / max(1, len(ref))


# Text to speech -----------------------------------------------------------------


def say(text: str, voice: str, out: Path) -> None:
    """macOS ``say`` to a file: 24 kHz mono 16-bit, the rate ``AsrClient`` takes."""
    binary = shutil.which("say")
    if binary is None:
        raise RuntimeError("`say` not found: the voice evals need macOS")
    subprocess.run(  # noqa: S603 - fixed binary, argument list, text from the cases file
        [binary, "-v", voice, "-o", str(out), "--file-format=WAVE",
         f"--data-format=LEI16@{SAMPLE_RATE}", "--", text],
        check=True, timeout=TTS_TIMEOUT_S, stdin=subprocess.DEVNULL,
    )  # fmt: skip


def check_voices(names: list[str]) -> None:
    """``say`` must have every voice: a missing one must not become another voice."""
    binary = shutil.which("say")
    if binary is None:
        raise RuntimeError("`say` not found: the voice evals need macOS")
    listing = subprocess.run(  # noqa: S603 - fixed argument list
        [binary, "-v", "?"], check=True, capture_output=True, text=True, timeout=TTS_TIMEOUT_S
    ).stdout
    installed = {re.split(r"\s{2,}|\s[a-z]{2}_", line)[0] for line in listing.splitlines()}
    missing = [n for n in names if n not in installed]
    if missing:
        raise RuntimeError(f"`say` has no voice {missing}: install it in System Settings")


def read_wav(data: bytes) -> Pcm:
    """A 24 kHz mono 16-bit WAV as the float PCM the bridge works on."""
    with wave.open(io.BytesIO(data)) as w:
        shape = (w.getnchannels(), w.getsampwidth(), w.getframerate())
        if shape != (1, 2, SAMPLE_RATE):
            raise ValueError(f"expected 24 kHz mono 16-bit, got {shape}")
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    return (samples / 32768.0).astype(np.float32)


# Hearing ------------------------------------------------------------------------


def hear(
    data: dict[str, Any], synthesize: Synthesize, transcribe: Transcribe, audio: Path
) -> list[Heard]:
    audio.mkdir(parents=True, exist_ok=True)
    heard = []
    for case in data["cases"]:
        for voice in data["voices"]:
            path = audio / f"{case['id']}.{voice['id']}.wav"
            synthesize(case["text"], voice["say"], path)
            raw = path.read_bytes()
            pcm = read_wav(raw)
            transcript, error = "", ""
            t0 = time.monotonic()
            try:
                transcript = transcribe(pcm)
            except AsrError as exc:
                error = exc.failure.value
            heard.append(
                Heard(
                    case=case["id"],
                    group=case["group"],
                    voice=voice["id"],
                    text=case["text"],
                    transcript=transcript,
                    error=error,
                    wer=round(word_error_rate(case["text"], transcript), 4),
                    stt_ms=int((time.monotonic() - t0) * 1000),
                    audio_ms=len(pcm) * 1000 // SAMPLE_RATE,
                    audio_sha256=hashlib.sha256(raw).hexdigest(),
                )
            )
    return heard


# Suites -------------------------------------------------------------------------


def suites(data: dict[str, Any], heard: list[Heard]) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(typed, spoken)``: the routing suite's prompt and tools, and these cases. A clip
    with no transcript is left out (the worker would never get an utterance); the
    report counts it as a failure of hearing."""
    agents = agent_names(load_registry(ROOT / "agents.json"))
    base = {k: v for k, v in build().items() if k != "cases"}
    expect = {c["id"]: c["expect"] for c in data["cases"]}

    def case(case_id: str, transcript: str, source: str) -> dict[str, Any]:
        prompt = user_message(transcript, agents)
        return {"id": case_id, "prompt": prompt, "expect": expect[source]}

    typed = [case(c["id"], c["text"], c["id"]) for c in data["cases"]]
    spoken = [case(h.variant, h.transcript, h.case) for h in heard if h.transcript]
    return (
        {**base, "suite": "pedro-voice.typed", "cases": typed},
        {**base, "suite": "pedro-voice.spoken", "cases": spoken},
    )


def read_heard(path: Path) -> list[Heard]:
    return [Heard(**json.loads(line)) for line in path.read_text().splitlines()]


def main(argv: list[str]) -> int:
    os.umask(0o077)  # transcripts and audio: owner-only
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--stt-url", required=True, help="LFM3 server, http://127.0.0.1:<port>")
    parser.add_argument("--stt-model", default="lfm3-audio-2b")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", action="append", help="only this case id (repeatable)")
    args = parser.parse_args(argv)
    data = load_cases()
    if args.case:
        unknown = set(args.case) - {c["id"] for c in data["cases"]}
        if unknown:
            parser.error(f"unknown case id(s): {sorted(unknown)}")
        data["cases"] = [c for c in data["cases"] if c["id"] in args.case]
    check_voices([v["say"] for v in data["voices"]])
    client = AsrClient(AsrEndpoint.parse(args.stt_url, args.stt_model, timeout_s=30))

    def say_when_idle(text: str, voice: str, out: Path) -> None:
        wait_while_live()  # before the clip, so not in the speech-to-text time
        say(text, voice, out)

    try:
        heard = hear(data, say_when_idle, client.transcribe, AUDIO)
    finally:
        client.close()
    if not any(h.transcript for h in heard):
        print("voice_hear: speech-to-text returned nothing for every clip", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "heard.jsonl").write_text(
        "".join(json.dumps(asdict(h), ensure_ascii=False) + "\n" for h in heard)
    )
    typed, spoken = suites(data, heard)
    (args.out / "typed.suite.json").write_text(render(typed))
    (args.out / "spoken.suite.json").write_text(render(spoken))
    print(f"heard {len(heard)} clips of {len(data['cases'])} phrases")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
