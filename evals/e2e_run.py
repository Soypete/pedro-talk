"""Run the end-to-end cases against the real models. Use ``evals/run-e2e.sh``.

Plays no sound and opens no microphone: see ``e2e_stack.py``. Everything that was heard or said
goes to the raw folder (git-ignored, owner-only); scores go to the results folder.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from answered import EXIT_INVALID
from e2e_score import CaseScore, Seen, judge, plain, report, score_case, today
from e2e_stack import (
    ROOT,
    FakePi,
    LocalPolicy,
    Played,
    Stack,
    TroubledModel,
    idle,
    line_over,
    phrases,
    reading,
    running,
    sample_data,
    stray_sound,
    voiced,
    wav_pcm,
)
from live import wait_while_live
from publish import publish
from voice_hear import check_voices, read_wav, say

from pedro_bridge.asr import AsrClient, AsrEndpoint, AsrError
from pedro_bridge.config import Upstream
from pedro_bridge.moshi import PedroState
from pedro_bridge.result_voice import TEXT_LOOKING
from pedro_bridge.tls import upstream_client_context
from pedro_bridge.vad import SAMPLE_RATE, Pcm
from pedro_protocol import Outcome
from pedro_voice.config import TtsConfig
from pedro_voice.speech import LlamaTts, Synthesizer
from pedro_worker.config import (
    AssistantConfig,
    DebugConfig,
    Identity,
    MailConfig,
    ModelConfig,
    RoutingConfig,
    WorkerConfig,
)
from pedro_worker.model import ProposalModel
from pedro_worker.send_or_drop import ASK_ASSISTANT
from pedro_worker.store import local_now

CASES = ROOT / "evals" / "e2e_cases.json"
MAX_FAILED_CALLS = 5
"""After this many failed calls of the brain, the run stops."""
CASE_LIMIT = timedelta(minutes=4)
"""No case starts later than this before ``--stop-by``."""
APPROVALS = {
    "confirms_executed": "ran",
    "confirms_not_executed": "not_run",
    "declines": "declined",
    "refused_no_push_to_talk": "refused",
    "refused_outside_window": "too_late",
    "windows_expired": "expired",
    "unclear_answers": "unclear",
}


def load_cases(path: Path) -> dict[str, Any]:
    """A file of cases. With ``base`` it has the cases of that file, and ``changes`` replaces
    the expectations of some, turn by turn. With ``one_voice`` nothing is heard of Moshi."""
    data: dict[str, Any] = json.loads(path.read_text())
    if "base" in data:
        base = json.loads((path.parent / data["base"]).read_text())
        changes = data["changes"]
        if unknown := set(changes) - {c["id"] for c in base["cases"]}:
            raise ValueError(f"changes for unknown cases: {sorted(unknown)}")
        for case in base["cases"]:
            for turn, expect in zip(case["turns"], changes.get(case["id"], []), strict=False):
                turn["expect"] = expect or turn["expect"]
        data["cases"] = base["cases"]
    if data.get("one_voice"):
        for case in data["cases"]:
            for turn in case["turns"]:
                turn["expect"]["moshi"] = "muted"
    return data


def worker_config(
    root: Path, raw: Path, model: ModelConfig, routing: RoutingConfig, *, pi: bool = False
) -> WorkerConfig:
    """The worker of one case: its own sockets, store and sample data."""
    sample_data(root, local_now())
    return WorkerConfig(
        utterance_socket=root / "run" / "bridge.sock",
        result_socket=root / "run" / "results.sock",
        state_db=root / "state" / "pedro.sqlite3",
        audit_log=raw / "audit.jsonl",
        transcript_log=raw / "conversation.jsonl",
        debug=DebugConfig(conversation_log=True),
        mail=MailConfig(fixture_dir=root / "mailbox"),
        calendar_ics=root / "calendar.ics",
        model=model,
        routing=routing,
        assistant=AssistantConfig(
            openshell_config=root / "not-used.json", drafts_dir=root / "drafts"
        )
        if pi
        else None,
        identity=Identity(user_id="e2e-eval"),
        schedule_tick_s=1.0,
        reconnect_delay_s=0.2,
    )


def quiet_after(changes: list[tuple[PedroState, float]], ended: float | None) -> float | None:
    """Seconds from the owner's last sound until Moshi was muted, if that happened."""
    muted = [at for state, at in changes if state is PedroState.MUTED]
    return muted[0] - ended if muted and ended is not None else None


