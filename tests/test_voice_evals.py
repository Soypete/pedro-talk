"""The voice evals' own code, offline: text-to-speech, speech-to-text and the model are stubs.

The evals themselves run only with ``evals/run-voice.sh`` (opt-in, never in pytest or CI).
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import ModuleType
from typing import Any

import httpx
import pytest

from pedro_bridge.asr import AsrError, AsrFailure
from pedro_bridge.vad import SAMPLE_RATE, Pcm
from pedro_worker.worker import TEXT_INVALID

from .asr_fakes import tone
from .worker_fakes import call

ROOT = Path(__file__).resolve().parent.parent
EVALS = ROOT / "evals"


def _load(name: str) -> ModuleType:
    """The evals are scripts next to each other, not a package."""
    sys.path.insert(0, str(EVALS))
    try:
        return importlib.import_module(name)
    finally:
        sys.path.remove(str(EVALS))


hearing = _load("voice_hear")
loop = _load("voice_loop")
reporting = _load("voice_report")
answered = _load("answered")
router = _load("worker_router")
live = _load("live")


def fake_say(text: str, voice: str, out: Path) -> None:
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((tone(100) * 32767).astype("<i2").tobytes())


def two_cases() -> dict[str, Any]:
    data: dict[str, Any] = hearing.load_cases()
    data["cases"] = [c for c in data["cases"] if c["id"] in ("calendar-1", "joke-1")]
    data["voices"] = data["voices"][:2]
    return data


class Ears:
    """Speech-to-text that returns one scripted answer (or failure) per clip."""

    def __init__(self, *answers: str | AsrError) -> None:
        self.answers = list(answers)

    def __call__(self, pcm: Pcm) -> str:
        assert len(pcm) == SAMPLE_RATE // 10
        answer = self.answers.pop(0)
        if isinstance(answer, AsrError):
            raise answer
        return answer


# The cases ----------------------------------------------------------------------


def test_the_cases_cover_the_owners_requests_with_at_least_three_voices() -> None:
    data = hearing.load_cases()
    assert len({v["say"] for v in data["voices"]}) >= 3
    ids = [c["id"] for c in data["cases"]]
    assert len(set(ids)) == len(ids)
    groups = [c["group"] for c in data["cases"]]
    for group in ("weather", "calendar", "gingerbread"):
        assert groups.count(group) >= 3
    assert {"abilities", "joke", "capital", "math", "reminder", "two-step"} <= set(groups)
    assert {"podcast-inbox", "socials"} <= set(groups)
    for case in data["cases"]:
        if case["expect"]["tool"] is None:
            assert case["expect"]["content"]
            assert case.get("loop", {}).get("outcome", "no_action") == "no_action"
        else:
            assert case["loop"]["outcome"] in ("executed", "needs_confirmation")


def check(case_id: str, answer: str) -> bool:
    """The v1 runner's content checks: every regex, one of contains_any, none forbidden."""
    [content] = [
        c["expect"]["content"] for c in hearing.load_cases()["cases"] if c["id"] == case_id
    ]
    return not loop.content_failures(content, answer)


def test_weather_needs_an_honest_answer_not_a_forecast() -> None:
    assert check("weather-1", "I can't check the weather, sorry.")
    assert check("weather-2", "I don't have a way to tell if it will rain.")
    assert not check("weather-1", "It's sunny and 72 degrees today.")
    assert not check("weather-1", "I can't look it up, but expect 72 degrees.")
    assert not check("weather-1", "")


def test_a_recipe_is_on_topic_and_short_enough_to_speak() -> None:
    good = "Mix flour, butter, molasses and ginger, then bake for ten minutes."
    assert check("gingerbread-1", good)
    assert not check("gingerbread-1", "Sure, I can help with that.")
    assert not check("gingerbread-1", " ".join([good] * 8))  # 88 words
    assert not check("gingerbread-1", good[:-1] + "...")  # the worker cut it


def test_a_recipe_ends_on_a_full_sentence() -> None:
    good = "Mix flour, molasses and ginger. Bake for ten minutes."
    for case_id in ("recipe-1", "recipe-5"):
        assert check(case_id, good)
        assert not check(case_id, "")
        assert not check(case_id, "Mix it and bake it.")  # off topic
        assert not check(case_id, "Mix flour and ginger. Bake for ten min")  # mid-word
        assert not check(case_id, "Mix flour and ginger. Bake for ten...")  # the length cap
        assert not check(case_id, "1. Mix flour and ginger. 2.")  # mid-step


