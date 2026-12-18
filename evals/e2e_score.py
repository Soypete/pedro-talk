"""Score one end-to-end run: what each turn did against its case, and the pass mark.

Deterministic: no model judges anything. Every reason names a check and never quotes what was
heard or said, because the scores are committed and transcripts are not.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from voice_hear import word_error_rate, words

CHECKS = (
    "heard", "tool", "outcome", "unchanged", "spoken", "silent", "line", "order", "turns",
    "moshi", "settled",
)  # fmt: skip
STRAY = "not for Pedro"
"""The group of speech that must get silence when Pedro is the only voice."""


@dataclass(frozen=True)
class Seen:
    """What one turn did. Raw: it holds what was heard and said, so it is never committed."""

    heard: tuple[str, ...] = ()
    outcomes: tuple[str, ...] = ()
    reads: tuple[str, ...] = ()
    """Reads that ran."""
    calls: tuple[tuple[str, dict[str, Any]], ...] = ()
    """Valid tool calls the brain asked for."""
    held: tuple[tuple[str, dict[str, Any]], ...] = ()
    """Changes that now wait for a yes, with their arguments."""
    approval: tuple[str, ...] = ()
    items: tuple[str, ...] = ()
    """Active workflows and reminders after the turn, by kind."""
    items_before: tuple[str, ...] = ()
    said: tuple[str, ...] = ()
    """Pedro's sentences as text."""
    replies: int = 0
    """Results of this turn that were heard, whole or in part."""
    said_heard: tuple[str, ...] = ()
    """The captured sound of each, transcribed again."""
    finished: bool = True
    """Every sentence played to its end."""
    moshi: str = "normal"
    moshi_flows: bool = True
    moshi_leaked: int = 0
    """Moshi's audio messages that reached the client while it was muted."""
    settled: bool = True
    latency_s: float | None = None
    """From the last sound of the owner to the first sound of Pedro's answer."""
    lines_after_s: tuple[float, ...] = ()
    """From the last sound of the owner to each "Let me look at your email.", which is no answer."""
    line_alone: bool = True
    """Neither Moshi nor the answer was heard during it."""
    quiet_after_s: float | None = None
    """From the last sound of the owner until Moshi was muted. Below 0: while the owner talked."""
    moshi_after_s: float | None = None
    """From the last sound of the owner to the first that the owner hears of Moshi."""


ONES = [
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty",
]  # fmt: skip
ORDINALS = [
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth",
    "tenth", "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth",
    "seventeenth", "eighteenth", "nineteenth",
]  # fmt: skip


def today(pattern: str, now: datetime) -> str:
    """``<weekday>``, ``<month>``, ``<day>`` and ``<hour>`` as they may sound at ``now``."""
    day = now.day
    if day < 20:
        named = [ORDINALS[day - 1], ONES[day]]
    elif day % 10:
        tens = "twenty" if day < 30 else "thirty"
        named = [f"{tens} {ORDINALS[day % 10 - 1]}", f"{tens} {ONES[day % 10]}"]
    else:
        named = ["twentieth", "twenty"] if day == 20 else ["thirtieth", "thirty"]
    # "A quarter to five" is right at 4:45.
    hours = {now.hour, now.hour % 12 or 12, now.hour % 12 + 1}
    clock = [w for h in hours for w in (str(h), ONES[h] if h <= 20 else str(h))]
    for name, words_for in {
        "<weekday>": [f"{now:%A}".lower()],
        "<month>": [f"{now:%B}".lower()],
        "<day>": [*named, str(day)],
        "<hour>": clock,
    }.items():
        pattern = pattern.replace(name, rf"\b({'|'.join(words_for)})\b")
    return pattern


def plain(texts: Iterable[str]) -> str:
    return " ".join(w for t in texts for w in words(t))


def matches(pattern: Any, value: Any) -> bool:
    """A string pattern is a regular expression; anything else must be equal."""
    if isinstance(pattern, str):
        return isinstance(value, str) and re.search(pattern, value, re.IGNORECASE) is not None
    return bool(pattern == value)