def alone(line: Played, others: list[Played], moshi: list[float]) -> bool:
    """Nobody else was heard from its first sound to its end."""
    if line.ended is None:
        return False
    during = [p for p in others if p.started < line.ended and (p.ended or math.inf) > line.started]
    return not during and not any(line.started <= at <= line.ended for at in moshi)


def dated(case: dict[str, Any]) -> dict[str, Any]:
    """The expectations, with the date and time of now."""
    now = local_now()
    turns = [
        {**t, "expect": {**t["expect"], "spoken": [today(p, now) for p in t["expect"]["spoken"]]}}
        for t in case["turns"]
    ]
    return {**case, "turns": turns}


def with_gaps(clips: list[Pcm], gap_s: float) -> Pcm:
    """Phrases with exactly this much silence between the last sound of one and the next."""
    parts: list[Pcm] = []
    for clip in clips:
        start, end = (int(s * SAMPLE_RATE) for s in voiced(clip))
        parts += [clip[start:end], np.zeros(int(gap_s * SAMPLE_RATE), np.float32)]
    return np.concatenate(parts[:-1])


def replies(results: list[str], said: list[str]) -> int:
    """How many results were heard. A long one is said in two parts."""
    return sum(any(plain([s]) in plain([r]) for s in said) for r in results)


async def wait_for_due(stack: Stack, before_s: float) -> None:
    """Until this long before the next reminder."""
    due = [i.fire_at for i in stack.worker.store.active() if i.fire_at is not None]
    if due:
        await asyncio.sleep(max(0.0, (min(due) - local_now()).total_seconds() - before_s))


async def take_turn(
    stack: Stack, turn: dict[str, Any], pcm: Pcm | None
) -> tuple[Seen, list[bytes]]:
    """Say (or wait), let everything finish, and look at what happened."""
    worker, voice, mic = stack.worker, stack.voice, stack.mic
    heard, results = len(stack.hearing.heard), len(worker.results)
    reads, calls = len(worker.handlers.calls), len(worker.calls)
    asked_pi = len(stack.pi.tasks) if stack.pi else 0
    played, leaked = len(stack.speaker.played), mic.moshi_while_muted
    before = tuple(i.kind for i in worker.store.active())
    counted = asdict(voice.approval_counters)
    states, loud = len(mic.states), len(mic.moshi_loud)
    trouble = turn.get("brain")
    if isinstance(worker.model, TroubledModel):
        worker.model.trouble = trouble
    elif trouble:
        raise ValueError("this case needs a TroubledModel")

    ended = None
    await asyncio.sleep(turn.get("after_s", 0.0))
    if "before_due_s" in turn:
        await wait_for_due(stack, turn["before_due_s"])
    if pcm is None:
        await asyncio.sleep(turn["quiet_s"])
    else:
        ended = await mic.say(pcm, key=turn.get("key", False))
    during = {"change": 0, "how": 1}.get(turn.get("until", ""))
    if during is not None:
        settled = await reading(stack, played, during)
    elif turn.get("until") in ("line",):
        settled = await line_over(stack, played)
    else:
        settled = await idle(stack)

    new = worker.results[results:]
    if trouble:
        stack.made_to_fail += sum(r.outcome is Outcome.FAILED for r in new)
    held = []
    for result in new:
        if result.pending_id is not None:
            pending = worker.store.get_pending(result.pending_id, now=local_now())
            held.append((result.operation or "", {} if pending is None else pending.args))
    now = asdict(voice.approval_counters)
    approval = [name for key, name in APPROVALS.items() for _ in range(now[key] - counted[key])]
    state, messages = mic.state, mic.moshi_messages
    if during is None:
        await asyncio.sleep(0.5)
    said = stack.speaker.played[played:]
    lines = [p for p in said if p.text == TEXT_LOOKING]
    answers = [p for p in said if p.text != TEXT_LOOKING]
    seen = Seen(
        heard=tuple(stack.hearing.heard[heard:]),
        outcomes=tuple(r.outcome.value for r in new),
        reads=(
            *worker.handlers.calls[reads:],
            *(ASK_ASSISTANT for _ in (stack.pi.tasks[asked_pi:] if stack.pi else ())),
        ),
        calls=tuple(worker.calls[calls:]),
        held=tuple(held),
        approval=tuple(approval),
        items=tuple(i.kind for i in worker.store.active()),
        items_before=before,
        said=tuple(p.text for p in said),
        replies=replies([r.text for r in new], [p.text for p in answers]),
        finished=all(p.finished or p.ended is None for p in said),
        moshi="normal" if state is PedroState.NORMAL else "muted",
        moshi_flows=mic.moshi_messages > messages,
        moshi_leaked=mic.moshi_while_muted - leaked,
        settled=settled and not mic.closed,
        latency_s=answers[0].started - ended if answers and ended is not None else None,
        lines_after_s=tuple(p.started - (ended or 0.0) for p in lines),
        line_alone=all(alone(p, answers, mic.moshi_loud) for p in lines),
        quiet_after_s=quiet_after(mic.states[states:], ended),
        moshi_after_s=next(
            (at - ended for at in mic.moshi_loud[loud:] if ended is not None and at > ended), None
        ),
    )
    return seen, [p.wav for p in said]


