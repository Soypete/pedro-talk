"""Compare the typed and spoken results of one voice run, stage by stage.

Reads what ``run-voice.sh`` wrote (``heard.jsonl``, ``routing/benchmark.json``,
``worker-loop.json``) and writes ``report.md``. A failed spoken case is put down to one
stage, by comparing it with the typed run of the same case:

* ``no answer``: the brain's server failed in at least one run, so the case is not a
  measure of the brain;
* ``hearing``: the typed text passes and the words heard differ (or nothing was heard);
* ``routing``: the typed text fails too, so better hearing would not be enough;
* ``routing (same words)``: the typed text passes, and the words heard are the same:
  only spelling, case or punctuation differs, and the brain reacts to it.

The reports are committed, so they never quote a transcript or the brain. What was heard is
in the run's raw folder: ``heard.jsonl``.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from answered import EXIT_INVALID, LOOP_UNANSWERED, unanswered
from voice_hear import Heard, load_cases, read_heard

HEARING = "hearing"
NO_ANSWER = "no answer"
ERRORED_RUN = re.compile(r"(?:^|; )(?:repeat \d+/\d+: )?error: ")
"""How the runner writes a run that got no answer, among a case's reasons."""
ROUTING = "routing"
SAME_WORDS = "routing (same words)"


@dataclass(frozen=True)
class Result:
    passed: int
    runs: int
    reason: str

    broken: int = 0
    """Runs in which the brain's server gave no answer."""

    @property
    def ok(self) -> bool:
        return self.passed == self.runs


def stage(typed: Result, spoken: Result, heard: Heard) -> str:
    """Why a spoken case failed; empty when it passed."""
    if spoken.ok:
        return ""
    if not heard.transcript:
        return HEARING
    if spoken.broken:
        return NO_ANSWER
    if not typed.ok:
        return ROUTING
    return HEARING if heard.wer > 0 else SAME_WORDS


def once(reason: str) -> str:
    """The runner repeats a reason per repeat ("repeat 1/3: ..."); keep each one once."""
    parts = re.split(r"(?:^|; )repeat \d+/\d+: ", reason)
    return "; ".join(dict.fromkeys(p for p in parts if p))


def suite_results(benchmark: dict[str, Any]) -> dict[str, Result]:
    """The v1 suites' cases by id (typed ``case``, spoken ``case.voice``)."""
    return {
        c["id"]: Result(
            c["passed_runs"], c["runs"], once(c["reason"]), len(ERRORED_RUN.findall(c["reason"]))
        )
        for suite in benchmark["results"]
        for c in suite["cases"]
    }


def loop_results(document: dict[str, Any]) -> dict[str, Result]:
    out = {}
    for row in document["typed"] + document["spoken"]:
        reasons = [f for run in row["observed"] for f in run["failures"]]
        reason = "; ".join(dict.fromkeys(reasons))
        out[row["id"]] = Result(
            row["passed_runs"],
            row["runs"],
            reason,
            sum(run["reason"] in LOOP_UNANSWERED for run in row["observed"]),
        )
    return out


def percent(passed: int, runs: int) -> str:
    return f"{passed}/{runs} ({passed / runs:.0%})" if runs else "-"


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def spoken_result(results: dict[str, Result], h: Heard) -> Result:
    """No transcript means no utterance: wrong, unless the case is a stray sound."""
    if h.variant in results:
        return results[h.variant]
    runs = results[h.case].runs
    silent_ok = not h.error and any(
        c["id"] == h.case and c.get("loop", {}).get("may_be_silent") for c in load_cases()["cases"]
    )
    return Result(runs if silent_ok else 0, runs, "" if silent_ok else "no transcript")