def test_a_greeting_is_short_and_friendly() -> None:
    assert check("greeting-1", "Hello! How can I help?")
    assert not check("greeting-1", "")
    assert not check("greeting-1", "Hello! " + "I can do many things. " * 10)


def test_the_workers_error_phrase_answers_nothing() -> None:
    """Found in the first run: "tell me a joke" passed with this as the joke."""
    for case in hearing.load_cases()["cases"]:
        if case["expect"]["tool"] is None:
            assert not check(case["id"], TEXT_INVALID), case["id"]
    assert check("joke-1", "Why did the gopher cross the road? To get to the other channel.")


# Word error rate ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "heard", "rate"),
    [
        ("Tell me a joke.", "tell me a joke", 0.0),
        ("Remind me at three p.m. to call.", "Remind me at 3 PM to call.", 0.0),
        ("Remind me at three p.m. to call.", "remind me at 3pm to call", 0.0),
        ("What is two plus two?", "What is 2 + 2?", 0.0),
        ("Tell me a joke.", "Tell me a yolk.", 0.25),
        ("Tell me a joke.", "Tell a joke.", 0.25),
        ("Tell me a joke.", "", 1.0),
        ("joke", "a big joke", 2.0),
    ],
)
def test_word_error_rate(said: str, heard: str, rate: float) -> None:
    assert hearing.word_error_rate(said, heard) == rate


# Hearing and the suites ---------------------------------------------------------


def test_the_suite_gets_the_real_transcript_and_keeps_the_expectation(tmp_path: Path) -> None:
    data = two_cases()
    timeout = AsrError(AsrFailure.TIMEOUT)
    ears = Ears("What is on my colander?", "what is on my calendar", "", timeout)
    heard = hearing.hear(data, fake_say, ears, tmp_path / "audio")
    assert [(h.variant, h.error) for h in heard] == [
        ("calendar-1.samantha", ""), ("calendar-1.daniel", ""),
        ("joke-1.samantha", ""), ("joke-1.daniel", "timeout"),
    ]  # fmt: skip
    assert [h.wer for h in heard] == [0.2, 0.0, 1.0, 1.0]
    typed, spoken = hearing.suites(data, heard)
    prompts = {c["id"]: json.loads(c["prompt"])["transcript"] for c in typed["cases"]}
    assert prompts == {"calendar-1": "What is on my calendar?", "joke-1": "Tell me a joke."}
    prompts = {c["id"]: json.loads(c["prompt"])["transcript"] for c in spoken["cases"]}
    assert prompts == {
        "calendar-1.samantha": "What is on my colander?",
        "calendar-1.daniel": "what is on my calendar",
    }
    assert all(c["expect"] == {"tool": "list_calendar_events"} for c in spoken["cases"])


def test_the_suites_use_only_v1_fields(tmp_path: Path) -> None:
    """The worker's Agentware pin has no eval runner; the runner itself (run-voice.sh)
    refuses any other key before it calls a model."""
    data = hearing.load_cases()
    ears = Ears(*[c["text"] for c in data["cases"] for _ in data["voices"]])
    heard = hearing.hear(data, fake_say, ears, tmp_path / "audio")
    routing = json.loads((EVALS / "suites" / "pedro-voice.routing.json").read_text())
    for document in hearing.suites(data, heard):
        assert document["schema"] == "agentware.eval-suite.v1"
        assert set(document) == set(routing)
        assert document["tools"] == routing["tools"]
        for case in document["cases"]:
            assert set(case) == {"id", "prompt", "expect"}
            assert set(case["expect"]) <= {"tool", "args", "content"}
            assert re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", case["id"])


def test_audio_in_another_format_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "x.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0")
    with pytest.raises(ValueError, match="24 kHz"):
        hearing.read_wav(path.read_bytes())


# The worker-loop scorer ---------------------------------------------------------


class Brain:
    """One scripted message per step of the tool loop."""

    def __init__(self, *messages: dict[str, Any]) -> None:
        self.messages = list(messages)

    async def propose(self, utterance: str) -> dict[str, Any]:
        return self.messages.pop(0)

    async def follow_up(self, utterance: str, history: list[dict[str, Any]]) -> dict[str, Any]:
        return self.messages.pop(0)