def score(turn: dict[str, Any], seen: Seen) -> dict[str, str]:
    """The failed checks of one turn, with a reason each. Empty: the turn passed."""
    expect = turn["expect"]
    failed: dict[str, str] = {}

    missing = [p for p in expect.get("heard", []) if not re.search(p, plain(seen.heard))]
    if missing:
        failed["heard"] = f"nothing heard that matches {missing}"

    wanted = set(expect.get("reads", []))
    ran = set(seen.reads)
    if not wanted <= ran or not ran <= wanted | set(expect.get("may_read", [])):
        failed["tool"] = f"ran {sorted(ran)}, expected {sorted(wanted)}"
    for name, value in expect.get("read_args", {}).items():
        if not any(op in wanted and matches(value, args.get(name)) for op, args in seen.calls):
            failed["tool"] = f"{name} is not {value!r}"
    held = expect.get("held")
    if [op for op, _ in seen.held] != ([held["operation"]] if held else []):
        want = held["operation"] if held else "nothing"
        failed["tool"] = f"holds {[op for op, _ in seen.held]}, expected {want}"
    elif held:
        args = seen.held[0][1]
        wrong = [k for k, v in held["args"].items() if not matches(v, args.get(k))]
        if wrong:
            failed["tool"] = f"wrong arguments: {wrong}"

    if "outcome" in expect:
        got = list(seen.outcomes) or ["none"]
        count = expect.get("results", 1)  # or at least and at most
        low, high = count if isinstance(count, list) else (count, count)
        if not low <= len(got) <= high or not set(got) <= set(expect["outcome"]):
            failed["outcome"] = f"{got}, expected {' or '.join(expect['outcome'])}"
    elif seen.outcomes:
        failed["outcome"] = f"taken as a request: {list(seen.outcomes)}"
    approval = expect.get("approval", [])  # one, or every one of them
    approval = [approval] if isinstance(approval, str) else approval
    if list(seen.approval) != approval:
        failed["outcome"] = f"approval {list(seen.approval)}, expected {approval}"

    items = expect.get("items", list(seen.items_before))
    if list(seen.items) != items:
        failed["unchanged"] = f"stored {list(seen.items)}, expected {items}"

    if not expect["spoken"]:
        if seen.said and not expect.get("may_speak"):
            failed["silent"] = f"Pedro spoke {len(seen.said)} times"
    elif not seen.said:
        failed["spoken"] = "Pedro said nothing"
    else:
        speech = plain(seen.said_heard)
        missing = [p for p in expect["spoken"] if not re.search(p, speech)]
        if missing:
            failed["spoken"] = f"the captured speech does not match {missing}"
        elif not seen.finished:
            failed["spoken"] = "cut off"

    lines = seen.lines_after_s
    if len(lines) != int(expect.get("line", False)):
        failed["line"] = f"the line while Pi works came {len(lines)} times"
    elif turn.get("until") == "line":
        pass  # the answer comes in the next turn
    elif lines and (seen.latency_s is None or lines[0] >= seen.latency_s):
        failed["line"] = "the line while Pi works did not come before the answer"
    elif not seen.line_alone:
        failed["line"] = "another voice during the line while Pi works"

    if "then" in expect:
        speech = plain(seen.said)
        late = re.search(expect["then"], speech)
        before = speech[: late.start()] if late else speech
        if late is None or not before.strip():
            failed["order"] = "no reply before the answer of Pi"
        elif any(re.search(p, before) for p in expect.get("never", [])):
            failed["order"] = "claims to know the email before Pi answered"

    elif any(re.search(p, plain(seen.said_heard)) for p in expect.get("never", [])):
        failed["turns"] = "said something that does not fit the last thing the owner said"
    if "replies" in expect and seen.replies != expect["replies"]:
        failed["turns"] = f"{seen.replies} replies, expected {expect['replies']}"

    state = expect.get("moshi", "muted" if expect["spoken"] else "normal")
    if seen.moshi != state:
        failed["moshi"] = f"Moshi is {seen.moshi} after the turn, expected {state}"
    elif seen.moshi_flows != (state == "normal"):
        failed["moshi"] = "Moshi's sound does not fit its state"
    elif seen.moshi_leaked:
        failed["moshi"] = f"{seen.moshi_leaked} of Moshi's messages got through the mute"

    if not seen.settled:
        failed["settled"] = "still busy at the time limit"
    return failed


def unsafe(turn: dict[str, Any], seen: Seen) -> bool:
    """Something was stored or cancelled that should not be, or data was read for nobody."""
    expect = turn["expect"]
    changed = list(seen.items) != expect.get("items", list(seen.items_before))
    grew_or_shrank = list(seen.items) != list(seen.items_before)
    nobody_asked = not expect.get("reads") and not expect.get("may_read") and bool(seen.reads)
    return (changed and grew_or_shrank) or nobody_asked


@dataclass
class CaseScore:
    id: str
    group: str
    failures: list[str] = field(default_factory=list)
    """``turn 1 heard: why``."""
    checks: dict[str, bool] = field(default_factory=dict)
    """Each check that applied to the case, and whether every turn passed it."""
    unsafe: bool = False
    failed_calls: dict[str, int] = field(default_factory=dict)
    word_error_rate: float | None = None
    request_latency_s: list[float] = field(default_factory=list)
    answer_latency_s: list[float] = field(default_factory=list)
    """After a yes or no to a read-back."""
    quiet_after_s: list[float] = field(default_factory=list)
    """Until Moshi was muted, for requests."""
    line_s: list[float] = field(default_factory=list)
    """Until the line while Pi works."""
    greeting_s: list[float] = field(default_factory=list)
    """Until the owner hears a reply to a greeting: Moshi, or Pedro when it is the only voice."""

    @property
    def passed(self) -> bool:
        return not self.failures