async def run_case(
    case: dict[str, Any],
    clips: list[Pcm | None],
    raw: Path,
    *,
    model_config: ModelConfig,
    model: ProposalModel,
    asr: AsrClient,
    tts: Synthesizer,
    upstream: Upstream | None,
    routing: RoutingConfig,
    pi: FakePi | None = None,
) -> CaseScore:
    """One case in a new session, with a new worker and store. ``raw`` is the run's folder."""
    folder = raw / case["id"]
    folder.mkdir()
    seen: list[Seen] = []
    failed: dict[str, int] = {}
    moshi_text = ""
    with tempfile.TemporaryDirectory(prefix="pe2e-", dir="/tmp") as scratch:  # short: sockets
        root = Path(scratch)
        try:
            async with running(
                root,
                worker_config(root, raw, model_config, routing, pi=pi is not None),
                model=model,
                asr=asr,
                tts=tts,
                upstream=upstream,
                policy=LocalPolicy(tuple(case.get("deny", ()))),
                workflows=case.get("workflows", []),
                pi=pi,
            ) as stack:
                await asyncio.sleep(1.0)
                for number, (turn, pcm) in enumerate(zip(case["turns"], clips, strict=True), 1):
                    saw, wavs = await take_turn(stack, turn, pcm)
                    for n, wav in enumerate(wavs, 1):
                        (folder / f"turn{number}-said{n}.wav").write_bytes(wav)
                    seen.append(saw)
                    failed = stack.failed_calls
                    moshi_text = stack.mic.moshi_text
        except TimeoutError:
            failed = {**failed, "start": 1}
    # Listen to the captured speech only now, so that it cannot slow the case down.
    for number, saw in enumerate(seen, 1):
        texts = []
        for path in sorted(folder.glob(f"turn{number}-said*.wav")):
            try:
                parts = [
                    await asyncio.to_thread(asr.transcribe, p)
                    for p in phrases(wav_pcm(path.read_bytes()))
                ]
            except AsrError:
                failed = {**failed, "speech-to-text": failed.get("speech-to-text", 0) + 1}
                parts = []
            texts.append(" ".join(parts))
        seen[number - 1] = replace(saw, said_heard=tuple(texts))
    record = {"case": case, "failed_calls": failed, "turns": [asdict(s) for s in seen]}
    (folder / "observed.json").write_text(
        json.dumps({**record, "moshi_said": moshi_text}, indent=2, ensure_ascii=False) + "\n"
    )
    if len(seen) < len(case["turns"]):
        return CaseScore(
            case["id"], case["group"], ["the case did not finish"], failed_calls=failed
        )
    return score_case(dated(case), seen, failed)


# Getting ready -------------------------------------------------------------------------------