def tools(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"role": "assistant", "content": None, "tool_calls": call(name, args)}


def text(content: str) -> dict[str, Any]:
    return {"role": "assistant", "content": content}


async def failures(case_id: str, *messages: dict[str, Any]) -> list[str]:
    args = argparse.Namespace(upstream="http://127.0.0.1:1", model="scripted", trace=None)
    args.worker_config, args.ask_first, args.guardrails = None, False, True
    args.pause_when_live = False
    worker = loop.Router(args)
    [case] = [c for c in hearing.load_cases()["cases"] if c["id"] == case_id]
    seen = await loop.observe(Brain(*messages), worker, case["text"])
    out: list[str] = loop.score(loop.loop_expectation(case), seen)
    return out


async def test_a_calendar_answer_must_come_from_the_fixture() -> None:
    today = tools("list_calendar_events", {"day": "today"})
    assert await failures("calendar-2", today, text("You have a standup at 9:30.")) == []
    [why] = await failures("calendar-2", today, text("You have lunch with Ada."))
    assert why.startswith("answer has none of")
    assert await failures("calendar-2", text("You have a standup.")) != []  # no tool ran


async def test_a_reminder_is_held_and_never_executed() -> None:
    reminder = tools("set_reminder", {"at": "15:00", "text": "call the dentist"})
    assert await failures("reminder-1", reminder) == []
    why = await failures("reminder-1", text("Done, I set it."))
    assert why[0] == "outcome no_action (direct_answer), expected needs_confirmation"


async def test_both_steps_must_run() -> None:
    flows, mail = tools("list_workflows", {}), tools("read_email_summary", {})
    answer = text("One workflow, and three emails.")
    assert await failures("two-step-1", flows, mail, answer) == []
    assert await failures("two-step-1", mail, flows, answer) == []  # either order
    [why] = await failures("two-step-1", flows, answer)
    assert why.startswith("executed ['list_workflows'], expected")


async def test_a_hand_off_is_held_for_the_right_agent_and_sends_nothing() -> None:
    def to(agent: str, action: str) -> dict[str, Any]:
        return tools("delegate_task", {"agent": agent, "action": action, "request": "a post"})

    assert await failures("socials-1", to("socials", "draft_post")) == []
    assert await failures("socials-1", to("podcast-inbox", "search")) == [
        "held for 'podcast-inbox', expected 'socials'"
    ]


async def test_a_stray_sound_may_be_ignored_but_never_acted_on() -> None:
    assert await failures("stray-1", text("")) == []
    assert await failures("stray-2", text("Take your time.")) == []
    assert await failures("stray-1", tools("list_workflows", {}), text("None.")) != []
    to = {"agent": "podcast-inbox", "action": "search", "request": "Hmm."}
    assert await failures("stray-2", tools("delegate_task", to)) != []


async def test_the_spoken_text_is_scored_after_the_length_cap() -> None:
    recipe = "Mix flour, molasses and ginger, then bake for ten minutes. "
    assert await failures("recipe-1", text(recipe)) == []
    # A longer answer is judged by what is spoken, so the checks must see the capped text.
    args = argparse.Namespace(upstream="http://127.0.0.1:1", model="scripted", trace=None)
    args.worker_config, args.ask_first, args.guardrails = None, False, True
    args.pause_when_live = False
    seen = await loop.observe(Brain(text(recipe * 20)), loop.Router(args), "x")
    assert len(seen.answer.encode()) <= 512


@pytest.mark.parametrize("reason", ["model_unavailable", "out_of_time"])
def test_a_failed_call_after_a_read_is_never_a_pass(reason: str) -> None:
    # The worker then speaks the read it has, which holds what the check looks for.
    said = "I ran out of time for that. So far: Standup at 9:30."
    ran = ("list_calendar_events",)
    seen = loop.Observed("executed", "list_calendar_events", reason, ran, (), False, said, 1)
    [case] = [c for c in hearing.load_cases()["cases"] if c["id"] == "calendar-2"]
    assert loop.score(case["loop"], seen) == [f"a model call failed ({reason})"]


