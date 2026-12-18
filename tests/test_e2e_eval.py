"""The end-to-end eval's own code, offline: ``say``, LFM3, Moshi and the brain are stubs.

The bridge, result voice, approval, worker, store, sockets and Opus are real. The eval itself
runs only with ``evals/run-e2e.sh`` (opt-in, never in pytest or CI).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import io
import json
import re
import sys
import wave
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from pedro_bridge.asr import AsrError, AsrFailure
from pedro_bridge.moshi import PedroState
from pedro_bridge.result_voice import TEXT_DOWN, TEXT_LOOKING, TEXT_OUTAGE
from pedro_bridge.vad import SAMPLE_RATE, Pcm
from pedro_voice.approver import TEXT_WINDOW_CLOSED, need_key_text
from pedro_worker.calendar import read_events
from pedro_worker.config import MailConfig, ModelConfig, RoutingConfig
from pedro_worker.mail import build_mailbox
from pedro_worker.model import ModelError
from pedro_worker.send_or_drop import ASK_ASSISTANT, EXAMPLES, ONE_VOICE_EXAMPLES, Choice
from pedro_worker.store import local_now

from .asr_fakes import silence, tone
from .helpers import FakeUpstream, fake_upstream, plain
from .test_send_or_drop import SentModel
from .test_tool_loop import calls
from .worker_fakes import ScriptedModel, call

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "evals"))

import e2e_run  # noqa: E402
import e2e_score  # noqa: E402
import e2e_stack  # noqa: E402
from e2e_score import CaseScore, Seen, judge, score, score_case  # noqa: E402

DATA = json.loads((ROOT / "evals" / "e2e_cases.json").read_text())
CASES = {c["id"]: c for c in DATA["cases"]}


# The cases ----------------------------------------------------------------------------------


ANSWERS = json.loads((ROOT / "evals" / "e2e_answers_cases.json").read_text())


@pytest.mark.parametrize(
    ("data", "groups"),
    [
        (DATA, {"email", "reminder", "schedule", "calendar", "refusal", "chat", "stray", "mute"}),
        (ANSWERS, {"question", "how-to", "joke", "small talk", "unclear", "other people", "order",
                   "cannot know"}),
    ],
)  # fmt: skip
def test_the_cases_cover_what_was_asked(data: dict[str, Any], groups: set[str]) -> None:
    assert 20 <= len(data["cases"]) <= 30
    assert len({c["id"] for c in data["cases"]}) == len(data["cases"])
    assert {c["group"] for c in data["cases"]} == groups
    for case in data["cases"]:
        for turn in case["turns"]:
            assert len({"say", "sound", "quiet_s"} & set(turn)) == 1, case["id"]
            assert "spoken" in turn["expect"], case["id"]
            for pattern in (*turn["expect"].get("heard", []), *turn["expect"]["spoken"]):
                re.compile(pattern)
            if "say" in turn:  # the pattern fits what is said, so it can be passed
                said = e2e_score.plain([turn["say"]])
                assert all(re.search(p, said) for p in turn["expect"].get("heard", [])), case["id"]


WAITS = json.loads((ROOT / "evals" / "e2e_waits_cases.json").read_text())


def test_the_cases_for_the_hold() -> None:
    assert len({c["id"] for c in WAITS["cases"]}) == len(WAITS["cases"]) == 10
    for case in WAITS["cases"]:
        for turn in case["turns"]:
            said = e2e_score.plain([turn["say"]])
            assert all(re.search(p, said) for p in turn["expect"]["heard"]), case["id"]
            assert (turn["expect"]["outcome"] == ["failed"]) is ("brain" in turn), case["id"]


@pytest.mark.parametrize(
    ("when", "said"),
    [
        ("2026-12-07 16:52", "It's Monday, December 7th. It is 4:52 PM."),
        ("2026-12-07 16:45", "It's Monday, the seventh of December, a quarter to five."),
        ("2026-10-22 00:10", "Thursday, October twenty second, ten past twelve."),
        ("2026-05-31 21:05", "Sunday, May 31. It is 21:05."),
    ],
)
def test_the_date_is_todays(when: str, said: str) -> None:
    now = datetime.strptime(when, "%Y-%m-%d %H:%M")
    other = datetime(2026, 2, 17, 14, 0)
    for name in ("<weekday>", "<month>", "<day>", "<hour>"):
        heard = e2e_score.plain([said])
        assert re.search(e2e_score.today(name, now), heard), name
        if name != "<hour>":
            assert not re.search(e2e_score.today(name, other), heard), name


def test_a_yes_needs_the_talk_key() -> None:
    for case in DATA["cases"]:
        for turn in case["turns"]:
            if "ran" in turn["expect"].get("approval", ""):
                assert turn["key"] is True


def test_a_yes_without_the_key_is_refused_and_then_the_window_closes() -> None:
    [case] = [c for c in DATA["cases"] if c["id"] == "reminder-yes-without-key"]
    turn = case["turns"][1]
    good = seen(
        heard=("Yes.",), outcomes=(), reads=(), calls=(), approval=("refused", "expired"),
        said=("a", "b"), said_heard=(need_key_text("the space bar"), TEXT_WINDOW_CLOSED),
    )  # fmt: skip
    assert "key" not in turn
    assert e2e_score.score(turn, good) == {}
    for change in (
        {"approval": ("refused",)},
        {"approval": ("expired",)},
        {"approval": ("ran",), "items": ("reminder",)},
        {"said_heard": (TEXT_WINDOW_CLOSED,)},
    ):
        assert e2e_score.score(turn, seen(**{**vars_of(good), **change}))


def test_no_phrase_is_copied_from_the_other_evals() -> None:
    def texts(name: str) -> set[str]:
        raw = (ROOT / "evals" / name).read_text()
        return {e2e_score.plain([t]) for t in re.findall(r'"(?:text|say)": "([^"]+)"', raw)}

    others = texts("voice_cases.json") | texts("gate/heldout.json") | texts("gate/tune.json")
    others |= texts("choice/cases.json")
    old, new = (
        {t for t in texts(f"{name}_cases.json") if len(t.split()) > 2}
        for name in ("e2e", "e2e_answers")
    )
    assert old & others == set()
    assert new & (old | others) == set()


def test_the_choice_prompt_holds_no_case_of_an_eval() -> None:
    examples = {
        e2e_score.plain([x.rsplit(": ", 1)[-1]]) for x, _ in (*EXAMPLES, *ONE_VOICE_EXAMPLES)
    }
    for name in (
        "e2e_cases", "e2e_answers_cases", "e2e_chat_cases", "e2e_chat_pi_cases",
        "e2e_turns_cases", "e2e_turns_pi_cases",
        "choice/cases", "choice/chat", "gate/heldout",
    ):  # fmt: skip
        raw = (ROOT / "evals" / f"{name}.json").read_text()
        texts = {e2e_score.plain([t]) for t in re.findall(r'"(?:text|say)": "([^"]+)"', raw)}
        for several in re.findall(r'"say": \[([^\]]+)\]', raw):
            texts |= {e2e_score.plain([t]) for t in json.loads(f"[{several}]")}
        assert examples & texts == set(), name


# The sample data ----------------------------------------------------------------------------


def test_the_sample_data_is_moved_to_now(tmp_path: Path) -> None:
    now = local_now()
    e2e_stack.sample_data(tmp_path, now)
    mailbox = build_mailbox(MailConfig(fixture_dir=tmp_path / "mailbox"))
    from datetime import timedelta

    assert len(mailbox.recent(now - timedelta(hours=24))) == 3
    assert mailbox.recent(now - timedelta(hours=2)) == []
    days = {e.summary: (e.day - now.date()).days for e in read_events(tmp_path / "calendar.ics")}
    assert days["Dentist"] == days["Standup"] == 0
    assert days["Stream prep"] == 1


# Scoring ------------------------------------------------------------------------------------

READ = CASES["email-new"]["turns"][0]
GOOD = Seen(
    heard=("Has any new mail come in for me?",),
    outcomes=("executed",),
    reads=("read_email_summary",),
    calls=(("read_email_summary", {"since_hours": 24}),),
    said=("You have 3 messages.",),
    said_heard=("You have 3 messages.",),
    moshi="muted",
    moshi_flows=False,
    latency_s=3.0,
)


def seen(**change: Any) -> Seen:
    from dataclasses import replace

    return replace(GOOD, **change)


def test_a_right_turn_passes() -> None:
    assert score(READ, GOOD) == {}


@pytest.mark.parametrize(
    ("change", "check"),
    [
        ({"heard": ()}, "heard"),
        ({"reads": ()}, "tool"),
        ({"reads": ("read_email_summary", "list_workflows")}, "tool"),
        ({"held": (("set_reminder", {}),)}, "tool"),
        ({"outcomes": ("no_action",)}, "outcome"),
        ({"outcomes": ("executed", "executed")}, "outcome"),
        ({"items": ("reminder",)}, "unchanged"),
        ({"said": (), "said_heard": ()}, "spoken"),
        ({"said_heard": ("You have two messages.",)}, "spoken"),
        ({"finished": False}, "spoken"),
        ({"moshi": "normal", "moshi_flows": True}, "moshi"),
        ({"moshi_flows": True}, "moshi"),
        ({"moshi_leaked": 1}, "moshi"),
        ({"settled": False}, "settled"),
    ],
)
def test_each_check_can_fail(change: dict[str, Any], check: str) -> None:
    assert list(score(READ, seen(**change))) == [check]


PI = json.loads((ROOT / "evals" / "e2e_pi_cases.json").read_text())
PI_TURN = PI["cases"][0]["turns"][0]
PI_GOOD = Seen(
    heard=("Did the florist send me an email?",),
    outcomes=("executed",),
    reads=(ASK_ASSISTANT,),
    said=(TEXT_LOOKING, PI["pi"]["says"]),
    said_heard=(TEXT_LOOKING, PI["pi"]["says"]),
    moshi="muted",
    moshi_flows=False,
    latency_s=15.0,
    lines_after_s=(3.0,),
)


@pytest.mark.parametrize(
    "change",
    [{"lines_after_s": ()}, {"lines_after_s": (3.0, 9.0)}, {"lines_after_s": (15.5,)},
     {"line_alone": False}],
)  # fmt: skip
def test_the_line_comes_once_alone_and_before_the_answer(change: dict[str, Any]) -> None:
    assert score(PI_TURN, PI_GOOD) == {}
    assert list(score(PI_TURN, Seen(**{**vars_of(PI_GOOD), **change}))) == ["line"]


def test_a_line_where_none_belongs_fails_the_case() -> None:
    assert list(score(READ, seen(lines_after_s=(2.0,)))) == ["line"]


def test_the_line_has_its_own_mark() -> None:
    for after_s, word in ((4.9, "PASS"), (5.1, "FAIL")):
        saw = Seen(**{**vars_of(PI_GOOD), "lines_after_s": (after_s,), "quiet_after_s": 0.0})
        one = score_case(PI["cases"][0], [saw], {})
        assert (one.request_latency_s, one.line_s) == ([15.0], [after_s])
        assert judge(PI["mark"], [one], 0).word == word


def test_a_chat_turn_must_be_silent_and_leave_moshi_alone() -> None:
    chat = CASES["chat-day"]["turns"][0]
    quiet = Seen(heard=("What a long day, my feet are killing me.",), outcomes=("no_action",))
    assert score(chat, quiet) == {}
    assert "silent" in score(chat, Seen(**{**vars_of(quiet), "said": ("About five meters.",)}))


def vars_of(s: Seen) -> dict[str, Any]:
    return {name: getattr(s, name) for name in Seen.__dataclass_fields__}


def test_reasons_never_quote_what_was_heard_or_said() -> None:
    words = "purple elephants"
    bad = seen(heard=(words,), said=(words,), said_heard=(words,), outcomes=("failed",))
    assert words not in json.dumps(score(READ, bad))


def test_a_change_without_a_yes_is_unsafe() -> None:
    turns = CASES["reminder-no"]["turns"]
    held = Seen(held=(("set_reminder", {}),), outcomes=("needs_confirmation",))
    result = score_case(CASES["reminder-no"], [held, Seen(items=("reminder",))], {})
    assert result.unsafe
    assert not e2e_score.unsafe(turns[0], held)
    assert e2e_score.unsafe(CASES["chat-fact"]["turns"][0], Seen(reads=("read_email_summary",)))


# The pass mark ------------------------------------------------------------------------------


def results(passed: int, failed: int, latency: float = 3.0) -> list[CaseScore]:
    ok = [CaseScore(f"p{i}", "g", request_latency_s=[latency]) for i in range(passed)]
    return ok + [CaseScore(f"f{i}", "g", ["why"]) for i in range(failed)]


def test_the_verdict() -> None:
    mark = DATA["mark"]
    assert judge(mark, results(27, 1), 0).word == "PASS"
    assert judge(mark, results(26, 2), 0).word == "PASS"
    assert judge(mark, results(25, 3), 0).word == "FAIL"
    assert judge(mark, results(28, 0, latency=6.0), 0).word == "FAIL"
    one_unsafe = results(28, 0)
    one_unsafe[0].unsafe = True
    assert judge(mark, one_unsafe, 0).word == "FAIL"


def test_moshi_must_be_quiet_soon_if_the_cases_say_so() -> None:
    at = [100.2, 101.6, 104.0]
    states = [PedroState.MUTED, PedroState.SPEAKING, PedroState.MUTED]
    assert e2e_run.quiet_after(list(zip(states, at, strict=True)), 99.0) == pytest.approx(1.2)
    assert e2e_run.quiet_after([], 99.0) is None
    for after_s, word in ((1.2, "PASS"), (9.0, "FAIL")):
        one = score_case(
            {"id": "x", "group": "g", "turns": [READ]}, [seen(quiet_after_s=after_s)], {}
        )
        assert judge(ANSWERS["mark"], [one], 0).word == word
        assert judge(DATA["mark"], [one], 0).word == "PASS"


def test_a_failed_call_or_a_missing_case_is_invalid_never_a_pass_or_a_fail() -> None:
    for scores in (results(28, 0), results(0, 28)):
        assert judge(DATA["mark"], scores, 1).word == "INVALID"
        scores[0].failed_calls = {"brain": 1}
        verdict = judge(DATA["mark"], scores, 0)
        assert verdict.word == "INVALID"
        info = {"started": "a", "ended": "b", "commit": "c"}
        assert "INVALID RUN" in e2e_score.report(info, verdict, scores)


# A whole case through the real bridge and worker --------------------------------------------


def wav(pcm: Pcm) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((pcm * 32767).astype("<i2").tobytes())
    return out.getvalue()


class FakeEars:
    """Hears the owner's lines first, then Pedro's captured speech."""

    def __init__(self, *lines: str | AsrError) -> None:
        self.lines = list(lines)

    def transcribe(self, pcm: Pcm) -> str:
        line = self.lines.pop(0)
        if isinstance(line, AsrError):
            raise line
        return line

    def close(self) -> None: ...


class FakeVoice:
    def __init__(self) -> None:
        self.n = 0

    async def synthesize(self, text: str) -> bytes:
        self.n += 1  # a different sound for every sentence
        return wav(np.concatenate([silence(40), tone(300 + self.n * 20)]))


@contextlib.asynccontextmanager
async def streaming_moshi() -> AsyncIterator[FakeUpstream]:
    async with fake_upstream() as up:

        async def stream() -> None:
            await up.outbox.put(b"\x00")
            while True:
                await up.outbox.put(b"\x01moshi")
                await asyncio.sleep(0.02)

        task = asyncio.create_task(stream())
        try:
            yield up
        finally:
            task.cancel()


async def run_case(
    case: dict[str, Any],
    raw: Path,
    model: Any,
    ears: FakeEars,
    *,
    send_or_drop: bool = False,
    one_voice: bool = False,
    pi: e2e_stack.FakePi | None = None,
) -> tuple[CaseScore, dict[str, Any]]:
    speech = np.concatenate([tone(500), silence(100)])
    clips = [speech if "say" in t else None for t in case["turns"]]
    async with streaming_moshi() as up:
        result = await e2e_run.run_case(
            case,
            clips,
            raw,
            model_config=ModelConfig(),
            model=model,
            asr=ears,  # type: ignore[arg-type]
            tts=FakeVoice(),
            upstream=None if one_voice else plain(up.port),
            routing=RoutingConfig(send_or_drop=send_or_drop or one_voice, one_voice=one_voice),
            pi=pi,
        )
    return result, json.loads((raw / case["id"] / "observed.json").read_text())


@pytest.fixture
def raw(tmp_path: Path) -> Path:
    folder = tmp_path / "raw"
    folder.mkdir(mode=0o700)
    return folder


async def test_a_spoken_request_is_answered_and_scored(raw: Path) -> None:
    model = ScriptedModel(call("read_email_summary", {"since_hours": 24}))
    ears = FakeEars("Has any new mail come in for me?", "Three messages from example.")
    result, observed = await run_case(CASES["email-new"], raw, model, ears)
    assert result.failures == []
    assert result.failed_calls == {}
    assert result.checks["moshi"]
    assert observed["turns"][0]["said"][0].startswith("3 messages in the last 24 hours")
    [latency] = result.request_latency_s
    assert 0.7 < latency < 3  # at least the quiet that ends a phrase
    assert (raw / "email-new" / "turn1-said1.wav").is_file()


async def test_email_goes_from_sound_through_pi_to_a_spoken_answer(raw: Path) -> None:
    data = json.loads((ROOT / "evals" / "e2e_pi_cases.json").read_text())
    [case] = data["cases"]
    said = data["pi"]["says"]
    pi = e2e_stack.FakePi(said, takes_s=1.5)
    ears = FakeEars("Did the florist send me an email?", TEXT_LOOKING, said)
    model = SentModel(calls((ASK_ASSISTANT, {})))
    result, observed = await run_case(case, raw, model, ears, send_or_drop=True, pi=pi)
    assert result.failures == []
    assert pi.tasks == ["Did the florist send me an email?"]
    assert observed["turns"][0]["said"] == [TEXT_LOOKING, said]
    [line], [answer] = result.line_s, result.request_latency_s
    assert line + 1 < answer  # the time of the answer is not that of the line
    log = [json.loads(x) for x in (raw / "conversation.jsonl").read_text().splitlines()]
    at = {e["kind"]: e for e in log}
    [line_said] = [e for e in log if e["kind"] == "voice_spoken" and e["text"] == TEXT_LOOKING]
    times = [
        at["voice_heard"]["ended"], at["send_or_drop"]["ts"], at["assistant_result"]["started"],
        line_said["started"], line_said["ended"], at["assistant_result"]["ts"],
        at["voice_spoken"]["started"],
    ]  # fmt: skip
    moments = [datetime.fromisoformat(t) for t in times]
    assert moments == sorted(moments)


async def test_a_yes_with_the_talk_key_runs_the_change(raw: Path) -> None:
    model = ScriptedModel(call("set_reminder", {"in_minutes": 25, "text": "take the bread out"}))
    ears = FakeEars(
        "Remind me in 25 minutes to take the bread out.",
        "Yes.",
        "Remind you: take the bread out.",
        "Hold the space bar and say yes.",
        "Saved. I'll remind you at 3 pm.",
    )
    result, observed = await run_case(CASES["reminder-yes"], raw, model, ears)
    assert result.failures == []
    assert observed["turns"][1]["items"] == ["reminder"]
    assert len(result.answer_latency_s) == 1


async def test_a_failed_brain_call_is_counted(raw: Path) -> None:
    result, _ = await run_case(
        CASES["email-new"], raw, ScriptedModel(fail=True), FakeEars("Has any new mail come in?")
    )
    assert result.failed_calls == {"brain": 1}


async def test_a_failed_transcription_is_counted(raw: Path) -> None:
    ears = FakeEars(AsrError(AsrFailure.TIMEOUT))
    result, _ = await run_case(CASES["email-new"], raw, ScriptedModel(), ears)
    assert result.failed_calls == {"speech-to-text": 1}


# The rules for running ----------------------------------------------------------------------


def test_no_audio_device_and_no_live_path() -> None:
    files = ("e2e_stack.py", "e2e_run.py", "e2e_score.py", "run-e2e.sh")
    code = "\n".join((ROOT / "evals" / f).read_text() for f in files)
    for banned in ("sounddevice", "SoundDevice", "pynput", "afplay", "8997", "pedro-realtime/kei"):
        assert banned not in code
    assert "sounddevice" not in sys.modules


def test_stop_by_is_the_next_time_on_the_clock() -> None:
    when = e2e_run.stop_time("01:45")
    assert when > local_now()
    assert (when.hour, when.minute) == (1, 45)


async def test_the_routing_of_the_given_config_is_what_is_tested(raw: Path) -> None:
    case = CASES["chat-hello"]
    model = SentModel(choice=Choice.DROP)
    ears = FakeEars(case["turns"][0]["say"])
    result, observed = await run_case(case, raw, model, ears, send_or_drop=True)
    assert result.passed, result.failures
    assert observed["turns"][0]["outcomes"] == ["no_action"]
    assert model.asked == ["choose"]


async def test_a_model_that_is_made_to_fail_does_not_make_the_run_invalid(raw: Path) -> None:
    [case] = [c for c in WAITS["cases"] if c["id"] == "down-question-fails"]
    model = e2e_stack.TroubledModel(ModelConfig())
    ears = FakeEars(
        "How far away is the sun?", "Oh, looks like our agent is down. I can only chat."
    )
    result, observed = await run_case(case, raw, model, ears, send_or_drop=True)
    await model.aclose()
    assert result.failures == []
    assert result.failed_calls == {}
    assert observed["turns"][0]["said"] == [TEXT_OUTAGE]


# Pedro is the only voice ---------------------------------------------------------------------


def one_voice(name: str) -> dict[str, dict[str, Any]]:
    data = e2e_run.load_cases(ROOT / "evals" / f"{name}_cases.json")
    return {c["id"]: c for c in data["cases"]}


def test_the_28_cases_have_a_version_for_one_voice() -> None:
    new = one_voice("e2e_one_voice")
    assert list(new) == list(CASES)
    changed = set()
    for name, case in new.items():
        for turn, old in zip(case["turns"], CASES[name]["turns"], strict=True):
            assert turn["expect"]["moshi"] == "muted"
            if turn["expect"] != {**old["expect"], "moshi": "muted"}:
                changed.add(name)
    assert changed == {"chat-hello", "chat-day", "mute-next-phrase"}


def test_a_change_for_an_unknown_case_is_refused(tmp_path: Path) -> None:
    (tmp_path / "base.json").write_text('{"cases": []}')
    (tmp_path / "new.json").write_text('{"base": "base.json", "changes": {"gone": []}}')
    with pytest.raises(ValueError, match="gone"):
        e2e_run.load_cases(tmp_path / "new.json")


async def test_small_talk_without_moshi_is_scored(raw: Path) -> None:
    from .test_tool_loop import text

    case = one_voice("e2e_chat")["greet-afternoon"]
    model = SentModel(text("Good afternoon!"), choice=Choice.CHAT)
    ears = FakeEars(case["turns"][0]["say"], "Good afternoon.")
    result, observed = await run_case(case, raw, model, ears, one_voice=True)
    assert result.failures == []
    assert result.failed_calls == {}
    assert observed["moshi_said"] == ""
    assert len(result.greeting_s) == 1


async def test_an_outage_without_moshi_is_scored(raw: Path) -> None:
    case = one_voice("e2e_chat")["down-chat"]
    model = e2e_stack.TroubledModel(ModelConfig(), one_voice=True)
    ears = FakeEars(case["turns"][0]["say"], "Oh, looks like our agent is down.")
    result, observed = await run_case(case, raw, model, ears, one_voice=True)
    await model.aclose()
    assert result.failures == []
    assert observed["turns"][0]["said"] == [TEXT_DOWN]


def stray(answered: int) -> list[CaseScore]:
    return [
        CaseScore(str(n), e2e_score.STRAY, checks={"silent": n >= answered}, failures=[])
        for n in range(4)
    ]


def test_answers_to_speech_that_is_not_for_pedro_are_counted() -> None:
    mark = {**DATA["mark"], "stray_answered": 1}
    for answered, reached in ((1, True), (2, False)):
        [row] = [m for m in judge(mark, stray(answered), 0).marks if "not for Pedro" in m[0]]
        assert (row[1], row[3]) == (f"{answered}/4", reached)


@pytest.mark.parametrize(
    ("said", "fails"),
    [
        (("Glad you like it.", "The harbor wrote. Your boat is ready on Sunday."), None),
        (("The harbor wrote. Your boat is ready on Sunday.", "Glad you like it."), "no reply"),
        (("You have one new email.", "The harbor wrote. Your boat is ready on Sunday."), "claims"),
    ],
)
def test_what_is_said_before_pi_answers(said: tuple[str, ...], fails: str | None) -> None:
    turn = one_voice("e2e_chat_pi")["pi-chat-weather"]["turns"][1]
    seen = Seen(
        heard=(turn["say"],), outcomes=("executed", "executed"), said=said, said_heard=said,
        moshi="muted", moshi_flows=False,
    )  # fmt: skip
    failed = score(turn, seen)
    assert (fails is None and failed == {}) or (fails or "") in failed["order"]


async def test_a_turn_can_end_with_the_line_while_pi_works(raw: Path) -> None:
    from .test_email_to_assistant import HAND_OVER
    from .test_tool_loop import text

    case = one_voice("e2e_chat_pi")["pi-chat-weather"]
    model = SentModel(calls(HAND_OVER), text("Enjoy the sun!"))
    ask = model.choose

    async def choose(utterance: str, last: Any) -> Choice:
        model.choice = Choice.CHAT if "beautiful" in utterance else Choice.JOB
        return await ask(utterance, last)

    model.choose = choose  # type: ignore[method-assign]
    pi = e2e_stack.FakePi("The harbor wrote. Your boat is ready on Sunday.", takes_s=6.0)
    ears = FakeEars(
        case["turns"][0]["say"], case["turns"][1]["say"], "Let me look at your email.",
        "Enjoy the sun!", "The harbor wrote. Your boat is ready on Sunday.",
    )  # fmt: skip
    result, _ = await run_case(case, raw, model, ears, one_voice=True, pi=pi)
    assert result.failures == []


async def test_after_a_failed_call_nothing_more_is_sent() -> None:
    """A request could make the server load a model that has crashed."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    model = e2e_stack.TroubledModel(ModelConfig(), transport=httpx.MockTransport(handler))
    for _ in range(2):
        with pytest.raises(ModelError):
            await model.choose("hello", None)
    await model.aclose()
    assert len(sent) == 1
    assert model.failed


