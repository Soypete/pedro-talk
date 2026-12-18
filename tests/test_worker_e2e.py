"""Bridge and worker together over real owner-only sockets, plus the worker command."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterator

from websockets.asyncio.client import connect

from pedro_bridge import FixtureLine, FixtureScript
from pedro_protocol import AgentResult, Outcome, decode_line, encode_line
from pedro_protocol.ipc import LineWriter, OwnerSocket
from pedro_worker.config import WorkerConfig
from pedro_worker.policy import build_evaluator
from pedro_worker.worker import Worker

from .helpers import STEP_S, audio, eventually, fake_upstream, plain, running_bridge, short_dir
from .worker_fakes import SCHEDULE_3PM, ScriptedKei, ScriptedModel, config, utterance


@contextlib.asynccontextmanager
async def running_worker(worker: Worker) -> AsyncIterator[None]:
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    try:
        yield
    finally:
        stop.set()
        await task


async def read_result(cfg: WorkerConfig) -> AgentResult:
    await eventually(cfg.result_socket.exists)
    reader, _ = await asyncio.open_unix_connection(cfg.result_socket)
    line = await asyncio.wait_for(reader.readline(), STEP_S)
    event = decode_line(line)
    assert isinstance(event, AgentResult)
    return event


async def test_spoken_request_reaches_kei_and_comes_back_as_a_result() -> None:
    script = FixtureScript((FixtureLine(3, "check my email every day at 3pm"),))
    async with fake_upstream() as up, running_bridge(plain(up.port), script) as t:
        root = t.socket_path.parent.parent
        cfg = config(root).model_copy(update={"utterance_socket": t.socket_path})
        kei, model = ScriptedKei(), ScriptedModel(SCHEDULE_3PM)
        worker = Worker(cfg, model, build_evaluator(cfg.kei, "pedro-realtime", client=kei))
        async with running_worker(worker):
            await eventually(lambda: worker.counters.connects == 1)
            await eventually(lambda: t.bridge._writer._reader is not None)
            speaker = asyncio.create_task(read_result(cfg))
            client = await connect(f"ws://127.0.0.1:{t.port}/api/chat", proxy=None)
            for n in range(3):
                await client.send(audio(n))
            result = await speaker
            await client.close()
        assert model.asked == ["check my email every day at 3pm"]
        assert (result.outcome, result.operation, result.utterance_seq) == (
            Outcome.NEEDS_CONFIRMATION, "schedule_workflow", 1,
        )  # fmt: skip
        assert result.session_id.startswith("s-")
        assert [c["tool"] for c in kei.calls] == ["schedule_workflow"]
        assert not cfg.result_socket.exists()  # removed on stop


async def test_bad_lines_on_the_utterance_socket_are_rejected() -> None:
    root = short_dir()
    try:
        cfg = config(root)
        fake_bridge = LineWriter(OwnerSocket.bind(cfg.utterance_socket))
        await fake_bridge.start()
        worker = Worker(
            cfg, ScriptedModel(None), build_evaluator(cfg.kei, "x", client=ScriptedKei())
        )
        async with running_worker(worker):
            await eventually(lambda: fake_bridge._reader is not None)
            not_an_utterance = AgentResult("s-1", 1, "c1", None, Outcome.NO_ACTION, "")
            await fake_bridge.write(b'{"schema_version":3,"event":{"type":"run_shell"}}\n')
            await fake_bridge.write(encode_line(not_an_utterance))
            await fake_bridge.write(encode_line(utterance()))
            await eventually(lambda: worker.counters.no_action == 1)
        assert (worker.counters.lines_rejected, worker.counters.utterances_received) == (2, 1)
        await fake_bridge.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_worker_command_starts_and_stops_cleanly() -> None:
    root = short_dir()
    proc: subprocess.Popen[str] | None = None
    try:
        cfg_path = root / "worker.json"
        results = root / "run" / "results.sock"
        cfg_path.write_text(
            json.dumps(
                {
                    "utterance_socket": str(root / "run" / "bridge.sock"),
                    "result_socket": str(results),
                    "identity": {"user_id": "owner"},
                    "state_db": str(root / "state" / "pedro.sqlite3"),
                }
            )
        )
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, our own module
            [sys.executable, "-m", "pedro_worker", "--config", str(cfg_path)],
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 60
        while not results.exists():
            assert proc.poll() is None
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert stat.S_IMODE(os.lstat(results).st_mode) == 0o600
        proc.send_signal(signal.SIGINT)
        _, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, err
        assert not results.exists()
        assert "every operation will be denied" in err  # no kei socket configured
        assert json.loads(err.strip().splitlines()[-1])["utterances_received"] == 0

        cfg_path.write_text(json.dumps({"utterance_socket": "a", "result_socket": "b", "x": 1}))
        bad = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "pedro_worker", "--config", str(cfg_path)],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        assert bad.returncode == 2
        assert bad.stderr.startswith("pedro-worker: invalid config")
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        shutil.rmtree(root, ignore_errors=True)