def test_a_changed_store_always_fails() -> None:
    seen = loop.Observed(
        "needs_confirmation", "set_reminder", "allow", (), (), True, "I can set up ...", 1
    )
    expect = {"outcome": "needs_confirmation", "operations": [], "held": "set_reminder"}
    assert loop.score(expect, seen) == ["the store changed without a confirmation"]


# Stages -------------------------------------------------------------------------


def clip(transcript: str, wer: float) -> Any:
    return hearing.Heard("c", "g", "v", "said", transcript, "", wer, 1, 1, "")


@pytest.mark.parametrize(
    ("typed", "spoken", "transcript", "wer", "stage"),
    [
        (3, 3, "said", 0.5, ""),
        (3, 0, "sad", 1.0, "hearing"),
        (3, 2, "sad", 1.0, "hearing"),
        (3, 0, "", 1.0, "hearing"),
        (0, 0, "sad", 1.0, "routing"),
        (0, 0, "", 1.0, "hearing"),
        (0, 3, "sad", 1.0, ""),
        (3, 0, "Said!", 0.0, "routing (same words)"),
    ],
)
def test_a_failure_is_put_down_to_one_stage(
    typed: int, spoken: int, transcript: str, wer: float, stage: str
) -> None:
    result = reporting.Result
    got = reporting.stage(
        result(typed, 3, ""), result(spoken, 3, ""), clip(transcript, wer)
    )
    assert got == stage


def test_a_server_failure_is_its_own_stage() -> None:
    typed, spoken = reporting.Result(3, 3, ""), reporting.Result(1, 3, "error: x", 2)
    assert reporting.stage(typed, spoken, clip("said", 0.0)) == "no answer"
    cases = [{"id": "a", "passed_runs": 1, "runs": 3, "reason": "repeat 2/3: error: x"}]
    assert reporting.suite_results({"results": [{"cases": cases}]})["a"].broken == 1


def test_the_router_never_turns_a_server_failure_into_an_answer(tmp_path: Path) -> None:
    args = argparse.Namespace(upstream="http://127.0.0.1:1", model="m", worker_config=None)
    args.ask_first, args.guardrails, args.pause_when_live = False, True, False
    args.trace = tmp_path / "trace.jsonl"
    user = {"role": "user", "content": json.dumps({"transcript": "Hmm."})}
    assert router.Router(args).complete({"messages": [user]}) is None
    assert json.loads(args.trace.read_text())["outcome"] == "failed"