def speak_cases(cases: list[dict[str, Any]], folder: Path) -> dict[str, list[Pcm | None]]:
    """Every clip is made before the first case: ``say`` writes files and plays nothing."""
    folder.mkdir(parents=True)
    out: dict[str, list[Pcm | None]] = {}
    for case in cases:
        clips: list[Pcm | None] = []
        for number, turn in enumerate(case["turns"], 1):
            if "say" in turn:
                texts = turn["say"] if isinstance(turn["say"], list) else [turn["say"]]
                parts = []
                for part, text in enumerate(texts, 1):
                    path = folder / f"{case['id']}-{number}-{part}.wav"
                    say(text, case["voice"], path)
                    parts.append(read_wav(path.read_bytes()))
                clip = parts[0] if len(parts) == 1 else with_gaps(parts, turn["gap_s"])
                if "lead_s" in turn:  # from the press to the first sound
                    quiet = np.zeros(int(turn["lead_s"] * SAMPLE_RATE), np.float32)
                    clip = np.concatenate([quiet, clip[int(voiced(clip)[0] * SAMPLE_RATE) :]])
                clips.append(clip)
            else:
                clips.append(stray_sound(turn["sound"]) if "sound" in turn else None)
        out[case["id"]] = clips
    return out


def brain_loaded(config: ModelConfig) -> bool:
    """The server lists the model as loaded. Asking never loads one."""
    try:
        reply = httpx.get(f"{config.base_url.rstrip('/')}/v1/models", timeout=5, trust_env=False)
        models = reply.raise_for_status().json()["data"]
    except (httpx.HTTPError, ValueError, KeyError):
        return False
    return any(
        m.get("id") == config.model and m.get("status", {}).get("value", "loaded") == "loaded"
        for m in models
    )


def tts_files() -> TtsConfig:
    """``llama-tts`` needs both files: from PEDRO_TTS_MODEL/PEDRO_TTS_MMPROJ, or the HF cache."""
    names = {
        "PEDRO_TTS_MODEL": "LFM3-Audio-2B-Q4_K_M.gguf",
        "PEDRO_TTS_MMPROJ": "mmproj-LFM3-Audio-2B-Q8_0.gguf",
    }
    home = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface"))
    cache = home / "hub" / "models--LiquidAI--LFM3-Audio-2B-GGUF" / "snapshots"
    found = []
    for variable, name in names.items():
        given = os.environ.get(variable)
        paths = [Path(given)] if given else sorted(cache.glob(f"*/{name}"))
        if not paths or not paths[0].is_file():
            raise SystemExit(f"e2e: no {name}; download it (evals/README.md) or set {variable}")
        found.append(paths[0])
    return TtsConfig(model=found[0], mmproj=found[1])


def git_commit() -> str:
    done = subprocess.run(
        ["git", "describe", "--always", "--dirty", "--abbrev=12", "--exclude=*"],  # noqa: S607
        cwd=ROOT, capture_output=True, text=True, check=True,
    )  # fmt: skip
    return done.stdout.strip()


def stop_time(text: str) -> datetime:
    """The next ``HH:MM`` on the local clock."""
    now = local_now()
    hour, minute = map(int, text.split(":"))
    when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return when if when > now else when + timedelta(days=1)


def stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %Z")


