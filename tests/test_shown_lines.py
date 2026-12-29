"""The terminal shows the conversation as it is heard: You, Moshi and Pedro."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus
from websockets.typing import Origin

from pedro_bridge.moshi import PEDRO_LINE, MoshiKind, Who, kind_of, pedro_line
from pedro_bridge.moshi_words import HEARD, HELD, MUTED, MoshiWords
from pedro_bridge.result_voice import ResultVoice
from pedro_protocol import Outcome, RequestTaken
from pedro_voice.conversation import ConversationLog

from .asr_fakes import ogg_pages, silence, tone
from .helpers import eventually
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_client import Socket, module  # noqa: F401 - a fixture
from .test_moshi_mute import speak
from .test_moshi_result_voice import FakeTts
from .test_moshi_waits import DROPPED, session
from .test_one_voice_bridge import bridge, settings


def test_moshi_is_shown_only_when_it_was_heard() -> None:
    shown: list[str] = []
    now = [0.0]
    words = MoshiWords(
        ConversationLog(), "s", clock=lambda: now[0], wall=lambda: datetime.now(UTC),
        show=shown.append,
    )  # fmt: skip
    for text, fate in (
        (" Hi", HEARD),
        (" there.", HEARD),
        (" You have mail.", MUTED),
        (" Um", HELD),
    ):
        words.said(text, fate)
    words.flush()
    assert shown == ["Hi there."]


async def test_what_pedro_said_is_shown_and_a_split_answer_is_one_line(root: Path) -> None:
    speaker = Speaker()
    async with session(root, speaker, one_voice=True) as s:
        seq = s.say()
        s.voice.taken(RequestTaken(SESSION, seq, own_words=True))
        first, rest = "Parrots live for a very long time.", "Some of them reach the age of sixty."
        s.result(seq, Outcome.EXECUTED, f"{first} {rest}")
        await eventually(lambda: len(speaker.spoken) == 2)
        assert s.voice.take_lines() == [
            pedro_line(Who.PEDRO, first), pedro_line(Who.PEDRO, rest, more=True),
        ]  # fmt: skip
        s.result(s.say(), *DROPPED)
        await asyncio.sleep(0.2)
        assert s.voice.take_lines() == []


async def test_a_new_client_gets_nothing_from_before(root: Path) -> None:
    async with session(root, Speaker()) as s:
        s.voice.show(Who.PEDRO, "Two emails from Ada.")
        s.voice.session_start("another")
        assert s.voice.take_lines() == []


async def test_an_owner_client_without_an_origin_still_gets_the_line(root: Path) -> None:
    """The owner's client sends no Origin header and still receives the line Pedro said."""
    voice = ResultVoice(settings(root), FakeTts(), Speaker(), None)
    got: list[bytes] = []
    async with bridge(root, voice) as running:
        url = f"ws://127.0.0.1:{running.port}/api/chat"
        async with connect(url, proxy=None, compression=None) as client:

            async def receive() -> None:
                async for message in client:
                    assert isinstance(message, bytes)
                    got.append(message)

            receiving = asyncio.create_task(receive())
            await speak(client, ogg_pages(np.concatenate([silence(480), tone(800), silence(1200)])))
            await eventually(lambda: running.counters.utterances_emitted == 1)
            await asyncio.sleep(0.3)
            receiving.cancel()
    lines = [m for m in got if m[0] == PEDRO_LINE]
    assert pedro_line(Who.YOU, "what is next") in lines


async def test_a_web_page_is_refused_before_a_session(root: Path) -> None:
    """Any page can open a WebSocket to this machine; the bridge refuses the upgrade itself."""
    voice = ResultVoice(settings(root), FakeTts(), Speaker(), None)
    async with bridge(root, voice) as running:
        url = f"ws://127.0.0.1:{running.port}/api/chat"
        with pytest.raises(InvalidStatus, match="403"):
            await connect(url, proxy=None, compression=None, origin=Origin("https://example.com"))
        assert running.counters.sessions == 0
        assert running.counters.browser_origin_refused == 1


async def test_shown_holds_lines_back_from_a_page_as_a_second_layer(root: Path) -> None:
    """Even if a page ever got a session, ``_shown`` gives it none of the owner's lines."""
    voice = ResultVoice(settings(root), FakeTts(), Speaker(), None)
    async with bridge(root, voice) as running:
        voice.session_start("s-second-layer")
        page = SimpleNamespace(request=SimpleNamespace(headers={"Origin": "https://example.com"}))
        owner = SimpleNamespace(request=SimpleNamespace(headers={}))
        voice.show(Who.PEDRO, "Two emails from Ada.")
        assert running._shown(page) == []  # type: ignore[arg-type]
        voice.show(Who.PEDRO, "Two emails from Ada.")
        assert running._shown(owner) == [pedro_line(Who.PEDRO, "Two emails from Ada.")]  # type: ignore[arg-type]


# The client -----------------------------------------------------------------------------------


class Terminal(io.StringIO):
    def __init__(self, *, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


async def shown(module: Any, *messages: bytes, tty: bool = True) -> str:  # noqa: F811
    out = Terminal(tty=tty)
    printer = module.Conversation(out)
    conn = module.PedroConnection(printer, Socket(*messages))
    await conn._recv_loop()
    assert conn.kinds == []  # nothing is left for Kyutai's client
    return out.getvalue()


TALK = (
    pedro_line(Who.YOU, "how old do parrots get"),
    pedro_line(Who.PEDRO, "Very old."),
    pedro_line(Who.PEDRO, "Some reach sixty.", more=True),
    pedro_line(Who.MOSHI, "Nice."),
)


async def test_the_terminal_has_one_line_for_each_turn(module: Any) -> None:  # noqa: F811
    assert (await shown(module, *TALK)).split("\n") == [
        "", "You: how old do parrots get", "Pedro: Very old. Some reach sixty.", "Moshi: Nice.",
    ]  # fmt: skip


async def test_the_conversation_never_lands_in_a_redirected_log(module: Any) -> None:  # noqa: F811
    assert await shown(module, *TALK, tty=False) == ""
    out = Terminal(tty=False)
    module.Conversation(out).print_token("hi")
    assert out.getvalue() == ""


async def test_control_characters_do_not_reach_the_terminal(module: Any) -> None:  # noqa: F811
    text = await shown(module, pedro_line(Who.PEDRO, "a\x1b[2Jb\nYou: c‮d"))
    assert text == "\nPedro: a [2Jb You: c d"


def test_both_sides_agree_on_the_line(module: Any) -> None:  # noqa: F811
    assert module.PEDRO_LINE == PEDRO_LINE
    assert [w.name.title() for w in Who] == list(module.NAMES)
    assert kind_of(pedro_line(Who.YOU, "x")) is None
    assert PEDRO_LINE not in list(MoshiKind)


def test_kyutais_own_printing_is_off(module: Any) -> None:  # noqa: F811
    out = Terminal(tty=True)
    printer = module.Conversation(out)
    printer.print_header()
    printer.print_pending()
    printer.print_token("hi")  # Moshi's own server, without the bridge
    assert out.getvalue() == "hi"
