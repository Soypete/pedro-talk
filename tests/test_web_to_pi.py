"""``routing.web_to_assistant``: what must be looked up now goes to Pi, and nothing of the owner's
but their own words goes with it. Offline."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from pedro_agents.contract import AssistantRequest
from pedro_bridge.result_voice import TEXT_LOOKING, TEXT_LOOKING_UP
from pedro_protocol import (
    AgentResult,
    DecodeError,
    Outcome,
    RequestHandedOver,
    RequestTaken,
    decode_line,
    encode_line,
)
from pedro_voice.speech import PhraseCache
from pedro_worker.answers import MAIL_NOTE, WEB_NOTE, WEB_SAID, Exchange, Kind, Talk
from pedro_worker.assistant import TEXT_BUSY, TEXT_WEB_NOT_READY
from pedro_worker.config import ModelConfig, RoutingConfig, WorkerConfig
from pedro_worker.model import ModelError, OpenAICompatibleModel
from pedro_worker.policy import build_evaluator
from pedro_worker.send_or_drop import (
    ASK_WEB,
    CHOICE_PROMPT,
    EXAMPLES,
    ONE_VOICE_EXAMPLES,
    ONE_VOICE_PROMPT,
    Choice,
    build_choice_request,
    choices,
)
from pedro_worker.speech import without_links
from pedro_worker.worker import TEXT_INVALID, TEXT_UNCLEAR, Worker

from .helpers import eventually
from .test_assistant_worker import REMIND as PI_REMINDS
from .test_assistant_worker import T0, FakeDriver, logged
from .test_email_to_assistant import HAND_OVER, SAID, WORDS, sent, settings
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_pi import quiet_for, session, take
from .test_moshi_result_voice import FakeTts
from .test_send_or_drop import SentModel
from .test_tool_loop import REMIND, calls, text
from .worker_fakes import ScriptedKei, config, utterance

WEB, MORE, ANSWER, JOB = Choice.WEB, Choice.MORE, Choice.ANSWER, Choice.JOB
SNOW = "will it snow in Lund tonight"
FORECAST = "Light snow after nine, says the weather service."


@pytest.fixture(autouse=True)
def _zone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pedro_worker.assistant.local_time_zone", lambda: "America/Denver")


def web_settings(root: Path, *, one_voice: bool = True) -> WorkerConfig:
    body = settings(root).model_dump()
    body["routing"] = RoutingConfig(send_or_drop=True, one_voice=one_voice, web_to_assistant=True)
    return WorkerConfig.model_validate(body)


class Owner:
    """Says one phrase after the other, each with the choice that the model makes."""

    def __init__(self, root: Path, driver: FakeDriver, *replies: Any, **mode: bool) -> None:
        cfg = web_settings(root, **mode)
        self.model = SentModel(*replies)
        evaluator = build_evaluator(cfg.kei, "pedro-realtime", client=ScriptedKei())
        self.worker = Worker(cfg, self.model, evaluator, driver=driver, pi_logs=root / "pi")
        self.now = T0
        self.worker.now = lambda: self.now
        self.seq = 0

    async def say(self, words: str, choice: Choice, name: str = "s1") -> AgentResult:
        self.seq += 1
        self.model.choice = choice
        u = utterance(words, seq=self.seq)
        return await self.worker.handle(type(u)(name, u.seq, 0, 1000, u.text, u.source))


def bare(request: AssistantRequest) -> bool:
    return request.context.history == () and request.context.active == ()


# The request ----------------------------------------------------------------------------------


@pytest.mark.parametrize("one_voice", [True, False])
async def test_a_web_question_goes_to_pi_in_the_owners_words(root: Path, one_voice: bool) -> None:
    driver = FakeDriver({"say": FORECAST})
    o = Owner(root, driver, one_voice=one_voice)
    result = await o.say(SNOW, WEB)
    assert (result.outcome, result.operation, result.text) == (Outcome.EXECUTED, ASK_WEB, FORECAST)
    assert [r.task for r in driver.requests] == [SNOW]
    assert o.model.asked == ["choose"]  # one small call, and Qwen never sees the answer
    taken, told = sent(o.worker)
    assert isinstance(taken, RequestTaken)
    assert not taken.own_words
    assert told == RequestHandedOver("s1", 1, web=True)
    assert decode_line(encode_line(result)) == result
    assert (
        json.loads((root / "audit" / "worker.jsonl").read_text().splitlines()[-1])["operation"]
        == ASK_WEB
    )


async def test_a_web_request_has_no_history_and_no_reminders(root: Path) -> None:
    """The sandbox allows the web only then. Both exist here, and an email request gets them."""
    driver = FakeDriver({"say": SAID}, {"say": FORECAST}, {"say": FORECAST}, {"say": SAID})
    o = Owner(root, driver, calls(HAND_OVER), calls(HAND_OVER))
    o.worker.store.create_reminder(T0 + timedelta(hours=1), "vet for Biscuit", key="a", now=T0)
    await o.say(WORDS, JOB)
    await o.say(SNOW, WEB)
    await o.say("and tomorrow", MORE)
    await o.say(WORDS, JOB)
    mail, web, more, later = driver.requests
    assert bare(web)
    assert bare(more)
    for request in (web, more):
        line = request.model_dump_json()
        assert not any(private in line for private in ("Ada", "mic check", "Biscuit"))
    assert mail.context.active != ()
    assert [e.pedro for e in later.context.history] == [SAID]  # and the web is not in there
    assert FORECAST not in later.model_dump_json()


def test_the_web_request_takes_nothing_private_at_all(root: Path) -> None:
    driver = FakeDriver()
    assistant = Owner(root, driver).worker.assistant
    assert assistant is not None
    assistant.remember(WORDS, SAID, now=T0)
    assert assistant.request("c", SNOW, now=T0, history=True).context.history != ()
    assert bare(assistant.web_request("c", SNOW, now=T0))
    with pytest.raises(TypeError):
        assistant.web_request("c", SNOW, now=T0, history=True)  # type: ignore[call-arg]


# Follow-ups -----------------------------------------------------------------------------------


async def test_a_follow_up_takes_the_earlier_web_questions_along(root: Path) -> None:
    driver = FakeDriver(*[{"say": FORECAST}] * 3)
    o = Owner(root, driver, text("You're welcome."))
    await o.say(SNOW, WEB)
    await o.say("and tomorrow?", MORE)
    await o.say("thank you", Choice.CHAT)
    await o.say("and in Malmo", MORE)
    assert [r.task for r in driver.requests[1:]] == [
        f"Before, I asked: {SNOW}. Now I ask: and tomorrow?",
        f"Before, I asked: {SNOW}. and tomorrow? Now I ask: and in Malmo",
    ]
    # What Qwen is told about it has no word from the web.
    assert o.model.last[1] == Exchange(SNOW, WEB_SAID)
    assert FORECAST not in str(o.model.recent)


async def test_a_new_web_question_leaves_the_old_ones_out(root: Path) -> None:
    driver = FakeDriver(*[{"say": FORECAST}] * 3)
    o = Owner(root, driver)
    await o.say(SNOW, WEB)
    await o.say("who won the bike race", WEB)
    await o.say("and last year", MORE)
    assert SNOW not in driver.requests[1].task
    assert driver.requests[2].task == (
        "Before, I asked: who won the bike race. Now I ask: and last year"
    )


@pytest.mark.parametrize(
    ("between", "reply"),
    [(JOB, calls(HAND_OVER)), (JOB, calls(REMIND)), (ANSWER, text("Frozen water."))],
)
async def test_pedro_asks_when_something_else_came_in_between(
    root: Path, between: Choice, reply: Any
) -> None:
    driver = FakeDriver({"say": FORECAST}, {"say": SAID})
    o = Owner(root, driver, reply)
    await o.say(SNOW, WEB)
    await o.say("something about Ada", between)
    before = len(driver.requests)
    result = await o.say("look that up", MORE)
    assert (result.outcome, result.text) == (Outcome.EXECUTED, TEXT_UNCLEAR)
    assert len(driver.requests) == before


async def test_pedro_asks_without_an_earlier_question(root: Path) -> None:
    driver = FakeDriver({"say": FORECAST})
    o = Owner(root, driver)
    assert (await o.say("and tomorrow", MORE)).text == TEXT_UNCLEAR
    await o.say(SNOW, WEB)
    assert (await o.say("and tomorrow", MORE, name="s2")).text == TEXT_UNCLEAR  # another session
    assert [r.task for r in driver.requests] == [SNOW]


async def test_an_old_web_question_is_forgotten(root: Path) -> None:
    o = Owner(root, FakeDriver({"say": FORECAST}))
    await o.say(SNOW, WEB)
    o.now = T0 + timedelta(minutes=11)
    assert (await o.say("and tomorrow", MORE)).text == TEXT_UNCLEAR


def test_a_long_chain_keeps_its_subject_and_its_end() -> None:
    talk = Talk()
    before: tuple[str, ...] = ()
    for seq, words in enumerate(["a", "b", "c", "d", "e"], 1):
        before = talk.web_before("s", T0)
        talk.begin("s", seq, Kind.WEB, words, T0, before)
    assert before == ("a", "c", "d")


def test_an_open_web_question_is_never_merged_into_an_answer() -> None:
    talk = Talk()
    talk.begin("s", 1, Kind.WEB, SNOW, T0)
    assert talk.waiting("s", T0, (1,)) == []
    assert talk.last("s", T0, (1,)) == Exchange(SNOW, "")


# What comes back ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [{"say": "Sure.", "proposal": PI_REMINDS},
     {"say": "Saved.", "draft": {"platform": "bluesky", "text": "Buy now"}}],
)  # fmt: skip
async def test_a_web_page_cannot_make_pi_change_anything(root: Path, answer: Any) -> None:
    o = Owner(root, FakeDriver(answer))
    result = await o.say(SNOW, WEB)
    assert (result.outcome, result.text) == (Outcome.INVALID_PROPOSAL, TEXT_INVALID)
    assert o.worker.store.active() == []
    assert not (root / "drafts").exists()


@pytest.mark.parametrize(
    ("said", "spoken"),
    [
        ("See www.example.org/a/b?c=1.", "See example.org."),
        ("It is at example.org, in short.", "It is at example.org, in short."),
        ("(weather.example.com/lund/today) says snow", "(weather.example.com) says snow"),
        ("It costs 3.50 and/or 4.5/5 stars, i.e. a lot.",) * 2,
        ("The U.S. team won 3-2. Then it rained.",) * 2,
    ],
)
async def test_no_link_is_read_aloud(root: Path, said: str, spoken: str) -> None:
    assert without_links(said) == spoken
    assert (await Owner(root, FakeDriver({"say": said})).say(SNOW, WEB)).text == spoken


def test_a_whole_url_is_only_its_site_too() -> None:
    """The contract already refuses a result with one."""
    assert without_links("at https://www.example.org:8080/x, today") == "at example.org, today"


# While Pi works -------------------------------------------------------------------------------


async def test_chat_goes_on_and_knows_what_is_going_on(root: Path) -> None:
    driver = FakeDriver({"say": FORECAST}, {"say": SAID})
    driver.go.clear()
    o = Owner(root, driver, text("Still looking."), calls(HAND_OVER), text("Still looking."))
    looking = asyncio.create_task(o.say(SNOW, WEB))
    await eventually(lambda: len(driver.requests) == 1)
    assert o.worker._handed_over.is_set()  # so the next phrase is taken
    await o.say("I like snow", Choice.CHAT)
    assert WEB_NOTE in o.model.notes[0]
    assert MAIL_NOTE not in o.model.notes[0]
    assert (await o.say("who won the bike race", WEB)).text == TEXT_BUSY
    driver.go.set()
    assert (await looking).text == FORECAST
    driver.go.clear()
    reading = asyncio.create_task(o.say(WORDS, JOB))
    await eventually(lambda: len(driver.requests) == 2)
    await o.say("busy day", Choice.CHAT)
    assert MAIL_NOTE in o.model.notes[1]
    driver.go.set()
    await reading


async def test_before_the_sandbox_is_ready_it_does_not_talk_about_email(root: Path) -> None:
    driver = FakeDriver()
    driver.ready.clear()
    o = Owner(root, driver)
    preparing = asyncio.create_task(o.worker.assistant.prepare())  # type: ignore[union-attr]
    await eventually(lambda: driver.prepares == 1)
    assert (await o.say(SNOW, WEB)).text == TEXT_WEB_NOT_READY
    driver.ready.set()
    await preparing


async def test_the_log_has_the_conversation(root: Path) -> None:
    o = Owner(root, FakeDriver({"say": FORECAST}))
    await o.say(SNOW, WEB)
    log = logged(o.worker)
    assert [e["choice"] for e in log if e["kind"] == "send_or_drop"] == ["WEB"]
    assert [e["result"]["say"] for e in log if e["kind"] == "assistant_result"] == [FORECAST]


# The setting ----------------------------------------------------------------------------------


@pytest.mark.parametrize("one_voice", [True, False])
def test_without_the_setting_the_choice_is_the_same_as_before(one_voice: bool) -> None:
    body = build_choice_request(ModelConfig(), "hello", None, one_voice=one_voice)
    examples = ONE_VOICE_EXAMPLES if one_voice else EXAMPLES
    assert body["messages"][0]["content"] == (ONE_VOICE_PROMPT if one_voice else CHOICE_PROMPT)
    assert len(body["messages"]) == 2 + 2 * len(examples)
    assert not {'"WEB"', '"MORE"'} & set(body["grammar"].split())


@pytest.mark.parametrize("one_voice", [True, False])
def test_with_it_the_model_is_told_about_every_choice(one_voice: bool) -> None:
    body = build_choice_request(ModelConfig(), "hello", None, one_voice=one_voice, web=True)
    offered = choices(one_voice=one_voice, web=True)
    system = body["messages"][0]["content"]
    assert all(system.count(f"\n{c}: ") == 1 for c in offered)
    assert system.count("Answer JOB, WEB, MORE, ANSWER") == 1
    assert all(f'"{c}"' in body["grammar"] for c in offered)
    shown = {m["content"] for m in body["messages"] if m["role"] == "assistant"}
    assert shown == {c.value for c in offered}


async def test_the_real_client_refuses_a_choice_that_was_not_offered() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "WEB"}}]})

    for on in (True, False):
        model = OpenAICompatibleModel(
            ModelConfig(), transport=httpx.MockTransport(handler), web_to_assistant=on
        )
        if on:
            assert await model.choose(SNOW, None) is WEB
        else:
            with pytest.raises(ModelError):
                await model.choose(SNOW, None)
        await model.aclose()


def test_it_needs_the_assistant_and_is_off_by_default(root: Path) -> None:
    assert not RoutingConfig().web_to_assistant
    body = config(root).model_dump()
    body["routing"] = RoutingConfig(send_or_drop=True, web_to_assistant=True)
    with pytest.raises(ValidationError, match="web_to_assistant needs assistant"):
        WorkerConfig.model_validate(body)


# The line -------------------------------------------------------------------------------------


def test_the_event_says_web_only_when_it_is() -> None:
    mail, web = RequestHandedOver("s", 1), RequestHandedOver("s", 1, web=True)
    assert b"web" not in encode_line(mail)
    assert [decode_line(encode_line(e)) for e in (mail, web)] == [mail, web]
    with pytest.raises(DecodeError):
        decode_line(encode_line(web).replace(b"true", b'"yes"'))


@pytest.mark.parametrize("web", [True, False])
async def test_pedro_says_what_he_is_doing(root: Path, web: bool) -> None:
    speaker = Speaker()
    async with session(root, speaker) as s:
        seq = take(s)
        await asyncio.sleep(0.15)
        s.voice.handed_over(RequestHandedOver(SESSION, seq, web=web))
        await quiet_for(s)
        assert speaker.spoken == [TEXT_LOOKING_UP if web else TEXT_LOOKING]


@pytest.mark.parametrize("web", [True, False])
async def test_the_line_is_made_at_startup_only_with_the_setting(root: Path, web: bool) -> None:
    tts = FakeTts()
    async with session(root, Speaker(), PhraseCache(tts), web_to_assistant=web) as s:
        await eventually(lambda: s.voice._reading is not None)
        assert TEXT_LOOKING in tts.asked
        assert (TEXT_LOOKING_UP in tts.asked) == web
