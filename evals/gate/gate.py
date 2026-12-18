"""Can a small model tell a request for Pedro's assistant (SEND) from everything else (DROP)?

    python evals/gate/gate.py tune|heldout lfm3|qwen http://127.0.0.1:<port> [repeats]

An experiment, not product code: see README.md. It waits while Pedro runs live or the voice
evals use the same servers. One failed call makes the run invalid: no numbers, exit 1.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
MODELS = {"lfm3": "lfm3-audio-2b", "qwen": "qwen3.8-27b"}
MARKS = (("SEND", "real requests missed", 0.05), ("DROP", "other speech sent on", 0.10))
MAX_MEDIAN_MS = 500
"""The pass mark in README.md. Set before any model was run: do not move it."""
LIVE = r"bin/pedro-(worker|voice|bridge)( |$)|-m pedro_face( |$)"
EVALS = r"evals/(voice_loop|voice_hear|worker_router)\.py"
BUSY = {"lfm3": rf"{LIVE}|{EVALS}.*:9932", "qwen": rf"{LIVE}|{EVALS}|evals/run-voice\.sh"}
"""Wait for a live Pedro, and for voice evals on the same server."""


def wait_while_busy(name: str) -> None:
    while (code := subprocess.run(["pgrep", "-qf", BUSY[name]], check=False).returncode) == 0:  # noqa: S603, S607
        time.sleep(5)
    if code != 1:
        raise RuntimeError(f"pgrep exited {code}: cannot tell whether Pedro is running")


def heard(case: dict[str, Any]) -> dict[str, str]:
    said = case["context"]
    before = (
        f"Owner said before: {said['owner']}\nPedro answered: {said['pedro']}\n" if said else ""
    )
    return {"role": "user", "content": f"{before}Heard{' now' if said else ''}: {case['text']}"}


def messages(case: dict[str, Any]) -> list[dict[str, str]]:
    """The prompt, the examples as earlier turns, and what was heard."""
    turns = [{"role": "system", "content": (HERE / "prompt.txt").read_text().strip()}]
    for example in json.loads((HERE / "examples.json").read_text()):
        turns += [heard(example), {"role": "assistant", "content": example["label"]}]
    return [*turns, heard(case)]


def ask(url: str, name: str, case: dict[str, Any]) -> tuple[str, float]:
    """SEND or DROP, and the milliseconds it took. Raises on anything else."""
    body = {
        "model": MODELS[name],
        "messages": messages(case),
        "temperature": 0,
        "max_tokens": 8,
        "grammar": 'root ::= "SEND" | "DROP"',
        "chat_template_kwargs": {"enable_thinking": False},
    }
    request = urllib.request.Request(  # noqa: S310 - loopback only, checked in main
        f"{url}/v1/chat/completions",
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    wait_while_busy(name)
    start = time.perf_counter()
    with urllib.request.urlopen(request, timeout=30) as reply:  # noqa: S310
        said = json.load(reply)["choices"][0]["message"]["content"].strip()
    if said not in ("SEND", "DROP"):
        raise ValueError(f"not SEND or DROP: {said[:40]!r}")
    return said, (time.perf_counter() - start) * 1000


def main(suite: str, name: str, url: str, repeats: str = "3") -> None:
    if not url.startswith("http://127.0.0.1:") or url.endswith(":9931"):
        raise SystemExit("the server must be http://127.0.0.1:<port>, and not port 9931")
    cases = json.loads((HERE / f"{suite}.json").read_text())
    ask(url, name, cases[0])  # not counted: the server caches the prompt
    wrong: dict[str, list[str]] = {"SEND": [], "DROP": []}
    times = []
    for _ in range(int(repeats)):  # whole passes, so no case finds itself in the cache
        for case in cases:
            said, ms = ask(url, name, case)
            times.append(ms)
            if said != case["label"]:
                wrong[case["label"]].append(case["id"])
    print(f"{name}, {suite}, {len(cases)} cases x {repeats}")
    passed = statistics.median(times) < MAX_MEDIAN_MS
    for label, error, most in MARKS:
        total = sum(c["label"] == label for c in cases) * int(repeats)
        rate = len(wrong[label]) / total
        passed = passed and rate <= most
        print(f"  {error}: {len(wrong[label])}/{total} ({rate:.1%}, mark {most:.0%})")
    print(f"  median latency: {statistics.median(times):.0f} ms (mark {MAX_MEDIAN_MS} ms)")
    print(f"  {'PASS' if passed else 'FAIL'}")
    for case in cases:
        if times_wrong := wrong[case["label"]].count(case["id"]):
            print(f"  {case['label']} wrong {times_wrong}x {case['id']}: {case['text']}")


if __name__ == "__main__":
    main(*sys.argv[1:])