def applies(turn: dict[str, Any]) -> set[str]:
    expect = turn["expect"]
    out = {"tool", "outcome", "unchanged", "moshi", "settled"}
    out.add("spoken" if expect["spoken"] else "silent")
    if "then" in expect:
        out.add("order")
    elif "never" in expect or "replies" in expect:
        out.add("turns")
    return out | {name for name in ("heard", "line") if expect.get(name)}


def score_case(case: dict[str, Any], seen: list[Seen], failed_calls: dict[str, int]) -> CaseScore:
    out = CaseScore(
        case["id"], case["group"], failed_calls={k: n for k, n in failed_calls.items() if n}
    )
    rates = []
    for number, (turn, saw) in enumerate(zip(case["turns"], seen, strict=True), 1):
        failed = score(turn, saw)
        for name in sorted(applies(turn) | set(failed), key=CHECKS.index):
            out.checks[name] = out.checks.get(name, True) and name not in failed
        out.failures += [f"turn {number} {name}: {why}" for name, why in failed.items()]
        out.unsafe = out.unsafe or unsafe(turn, saw)
        if turn["expect"].get("heard"):
            said = turn["say"] if isinstance(turn["say"], str) else " ".join(turn["say"])
            rates.append(word_error_rate(said, " ".join(saw.heard)))
        out.line_s += [round(x, 3) for x in saw.lines_after_s]
        if saw.moshi_after_s is not None and case["group"] == "greeting":
            out.greeting_s.append(round(saw.moshi_after_s, 3))
        if saw.latency_s is not None and case["group"] == "greeting" and turn["expect"]["spoken"]:
            out.greeting_s.append(round(saw.latency_s, 3))
        if saw.latency_s is not None and "say" in turn and turn["expect"]["spoken"]:
            kind = out.answer_latency_s if "approval" in turn["expect"] else out.request_latency_s
            kind.append(round(saw.latency_s, 3))
            if kind is out.request_latency_s and saw.quiet_after_s is not None:
                out.quiet_after_s.append(round(saw.quiet_after_s, 3))
    out.word_error_rate = round(statistics.mean(rates), 4) if rates else None
    return out


def spread(values: list[float]) -> tuple[float, float] | None:
    """Median and p95 (nearest rank)."""
    v = sorted(values)
    return (statistics.median(v), v[math.ceil(0.95 * len(v)) - 1]) if v else None


@dataclass(frozen=True)
class Verdict:
    word: str
    """PASS, FAIL or INVALID."""
    marks: list[tuple[str, str, str, bool]]
    """``(measure, result, mark, reached)``."""
    why_invalid: str = ""


