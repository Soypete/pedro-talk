"""One log that says who spoke and when, in Moshi mode. Invented conversations only."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from websockets.asyncio.client import connect

from pedro_bridge import Bridge, BridgeConfig
from pedro_bridge.moshi_words import MAX_CHARS, MoshiWords
from pedro_bridge.result_voice import ResultVoice
from pedro_bridge.stt import LfmSttFactory
from pedro_protocol import AgentResult, Outcome
from pedro_protocol.ipc import OwnerSocket
from pedro_voice.conversation import ConversationLog
from pedro_voice.summary import read, render, render_times, waits
from pedro_worker.send_or_drop import Choice

from .asr_fakes import ogg_pages, silence, tone
from .helpers import eventually, fake_upstream, plain
from .test_moshi_approval import SESSION, Speaker
from .test_moshi_mute import Asr, speak
from .test_moshi_reminders import STRETCH
from .test_moshi_result_voice import FakeTts
from .test_moshi_taken import ask, voice_with
from .test_send_or_drop import SentModel, log
from .test_tool_loop import text, worker
from .worker_fakes import config, utterance

WALL = datetime(2026, 5, 4, 9, 0, tzinfo=UTC)


def entries(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def opened(root: Path) -> tuple[ConversationLog, Path]:
    out = ConversationLog()
    path = root / "dev" / "conversation.jsonl"
    out.open(path)
    return out, path


def test_moshis_pieces_become_lines_with_times(root: Path) -> None:
    out, path = opened(root)
    now = [50.0]
    words = MoshiWords(
        out, "s-1", clock=lambda: now[0], wall=lambda: WALL + timedelta(seconds=now[0] - 50)
    )
    for piece in (" Good", " mor", "ning."):
        words.said(piece, "heard")
        now[0] += 0.2
    words.said(" And", "muted")  # what became of the sound changed
    now[0] += 1.5
    words.tick()  # a pause
    words.said(" Well", "heard")
    words.flush()
    words.flush()
    got = [(e["text"], e["heard"], e["speaker"], e["session_id"]) for e in entries(path)]
    assert got == [
        ("Good morning.", "heard", "moshi", "s-1"),
        ("And", "muted", "moshi", "s-1"),
        ("Well", "heard", "moshi", "s-1"),
    ]
    first = entries(path)[0]
    assert datetime.fromisoformat(first["started"]) == WALL
    assert datetime.fromisoformat(first["ended"]) == WALL + timedelta(seconds=0.4)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    words.said("x" * MAX_CHARS, "heard")  # it never grows without end
    assert len(entries(path)) == 4


@pytest.mark.parametrize("cut", [False, True])
async def test_what_pedro_says_is_logged_with_its_sound(root: Path, cut: bool) -> None:
    speaker = Speaker()
    speaker.finishes = not cut
    async with voice_with(root, speaker) as voice:
        voice.log, path = opened(root)
        ask(voice, 2)
        with voice.log.about(voice.log.turn):
            voice.result(AgentResult(SESSION, 2, "c-2", None, Outcome.EXECUTED, "Ten."))
        await eventually(lambda: path.read_text().count("voice_spoken") == 1)
        [said] = entries(path)
    assert (said["speaker"], said["voice"], said["written_by"]) == ("pedro", "lfm3", "worker")
    assert (said["text"], said["played"], said["seq"]) == ("Ten.", not cut, 2)
    assert said["started"] <= said["ended"]


async def test_the_worker_says_who_wrote_an_answer(root: Path) -> None:
    for reply, by in ((text("Ten."), "qwen3.8-27b"), (text(""), "fixed")):
        w, _ = worker(root, SentModel(reply, choice=Choice.ANSWER), send_or_drop=True)
        w.config = w.config.model_copy(
            update={"model": w.config.model.model_copy(update={"model": "qwen3.8-27b"})}
        )
        await w.handle(utterance("how many"))
        assert log(root)[-1]["written_by"] == by
    heard = next(e for e in log(root) if e["kind"] == "utterance")
    assert (heard["speaker"], heard["session_id"], heard["seq"]) == ("owner", "s-test-1", 1)


async def test_the_bridge_logs_the_owner_and_moshi(root: Path) -> None:
    """Real sockets, Opus and phrase detection."""
    out, path = opened(root)
    voice = ResultVoice(config(root), FakeTts(), Speaker(), None, log=out)
    pages = ogg_pages(np.concatenate([silence(480), tone(800), silence(1200)]))
    async with fake_upstream() as up:
        cfg = BridgeConfig("127.0.0.1", 0, plain(up.port), max_sessions=1)
        stt = LfmSttFactory(Asr())  # type: ignore[arg-type]
        bridge = Bridge(cfg, stt, OwnerSocket.bind(root / "run" / "bridge.sock"), voice)
        await bridge.start()
        try:
            url = f"ws://127.0.0.1:{bridge.port}/api/chat"
            client = await connect(url, proxy=None, compression=None)
            for piece in (b"\x02 Well", b"\x02 hello."):
                await up.outbox.put(piece)
            await eventually(lambda: bridge.counters.upstream_messages == 2)
            await speak(client, pages)
            await eventually(lambda: "voice_heard" in path.read_text())
            voice.notification(STRETCH)
            await eventually(lambda: "voice_spoken" in path.read_text())
            await client.close()
            await eventually(lambda: "voice_moshi" in path.read_text())
        finally:
            await bridge.stop()
    by_kind = {e["kind"]: e for e in entries(path)}
    heard, moshi = by_kind["voice_heard"], by_kind["voice_moshi"]
    assert (heard["speaker"], heard["text"], heard["seq"]) == ("owner", "what is next", 1)
    long = datetime.fromisoformat(heard["ended"]) - datetime.fromisoformat(heard["started"])
    assert 0.7 < long.total_seconds() < 1.2
    assert (moshi["text"], moshi["heard"]) == ("Well hello.", "heard")
    assert moshi["session_id"] == heard["session_id"]
    reminder = by_kind["voice_spoken"]
    assert (reminder["written_by"], reminder["text"]) == ("reminder", STRETCH.text)
    assert reminder["correlation_id"] == STRETCH.correlation_id


# The summary ----------------------------------------------------------------------------------


def entry(kind: str, start: float, end: float, **fields: Any) -> str:
    at = [(WALL + timedelta(seconds=s)).isoformat() for s in (start, end)]
    base = {"ts": at[1], "correlation_id": "", "kind": kind, "started": at[0], "ended": at[1]}
    return json.dumps({**base, **fields})


def test_the_summary_reads_as_a_conversation_and_marks_two_voices() -> None:
    spoken = {"voice": "lfm3", "written_by": "worker", "play_ms": 2000, "correlation_id": "c"}
    request = {"session_id": "s", "seq": 1}
    lines = render(
        "\n".join(
            [
                entry("voice_spoken", 4, 6, text="Ten.", played=True, **spoken),
                entry("answer", 3, 3, text="Ten.", written_by="qwen", correlation_id="c"),
                entry("utterance", 2, 2, text="how many", correlation_id="c", **request),
                entry("voice_moshi", 5, 7, text="I think", heard="heard"),
                entry("voice_moshi", 2, 3, text="Hmm", heard="muted"),
                entry("voice_heard", 0, 2, text="how many", **request),
                "not json",
                entry("voice_spoken", 9, 10, text="Bye.", played=False, **spoken),
            ]
        )
    )
    said = [line for line in lines if line]
    assert [line.split("**")[1].split()[1] for line in said] == [
        "Owner", "Moshi", "Pedro", "Moshi", "Pedro",
    ]  # fmt: skip
    assert "nobody heard it" in said[1]
    assert "TWO" not in said[1]  # not heard, so not at the same time
    assert "written by qwen" in said[2]
    assert "TWO VOICES: 1.0 s together with Pedro" in said[3]
    assert "cut short" in said[4]


def test_the_wait_for_an_answer_in_parts() -> None:
    ids = {"correlation_id": "c", "session_id": "s", "seq": 1}
    heard = json.loads(entry("voice_heard", 0, 2, text="how many", session_id="s", seq=1))
    heard["ts"] = (WALL + timedelta(seconds=2.9)).isoformat()
    log = [
        json.dumps(heard),
        entry("send_or_drop", 3.1, 3.1, **ids),
        entry("voice_spoken", 3.5, 3.9, text="Let me look.", session_id="s", seq=1),  # no answer
        entry("answer", 4, 4, **ids),
        entry("voice_spoken", 5.5, 7, text="Ten.", **ids),
        entry("voice_spoken", 9, 10, text="More.", **ids),  # only the first sound counts
    ]
    [parts] = waits(read("\n".join(log)))
    assert parts == pytest.approx((0.9, 0.2, 0.9, 1.5))
    shown = "\n".join(render_times("\n".join(log)))
    assert "3.50" in shown
    assert "Ten" not in shown
    assert render_times("") == ["No answers with times."]


def test_the_line_before_an_answer_does_not_take_its_tools() -> None:
    request = {"session_id": "s", "seq": 1}
    ids = {"correlation_id": "c", **request}
    said = {"written_by": "fixed", "played": True}
    lines = render(
        "\n".join(
            [
                entry("utterance", 0, 1, text="any mail", **ids),
                entry("tool_call", 2, 2, operation="list_workflows", **ids),
                entry("voice_spoken", 3, 4, text="Let me look.", **request, **said),
                entry("voice_spoken", 5, 6, text="One.", **ids, **said),
            ]
        )
    )
    line, answer = [x for x in lines if "Pedro" in x]
    assert "written by fixed" in line
    assert ["tools" in line, "tools" in answer] == [False, True]


def test_a_log_without_the_voices_is_still_readable() -> None:
    lines = render(
        "\n".join(
            [
                entry("utterance", 0, 0, text="how many", correlation_id="c"),
                entry("answer", 1, 1, text="Ten.", correlation_id="c"),
            ]
        )
    )
    assert ["Owner" in lines[0], "Pedro" in lines[2]] == [True, True]


def test_the_summary_needs_nothing_of_this_project(tmp_path: Path) -> None:
    import subprocess
    import sys

    import pedro_voice.summary as module

    copy = tmp_path / "conversation_summary.py"
    copy.write_text(Path(module.__file__).read_text())
    made = tmp_path / "log.jsonl"
    made.write_text(entry("voice_heard", 0, 1, text="how many"))
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(copy), str(made)], capture_output=True, text=True, check=True
    )
    assert "Owner" in done.stdout