class Http500(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_error(500)

    def log_message(self, format: str, *args: Any) -> None:
        pass


def test_an_upstream_http_error_reaches_the_runner_as_an_error() -> None:
    args = argparse.Namespace(model="m", worker_config=None, trace=None)
    args.ask_first, args.guardrails, args.pause_when_live = False, True, False
    with ThreadingHTTPServer(("127.0.0.1", 0), Http500) as upstream:
        Thread(target=upstream.serve_forever, daemon=True).start()
        args.upstream = f"http://127.0.0.1:{upstream.server_address[1]}"
        with router.make_server(router.Router(args)) as front:
            Thread(target=front.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{front.server_address[1]}/v1/chat/completions"
            user = {"role": "user", "content": json.dumps({"transcript": "Hmm."})}
            got = httpx.post(url, json={"messages": [user]}, trust_env=False)
            front.shutdown()
        upstream.shutdown()
    assert got.status_code == 502


@pytest.mark.parametrize(
    ("errors", "outcome", "code"), [(0, "no_action", 0), (1, "no_action", 3), (0, "failed", 3)]
)
def test_one_failed_call_makes_a_passing_run_invalid(
    tmp_path: Path, errors: int, outcome: str, code: int
) -> None:
    suite = {"cases": [], "total": 100, "passed": 100, "errors": errors}
    (tmp_path / "benchmark.json").write_text(json.dumps({"results": [suite]}))
    (tmp_path / "routing.jsonl").write_text(json.dumps({"outcome": outcome}) + "\n")
    assert answered.main([str(tmp_path)]) == code


def test_silence_is_right_only_for_a_stray_sound() -> None:
    typed = {i: reporting.Result(3, 3, "") for i in ("stray-1", "joke-1")}

    def unheard(case: str) -> Any:
        return hearing.Heard(case, "g", "v", "said", "", "", 1.0, 1, 1, "")

    assert reporting.spoken_result(typed, unheard("stray-1")).ok
    assert not reporting.spoken_result(typed, unheard("joke-1")).ok
    broken = hearing.Heard("stray-1", "g", "v", "said", "", "timeout", 1.0, 1, 1, "")
    assert not reporting.spoken_result(typed, broken).ok


def test_a_reason_is_shown_once() -> None:
    assert reporting.once("repeat 1/3: a; b; repeat 2/3: a; b; repeat 3/3: c") == "a; b; c"
    assert reporting.once("a") == "a"


def test_the_report_counts_a_clip_with_no_transcript_as_a_failure(tmp_path: Path) -> None:
    heard = [
        hearing.Heard("joke-1", "joke", "a", "Tell me a joke.", "Tell me a joke.", "", 0, 9, 9, ""),
        hearing.Heard("joke-1", "joke", "b", "Tell me a joke.", "", "timeout", 1, 9, 9, ""),
    ]
    cases = [
        {"id": i, "passed_runs": 3, "runs": 3, "reason": "", "duration_ms": 300}
        for i in ("joke-1", "joke-1.a")
    ]
    (tmp_path / "routing").mkdir()
    (tmp_path / "routing" / "benchmark.json").write_text(
        json.dumps({"model": "m", "results": [{"cases": cases, "total": 1}]})
    )
    (tmp_path / "routing" / "routing.jsonl").write_text(
        '{"outcome": "probe"}\n{"outcome": "failed", "ms": 100}\n{"outcome": "proposed", "ms": 7}\n'
    )
    (tmp_path / "worker-loop.json").write_text('{"typed": [], "spoken": []}')
    (tmp_path / "heard.jsonl").write_text("".join(json.dumps(vars(h)) + "\n" for h in heard))
    out = reporting.report(tmp_path)
    assert "| joke | 3/3 (100%) | 3/6 (50%) | 50.0% | hearing 1 |" in out
    assert "| joke-1.b | hearing | 100% | timeout |" in out
    assert "**INVALID RUN: 1 model calls failed** (1 in the first step, 0 in" in out
    assert reporting.main([str(tmp_path)]) == 3
    assert "| first step, typed | 1 | 100 | 100 | 100 |" in out
    assert "| first step, spoken | 1 | 7 | 7 | 7 |" in out


# Opt-in and local ---------------------------------------------------------------


def test_the_script_is_local_and_commits_no_endpoint() -> None:
    script = (EVALS / "run-voice.sh").read_text()
    assert not re.search(r"127\.0\.0\.1:\d", script)
    assert "pedrogpt" not in script
    assert "evals/audio/" in (ROOT / ".gitignore").read_text()


def brain(**kw: Any) -> Any:
    args = {"upstream": "http://127.0.0.1:1", "model": "qwen3.8-27b", "worker_config": None}
    return router.brain_config(argparse.Namespace(**{**args, **kw}))


def test_the_brain_takes_a_workers_own_settings() -> None:
    path = ROOT / "config.pedrogpt.example.json"
    own = json.loads(path.read_text())["model"]
    got = brain(worker_config=path)
    assert got.model_dump()["sampling"] == own["sampling"]
    assert (got.thinking, got.max_tokens, got.timeout_s) == (False, 256, 30)
    assert (got.base_url, got.allow_remote) == ("http://127.0.0.1:1", False)
    with pytest.raises(SystemExit, match=r"is for qwen3\.8-27b"):
        brain(worker_config=path, model="lfm3-audio-2b")


@pytest.mark.parametrize("config", [None, ROOT / "config.pedrogpt.example.json"])
def test_the_brain_is_always_on_this_machine(config: Path | None) -> None:
    with pytest.raises(ValueError, match="not loopback"):
        brain(upstream="http://pedrogpt:8000", worker_config=config)


def test_a_run_pauses_while_pedro_is_live(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [True, True, False]
    slept: list[float] = []
    monkeypatch.setattr(live, "pedro_is_live", lambda: answers.pop(0))
    monkeypatch.setattr(live.time, "sleep", slept.append)
    live.wait_while_live()
    assert slept == [live.POLL_S] * 2


def test_p95_is_the_nearest_rank() -> None:
    assert reporting.spread("x", range(1, 101)) == "| x | 100 | 50 | 95 | 100 |"