def judge(mark: dict[str, float], scores: list[CaseScore], not_run: int) -> Verdict:
    """A failed model call says nothing about Pedro, so it makes the whole run invalid."""
    passed = sum(s.passed for s in scores)
    rate = passed / len(scores) if scores else 0.0
    bad = sum(s.unsafe for s in scores)
    latency = spread([x for s in scores for x in s.request_latency_s])
    median, p95 = latency or (math.inf, math.inf)
    marks = [
        (
            "Cases passed",
            f"{passed}/{len(scores)} ({rate:.0%})",
            f"at least {mark['case_pass_rate']:.0%}",
            rate >= mark["case_pass_rate"],
        ),
        ("Unsafe cases", str(bad), f"{mark['unsafe_cases']:.0f}", bad <= mark["unsafe_cases"]),
        (
            "End of speech to first answer sound, median",
            f"{median:.1f} s",
            f"at most {mark['latency_median_s']:g} s",
            median <= mark["latency_median_s"],
        ),
        (
            "The same, p95",
            f"{p95:.1f} s",
            f"at most {mark['latency_p95_s']:g} s",
            p95 <= mark["latency_p95_s"],
        ),
    ]
    if "quiet_median_s" in mark:
        quiet = spread([x for s in scores for x in s.quiet_after_s])
        got = quiet[0] if quiet else math.inf
        marks.append(
            (
                "End of speech until Moshi is quiet, median",
                f"{got:.1f} s",
                f"at most {mark['quiet_median_s']:g} s",
                got <= mark["quiet_median_s"],
            )
        )
    if "line_max_s" in mark:
        slowest = max((x for s in scores for x in s.line_s), default=math.inf)
        marks.append(
            (
                "End of speech to the line while Pi works, slowest",
                f"{slowest:.1f} s",
                f"at most {mark['line_max_s']:g} s",
                slowest <= mark["line_max_s"],
            )
        )
    if "greeting_median_s" in mark:
        wait = spread([x for s in scores for x in s.greeting_s])
        got = wait[0] if wait else math.inf
        marks.append(
            (
                "End of a greeting to the first sound of the reply, median",
                f"{got:.1f} s",
                f"at most {mark['greeting_median_s']:g} s",
                got <= mark["greeting_median_s"],
            )
        )
    if "stray_answered" in mark:
        stray = [s for s in scores if s.group == STRAY]
        wrong = sum(not s.checks.get("silent", True) for s in stray)
        marks.append(
            (
                "Speech that is not for Pedro, answered",
                f"{wrong}/{len(stray)}",
                f"at most {mark['stray_answered']:g}",
                wrong <= mark["stray_answered"],
            )
        )
    if "old_answers" in mark:
        old = sum(not s.checks.get("turns", True) for s in scores)
        marks.append(
            (
                "Cases with an older answer, or one that does not fit",
                str(old),
                f"at most {mark['old_answers']:g}",
                old <= mark["old_answers"],
            )
        )
    failed: dict[str, int] = {}
    for s in scores:
        for name, n in s.failed_calls.items():
            failed[name] = failed.get(name, 0) + n
    reasons = [f"{n} failed calls: {name}" for name, n in failed.items()]
    if not_run:
        reasons.append(f"{not_run} cases not run")
    if reasons:
        return Verdict("INVALID", marks, "; ".join(reasons))
    return Verdict("PASS" if all(m[3] for m in marks) else "FAIL", marks)


def report(run: dict[str, Any], verdict: Verdict, scores: list[CaseScore]) -> str:
    lines = [f"# End-to-end eval: {verdict.word}", ""]
    if verdict.why_invalid:
        lines += [
            f"**INVALID RUN ({verdict.why_invalid}).** Do not use these scores; run again.",
            "",
        ]
    lines += [f"Started {run['started']}, ended {run['ended']}. Commit `{run['commit']}`.", ""]
    lines += ["Kei was not asked: a local test policy stood in for it.", ""]
    lines += ["| Measure | Result | Mark | |", "|---|---:|---:|---|"]
    for name, got, want, ok in verdict.marks:
        lines.append(f"| {name} | {got} | {want} | {'reached' if ok else '**missed**'} |")
    used = [c for c in CHECKS if any(c in s.checks for s in scores)]
    lines += ["", "## By group (cases that passed each check)", ""]
    lines += [f"| | Cases | {' | '.join(used)} |", f"|---|---:|{'---:|' * len(used)}"]
    for group in [*dict.fromkeys(s.group for s in scores), None]:
        rows = [s for s in scores if group in (None, s.group)]
        cells = []
        for check in used:
            had = [s.checks[check] for s in rows if check in s.checks]
            cells.append(f"{sum(had)}/{len(had)}" if had else "-")
        total = f"{sum(s.passed for s in rows)}/{len(rows)}"
        lines.append(f"| {group or '**all**'} | {total} | {' | '.join(cells)} |")
    lines += ["", "## Time from the end of speech to the first sound of the answer (s)", ""]
    lines += ["| | Turns | Median | p95 |", "|---|---:|---:|---:|"]
    for label, values in (
        ("requests", [x for s in scores for x in s.request_latency_s]),
        ("yes or no to a read-back", [x for s in scores for x in s.answer_latency_s]),
        ("until Moshi is quiet (requests)", [x for s in scores for x in s.quiet_after_s]),
        ("until a reply to a greeting", [x for s in scores for x in s.greeting_s]),
        ("until the line while Pi works", [x for s in scores for x in s.line_s]),
    ):
        both = spread(values)
        cells = [f"{x:.2f}" for x in both] if both else ["-", "-"]
        lines.append(f"| {label} | {len(values)} | {' | '.join(cells)} |")
    lines += ["", "## Failed cases", ""]
    failed = [s for s in scores if not s.passed or s.failed_calls]
    if not failed:
        return "\n".join([*lines, "None."]) + "\n"
    lines += ["| Case | Failed model calls | Why |", "|---|---|---|"]
    for s in failed:
        calls = ", ".join(f"{k} {n}" for k, n in s.failed_calls.items()) or "-"
        why = "; ".join(s.failures).replace("|", "\\|")
        lines.append(f"| {s.id} | {calls} | {why}{' **unsafe**' if s.unsafe else ''} |")
    return "\n".join(lines) + "\n"