def compare(name: str, results: dict[str, Result], heard: list[Heard]) -> list[str]:
    """The typed-vs-spoken table by group, the rate per voice, and every failure."""
    heard = [h for h in heard if h.case in results]
    spoken = {h.variant: spoken_result(results, h) for h in heard}

    def row(label: str, clips: list[Heard]) -> str:
        typed = [results[c] for c in dict.fromkeys(h.case for h in clips)]
        said = [spoken[h.variant] for h in clips]
        stages = Counter(
            s for h in clips if (s := stage(results[h.case], spoken[h.variant], h))
        )
        why = ", ".join(f"{s} {n}" for s, n in sorted(stages.items())) or "-"
        typed_rate = percent(sum(r.passed for r in typed), sum(r.runs for r in typed))
        spoken_rate = percent(sum(r.passed for r in said), sum(r.runs for r in said))
        wer = statistics.mean(h.wer for h in clips)
        return f"| {label} | {typed_rate} | {spoken_rate} | {wer:.1%} | {why} |"

    head = ["| | Typed | Spoken | Mean WER | Failed clips by stage |", "|---|---:|---:|---:|---|"]
    lines = [f"## {name}", "", *head]
    for group in dict.fromkeys(h.group for h in heard):
        lines.append(row(group, [h for h in heard if h.group == group]))
    lines.append(row("**all**", heard))
    for voice in dict.fromkeys(h.voice for h in heard):
        lines.append(row(f"voice: {voice}", [h for h in heard if h.voice == voice]))
    lines += ["", f"### {name}: every failure", ""]
    lines += ["| Case | Stage | WER | Reason |", "|---|---|---:|---|"]
    for case in dict.fromkeys(h.case for h in heard):
        if not results[case].ok:
            why = NO_ANSWER if results[case].broken else ROUTING
            lines.append(f"| {case} (typed) | {why} | | {cell(results[case].reason)} |")
    for h in heard:
        why = stage(results[h.case], spoken[h.variant], h)
        if why:
            reason = h.error or spoken[h.variant].reason
            lines.append(f"| {h.variant} | {why} | {h.wer:.0%} | {cell(reason)} |")
    return [*lines, ""]


def spread(label: str, values: Iterable[float]) -> str:
    v = sorted(values)
    if not v:
        return f"| {label} | 0 | - | - | - |"
    p95 = v[math.ceil(0.95 * len(v)) - 1]  # nearest rank
    return f"| {label} | {len(v)} | {statistics.median(v):.0f} | {p95:.0f} | {v[-1]:.0f} |"


def latency(out: Path) -> list[str]:
    """Every request on its own, not a mean over repeats. The runner goes through the typed
    suite, then the spoken one, one request at a time, so the trace is in that order."""
    heard = read_heard(out / "heard.jsonl")
    benchmark = json.loads((out / "routing" / "benchmark.json").read_text())
    trace = [json.loads(x) for x in (out / "routing" / "routing.jsonl").read_text().splitlines()]
    first = [t["ms"] for t in trace if "ms" in t]
    typed = benchmark["results"][0]["total"]
    loop = json.loads((out / "worker-loop.json").read_text())
    whole = [run["model_ms"] for row in loop["typed"] + loop["spoken"] for run in row["observed"]]
    return [
        "| | Requests | Median | p95 | Max |",
        "|---|---:|---:|---:|---:|",
        spread("speech-to-text", (h.stt_ms for h in heard)),
        spread("first step, typed", first[:typed]),
        spread("first step, spoken", first[typed:]),
        spread("whole request (model time)", whole),
    ]