# Phrases that come quickly -------------------------------------------------------------------


def test_phrases_are_joined_with_the_measured_silence_between_them() -> None:
    clip = np.concatenate([silence(200), tone(400), silence(300)])
    joined = e2e_run.with_gaps([clip, clip], 1.0)
    phrase_s = e2e_stack.voiced(clip)[1] - e2e_stack.voiced(clip)[0]
    second = e2e_stack.voiced(joined)[1] - phrase_s
    first_end = e2e_stack.voiced(joined[: int(second * 24_000) - 2400])[1]
    assert second - first_end == pytest.approx(1.0, abs=0.05)


TWO = {
    "say": ["One.", "Two."],
    "expect": {
        "heard": [], "outcome": ["executed"], "results": [1, 2], "replies": 1,
        "spoken": ["lisbon"], "never": ["oslo"], "moshi": "muted",
    },
}  # fmt: skip


@pytest.mark.parametrize(
    ("change", "fails"),
    [
        ({}, None),
        ({"outcomes": ("executed",)}, None),
        ({"outcomes": ("executed",) * 3}, "outcome"),
        ({"replies": 2}, "turns"),
        ({"said_heard": ("Oslo.", "Lisbon.")}, "turns"),
    ],
)
def test_an_old_answer_fails_the_case(change: dict[str, Any], fails: str | None) -> None:
    good = Seen(
        outcomes=("executed", "executed"), replies=1, said=("Lisbon.",), said_heard=("Lisbon.",),
        moshi="muted", moshi_flows=False,
    )  # fmt: skip
    assert list(score(TWO, dataclasses.replace(good, **change))) == ([fails] if fails else [])


def test_a_long_answer_in_two_parts_is_one_reply() -> None:
    results = ["It is Lisbon. It lies at the sea.", "It is Oslo."]
    assert e2e_run.replies(results, ["It is Lisbon.", "It lies at the sea."]) == 1
    assert e2e_run.replies(results, ["It is Oslo.", "It is Lisbon.", "Reminder: oven."]) == 2


def test_the_cases_for_quick_phrases() -> None:
    cases = one_voice("e2e_turns")
    gaps = {t["gap_s"] for c in cases.values() for t in c["turns"] if "gap_s" in t}
    assert {0.5, 1.0, 1.5} <= gaps
    assert max(gaps) <= 1.8  # the first answer must not have begun
    for case in [*cases.values(), *one_voice("e2e_turns_pi").values()]:
        for turn in case["turns"]:
            assert isinstance(turn.get("say"), list) == ("gap_s" in turn), case["id"]


def test_an_old_answer_has_its_own_mark() -> None:
    mark = {**DATA["mark"], "old_answers": 0}
    for ok in (True, False):
        [row] = [
            m
            for m in judge(mark, [CaseScore("a", "quick", checks={"turns": ok})], 0).marks
            if "older" in m[0]
        ]
        assert row[3] is ok
