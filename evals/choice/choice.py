"""Does the model choose well between a job, an answer and nothing? Text only.

    uv run python evals/choice/choice.py tune|heldout|new|date|chat <worker config> [repeats]

It sends the product's own request. ``tune`` and ``heldout`` are the cases of ``evals/gate``,
with the labels of 2026-12-07 (README.md); ``new`` is ``cases.json`` and
``date`` is ``date.json``. ``chat`` is ``chat.json``, only for ``routing.one_voice``: with it, the
other suites expect an answer to small talk. Prints ids, not words.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from live import wait_while_live  # noqa: E402

from pedro_worker.answers import Exchange  # noqa: E402
from pedro_worker.config import WorkerConfig  # noqa: E402
from pedro_worker.model import OpenAICompatibleModel  # noqa: E402
from pedro_worker.send_or_drop import Choice  # noqa: E402

JOB, ANSWER, CHAT, DROP = Choice.JOB, Choice.ANSWER, Choice.CHAT, Choice.DROP
GATE_KINDS = {"general_question": {ANSWER}, "chat_follow_up": {ANSWER}}
GATE_IDS = {
    "t-small-talk-3": {ANSWER},  # a joke
    "t-small-talk-7": {ANSWER},  # "say something"
    "h-joke": {ANSWER},
    # A question about Pedro itself is small talk, and a question. Both are fine.
    "t-small-talk-6": {ANSWER, DROP},
    "h-bored-desk": {ANSWER, DROP},
    "h-fav-season": {ANSWER, DROP},
}
ONE_VOICE_IDS = {
    "t-small-talk-6": {ANSWER, CHAT},
    "h-bored-desk": {ANSWER, CHAT},
    "h-fav-season": {ANSWER, CHAT},
    "c-follow-5": {CHAT},
    "c-talk-3": {CHAT},
    # Said to Pedro or to nobody: a person could not tell either.
    "c-follow-6": {CHAT, DROP},
    "c-talk-1": {CHAT, DROP},
    "c-talk-2": {CHAT, DROP},
    "c-date-10": {CHAT, DROP},
}
MARKS = {"requests dropped": 0.05, "other speech taken": 0.10, "job and answer mixed up": 0.05}
ONE_VOICE_MARKS = {**MARKS, "small talk dropped": 0.10, "small talk taken for something else": 0.10}
MAX_MEDIAN_MS = 500


def allowed(case: dict[str, Any], *, one_voice: bool = False) -> set[Choice]:
    """What the owner decided on 2026-12-07, and for one voice on 2026-12-08. The gate's SEND
    is a job."""
    if one_voice and case["id"] in ONE_VOICE_IDS:
        return ONE_VOICE_IDS[case["id"]]
    if one_voice and case.get("kind") == "small_talk" and case["id"] not in GATE_IDS:
        return {CHAT}
    if case["id"] in GATE_IDS:
        return GATE_IDS[case["id"]]
    if case.get("kind") in GATE_KINDS:
        return GATE_KINDS[case["kind"]]
    return {JOB if case["label"] == "SEND" else Choice(case["label"])}


def load(suite: str) -> list[dict[str, Any]]:
    own = {"new": HERE / "cases.json", "date": HERE / "date.json", "chat": HERE / "chat.json"}
    path = own.get(suite, HERE.parent / "gate" / f"{suite}.json")
    cases: list[dict[str, Any]] = json.loads(path.read_text())
    return cases


def mistake(want: set[Choice], said: Choice) -> str | None:
    if said in want:
        return None
    if CHAT in want:
        return "small talk dropped" if said is DROP else "small talk taken for something else"
    if said is DROP:
        return "requests dropped"
    return "other speech taken" if want == {DROP} else "job and answer mixed up"


async def main(suite: str, config: str, repeats: str = "3") -> int:
    cases = load(suite)
    given = WorkerConfig.load(Path(config))
    one_voice = given.routing.one_voice
    if suite == "chat" and not one_voice:
        raise SystemExit("chat needs a config with routing.one_voice")
    model = OpenAICompatibleModel(given.model, one_voice=one_voice)
    marks = ONE_VOICE_MARKS if one_voice else MARKS
    wrong: dict[str, list[str]] = {name: [] for name in marks}
    wants = {c["id"]: allowed(c, one_voice=one_voice) for c in cases}
    times: list[float] = []
    for number in range(int(repeats) + 1):  # the first pass only fills the server's cache
        for case in cases[:1] if number == 0 else cases:
            said = case["context"]
            last = Exchange(said["owner"], said["pedro"]) if said else None
            wait_while_live()
            start = time.perf_counter()
            choice = await model.choose(case["text"], last)
            if number == 0:
                continue
            times.append((time.perf_counter() - start) * 1000)
            if name := mistake(wants[case["id"]], choice):
                wrong[name].append(f"{case['id']} {choice}")
    await model.aclose()
    others = sum(w == {DROP} for w in wants.values()) * int(repeats)
    small_talk = sum(CHAT in w for w in wants.values()) * int(repeats)
    requests = len(cases) * int(repeats) - others - small_talk
    median = statistics.median(times)
    passed = median < MAX_MEDIAN_MS
    print(f"{suite}, {len(cases)} cases x {repeats}")
    for name, most in marks.items():
        total = others if name == "other speech taken" else requests
        total = small_talk if name.startswith("small talk") else total
        rate = len(wrong[name]) / total if total else 0.0
        passed = passed and rate <= most
        print(f"  {name}: {len(wrong[name])}/{total} ({rate:.1%}, mark {most:.0%})")
    print(f"  median {median:.0f} ms (mark {MAX_MEDIAN_MS} ms), slowest {max(times):.0f} ms")
    for name, ids in wrong.items():
        for line in dict.fromkeys(ids):
            print(f"  {name} {ids.count(line)}x: {line}")
    print("  PASS" if passed else "  FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(*sys.argv[1:])))