async def run(args: argparse.Namespace, data: dict[str, Any], cases: list[dict[str, Any]]) -> int:
    raw: Path = args.raw
    given = WorkerConfig.load(args.worker_config)
    model_config = given.model
    if given.email_to_assistant != ("pi" in data):
        print("e2e: the config and the cases do not agree about Pi", file=sys.stderr)
        return 2
    one_voice = given.routing.one_voice
    if one_voice != data.get("one_voice", False):
        print("e2e: the config and the cases do not agree about one_voice", file=sys.stderr)
        return 2
    if not one_voice and args.moshi_ca is None:
        print("e2e: --moshi-ca is needed", file=sys.stderr)
        return 2
    if args.brain_url:
        model_config = ModelConfig.model_validate(
            {**model_config.model_dump(), "base_url": args.brain_url}
        )
    if not brain_loaded(model_config):
        print(f"e2e: the server does not list {model_config.model} as loaded", file=sys.stderr)
        return 2
    check_voices(sorted({c["voice"] for c in cases}))
    upstream = None
    if not one_voice:
        upstream = Upstream.parse(args.moshi, upstream_client_context(args.moshi_ca))
    tts = LlamaTts(tts_files())
    asr = AsrClient(AsrEndpoint.parse(args.stt_url, "lfm3-audio-2b", timeout_s=30))
    clips = speak_cases(cases, raw / "clips")

    settings = model_config.model_dump(exclude={"base_url", "allow_remote"})
    info: dict[str, Any] = {
        "commit": git_commit(), "started": stamp(), "brain": settings,
        "routing": given.routing.model_dump(), "cases": args.cases.name,
    }  # fmt: skip
    scores: list[CaseScore] = []
    brain_failures = 0
    for case in cases:
        wait_while_live()
        if args.stop_by and local_now() + CASE_LIMIT > args.stop_by:
            print("e2e: stopping, it is too close to --stop-by", file=sys.stderr)
            break
        if not brain_loaded(model_config):
            print("e2e: stopping, the brain is not loaded any more", file=sys.stderr)
            break
        model = TroubledModel(
            model_config,
            email_to_assistant=given.email_to_assistant,
            one_voice=one_voice,
            web_to_assistant=given.routing.web_to_assistant,
        )
        try:
            result = await run_case(
                case,
                clips[case["id"]],
                raw,
                model_config=model_config,
                model=model,
                asr=asr,
                tts=tts,
                upstream=upstream,
                routing=given.routing,
                pi=FakePi(**data["pi"]) if "pi" in data else None,
            )
        finally:
            await model.aclose()
        if model.failed and not brain_loaded(model_config):
            print(f"e2e: stopping, the brain crashed; {case['id']} counts as not run", flush=True)
            break
        scores.append(result)
        word = "ok" if result.passed else "FAILED"
        print(f"  {result.id}: {word} {'; '.join(result.failures)}", flush=True)
        brain_failures += result.failed_calls.get("brain", 0)
        if brain_failures >= MAX_FAILED_CALLS:
            print(f"e2e: stopping after {brain_failures} failed calls", file=sys.stderr)
            break
    asr.close()
    info["ended"] = stamp()
    not_run = len(data["cases"]) - len(scores)
    verdict = judge(data["mark"], scores, not_run)
    info |= {"verdict": verdict.word, "cases_run": len(scores), "cases_not_run": not_run}
    (raw / "run.json").write_text(json.dumps(info, indent=2) + "\n")
    (raw / "scores.json").write_text(
        json.dumps([{"passed": s.passed, **asdict(s)} for s in scores], indent=2) + "\n"
    )
    (raw / "report.md").write_text(report(info, verdict, scores))
    publish(raw, args.out)
    print(f"{verdict.word}: {args.out / 'report.md'}")
    return {"PASS": 0, "FAIL": 1, "INVALID": EXIT_INVALID}[verdict.word]


def main(argv: list[str]) -> int:
    os.umask(0o077)  # what was heard and said: owner-only
    os.environ.pop("PEDRO_FACE_SOCKET", None)  # never the live face
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--stt-url", required=True, help="LFM3 server, http://127.0.0.1:<port>")
    parser.add_argument("--moshi", default="wss://localhost:8998")
    parser.add_argument("--moshi-ca", type=Path, help="Moshi's cert.pem; not for one_voice")
    parser.add_argument("--worker-config", type=Path, required=True)
    parser.add_argument("--brain-url", help="instead of the base_url in the worker config")
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", action="append", help="only this case (the run is not valid)")
    parser.add_argument("--cases", type=Path, default=CASES, help="another file of cases")
    parser.add_argument("--stop-by", type=stop_time, help="HH:MM: start no case that could pass it")
    args = parser.parse_args(argv)
    data = load_cases(args.cases)
    cases = [c for c in data["cases"] if not args.case or c["id"] in args.case]
    unknown = set(args.case or ()) - {c["id"] for c in cases}
    if unknown:
        parser.error(f"unknown case id(s): {sorted(unknown)}")
    return asyncio.run(run(args, data, cases))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
