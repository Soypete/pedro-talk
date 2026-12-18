"""How often does LFM3 hear a sentence in a sound that is none? See README.md.

    uv run python evals/made_up_words/measure.py --stt-url http://127.0.0.1:9932 --out FOLDER

All clips are made here. No microphone, no sound, no brain.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from e2e_stack import phrases, voiced
from live import wait_while_live
from voice_hear import read_wav, say, words

from pedro_bridge.asr import AsrClient, AsrEndpoint
from pedro_bridge.vad import SAMPLE_RATE, Pcm

LENGTHS_S = (0.3, 0.45, 0.6, 0.8)
LEVELS = {"quiet": -38.0, "normal": -28.0, "loud": -16.0}
"""RMS in dB full scale. The bridge listens from -45."""
VOICES = ("Samantha", "Daniel")
TAILS = ("I was thinking about the weekend.", "Let me find the other one.")
SPOKEN = ("Yes.", "How are you?", "Thanks, Pedro.", "What time is it?")


def band(rng: np.random.Generator, n: int, low: float, high: float) -> Pcm:
    """Noise between two frequencies."""
    spectrum = np.fft.rfft(rng.standard_normal(n))
    f = np.fft.rfftfreq(n, 1 / SAMPLE_RATE)
    spectrum[(f < low) | (f > high)] = 0
    return np.fft.irfft(spectrum, n).astype(np.float32)


def sound(kind: str, seconds: float, seed: int) -> Pcm:
    rng = np.random.default_rng(seed)
    n = int(seconds * SAMPLE_RATE)
    if kind == "breath":
        return np.asarray(band(rng, n, 300, 5000) * np.hanning(n), dtype=np.float32)
    if kind == "room noise":
        return band(rng, n, 50, 1200)
    if kind == "clicks":
        out = np.zeros(n, np.float32)
        for at in range(0, n - 720, int(0.11 * SAMPLE_RATE)):
            out[at : at + 720] = rng.standard_normal(720) * np.exp(-np.arange(720) / 120)
        return out
    if kind == "hum":
        t = np.arange(n) / SAMPLE_RATE
        tone = sum(np.sin(2 * np.pi * (110 + 5 * seed) * h * t) / h for h in (1, 2, 3, 4))
        return np.asarray(tone * np.hanning(n), dtype=np.float32)
    raise ValueError(kind)


def at_level(pcm: Pcm, dbfs: float) -> Pcm:
    rms = float(np.sqrt(np.mean(np.square(pcm)))) or 1.0
    return np.asarray(np.clip(pcm * (10 ** (dbfs / 20) / rms), -1, 1), dtype=np.float32)


def clips(folder: Path) -> Iterator[tuple[str, str, float, Pcm]]:
    """``(kind, level, seconds, sound)``."""
    spoken: list[tuple[str, Pcm]] = []
    for kind, texts in (("tail of a word", TAILS), ("real phrase", SPOKEN)):
        for text in texts:
            for voice in VOICES:
                path = folder / f"{len(spoken)}.wav"
                say(text, voice, path)
                pcm = read_wav(path.read_bytes())
                start, end = (int(s * SAMPLE_RATE) for s in voiced(pcm))
                spoken.append((kind, pcm[start:end]))
    for level, dbfs in LEVELS.items():
        for kind in ("breath", "room noise", "clicks", "hum"):
            for seconds in LENGTHS_S:
                for seed in range(3):
                    yield kind, level, seconds, at_level(sound(kind, seconds, seed), dbfs)
        for kind, pcm in spoken:
            if kind == "real phrase":
                yield kind, level, len(pcm) / SAMPLE_RATE, at_level(pcm, dbfs)
            else:
                for seconds in LENGTHS_S:
                    tail = pcm[-int(seconds * SAMPLE_RATE) :]
                    yield kind, level, seconds, at_level(tail, dbfs)


def measure(asr: AsrClient, folder: Path) -> list[dict[str, Any]]:
    rows = []
    for kind, level, seconds, pcm in clips(folder):
        padded = np.concatenate([np.zeros(SAMPLE_RATE // 2, np.float32), pcm])
        wait_while_live()
        heard = [asr.transcribe(p) for p in phrases(padded)]  # what the bridge would send
        rows.append(
            {"kind": kind, "level": level, "seconds": round(seconds, 2), "sent": len(heard),
             "text": " ".join(heard).strip()}
        )  # fmt: skip
    return rows


def table(rows: list[dict[str, Any]]) -> str:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[r["kind"], r["level"]].append(r)
    out = ["| Sound | Level | Clips | Sent to LFM3 | Any words | Two words or more |",
           "|---|---|---:|---:|---:|---:|"]  # fmt: skip
    for (kind, level), group in groups.items():
        count = [len(words(r["text"])) for r in group]
        sent = sum(r["sent"] > 0 for r in group)
        out.append(
            f"| {kind} | {level} | {len(group)} | {sent} | {sum(c > 0 for c in count)}"
            f" | {sum(c > 1 for c in count)} |"
        )
    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stt-url", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if ":9931" in args.stt_url:
        parser.error("9931 is the live LFM3")
    args.out.mkdir(parents=True)
    asr = AsrClient(AsrEndpoint.parse(args.stt_url, "lfm3-audio-2b", timeout_s=30))
    try:
        rows = measure(asr, args.out)
    finally:
        asr.close()
    (args.out / "clips.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (args.out / "report.md").write_text(table(rows))
    print(table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