def versus(out: Path, other: Path) -> str:
    """Two runs of the same cases, group by group."""
    runs = [other, out]
    names = [json.loads((r / "routing" / "benchmark.json").read_text())["model"] for r in runs]
    heard = [read_heard(r / "heard.jsonl") for r in runs]
    same = [(h.variant, h.transcript) for h in heard[0]] == [
        (h.variant, h.transcript) for h in heard[1]
    ]
    lines = [f"# {names[0]} and {names[1]} on the same voice cases", ""]
    lines += [f"Both runs heard the same transcripts: {'yes' if same else 'NO'}.", ""]
    for name, run in zip(names, runs, strict=True):
        lines += [f"{name}: {validity(run)[0]}", ""]
    parts = (("First step (v1 suites)", "suite"), ("Whole request (loop scorer)", "loop"))
    for title, load in parts:
        results = [
            suite_results(json.loads((r / "routing" / "benchmark.json").read_text()))
            if load == "suite"
            else loop_results(json.loads((r / "worker-loop.json").read_text()))
            for r in runs
        ]
        lines += [f"## {title}", ""]
        head = [f"{n} {kind}" for kind in ("typed", "spoken") for n in names]
        lines += [f"| | {' | '.join(head)} |", "|---|---:|---:|---:|---:|"]
        groups = list(dict.fromkeys(h.group for h in heard[0] if h.case in results[0]))
        for group in [*groups, None]:
            cells = []
            for spoken in (False, True):
                for clips, got in zip(heard, results, strict=True):
                    ids = {
                        h.variant if spoken else h.case: h
                        for h in clips
                        if h.case in got and group in (None, h.group)
                    }
                    rows = [spoken_result(got, h) if spoken else got[i] for i, h in ids.items()]
                    cells.append(percent(sum(r.passed for r in rows), sum(r.runs for r in rows)))
            lines.append(f"| {group or '**all**'} | {' | '.join(cells)} |")
        lines.append("")
    for name, run in zip(names, runs, strict=True):
        lines += [f"## Latency, {name} (ms)", "", *latency(run), ""]
    return "\n".join(lines)


def failed_calls(out: Path) -> tuple[int, int]:
    """Failed model calls in the first step and in the loop scorer. Any makes the run invalid."""
    loop = loop_results(json.loads((out / "worker-loop.json").read_text()))
    return unanswered(out / "routing"), sum(r.broken for r in loop.values())


def validity(out: Path) -> list[str]:
    first, loop = failed_calls(out)
    if not first + loop:
        return ["Valid run: the brain answered every request."]
    return [
        f"**INVALID RUN: {first + loop} model calls failed** ({first} in the first step, {loop} in "
        "the loop scorer). They are not answers of the brain. Do not use these scores; run again."
    ]


def report(out: Path) -> str:
    heard = read_heard(out / "heard.jsonl")
    benchmark = json.loads((out / "routing" / "benchmark.json").read_text())
    suite = suite_results(benchmark)
    loop = loop_results(json.loads((out / "worker-loop.json").read_text()))
    phrases = {h.case: h.text for h in heard}
    exact = sum(h.wer == 0 for h in heard)
    lines = [
        f"# Voice evals: {benchmark['model']}",
        "",
        *validity(out),
        "",
        "Written by `evals/voice_report.py`. Counts are runs; the typed and spoken versions of a",
        "case have the same expectation. Stages are defined in that file.",
        "",
        f"- {len(phrases)} phrases, {len(heard)} clips; {exact} heard word for word.",
        "",
        *compare("First step (agentware.eval-suite.v1)", suite, heard),
    ]
    if loop:
        lines += compare("Whole request (worker-loop scorer, not a v1 suite)", loop, heard)
    lines += [
        "## Latency (ms)",
        "",
        *latency(out),
        "",
        "## Word error rate per phrase",
        "",
        "Edit distance over words, after lower-casing, dropping punctuation and writing 0 to 20",
        "as words.",
        "",
    ]
    voices = list(dict.fromkeys(h.voice for h in heard))
    lines += [f"| Case | Said | {' | '.join(voices)} |", f"|---|---|{'---:|' * len(voices)}"]
    for case, text in phrases.items():
        rates = {h.voice: h.wer for h in heard if h.case == case}
        lines.append(f"| {case} | {text} | {' | '.join(f'{rates[v]:.0%}' for v in voices)} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("out", type=Path, help="a run's raw folder, evals/raw/<run>")
    parser.add_argument("--against", type=Path, help="another one: also write compare.md")
    args = parser.parse_args(argv)
    (args.out / "report.md").write_text(report(args.out))
    if args.against is not None:
        (args.out / "compare.md").write_text(versus(args.out, args.against))
    print(f"wrote {args.out / 'report.md'}")
    if sum(failed_calls(args.out)):
        print(validity(args.out)[0], file=sys.stderr)
        return EXIT_INVALID
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
