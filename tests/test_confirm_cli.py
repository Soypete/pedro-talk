"""``pedro-worker confirm <id>`` and the scheduler running inside ``Worker.run``."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest

from pedro_worker.__main__ import confirm_command, main
from pedro_worker.confirm import TEXT_NO_PENDING
from pedro_worker.policy import build_evaluator
from pedro_worker.store import Store, local_now
from pedro_worker.worker import Worker

from .test_scheduler import FakeSink
from .worker_fakes import ScriptedKei, ScriptedModel, config


def write_config(root: Path) -> Path:
    cfg = config(root)
    path = root / "worker.json"
    path.write_text(cfg.model_dump_json())
    return path


def test_confirm_of_an_unknown_id_exits_1(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["confirm", "p-00000000", "--config", str(write_config(root))]) == 1
    assert capsys.readouterr().out.strip() == TEXT_NO_PENDING


def test_confirm_needs_a_well_formed_id(root: Path) -> None:
    with pytest.raises(SystemExit) as info:
        main(["confirm", "wf-1; rm -rf ~", "--config", str(write_config(root))])
    assert info.value.code == 2


def test_confirm_without_kei_configured_is_denied(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(root)
    pending = Store.open(cfg.state_db).add_pending(
        "set_reminder", {"in_minutes": 5, "text": "tea"}, now=local_now()
    )
    assert main(["confirm", pending.id, "--config", str(write_config(root))]) == 1
    assert "no longer allowed" in capsys.readouterr().out
    assert Store.open(cfg.state_db).active() == []


async def test_confirm_command_with_kei_allowing_creates_the_item(root: Path) -> None:
    cfg = config(root)
    store = Store.open(cfg.state_db)
    pending = store.add_pending(
        "schedule_workflow", {"operation": "read_email_summary", "daily_at": "15:00"},
        now=local_now(),
    )  # fmt: skip
    evaluator = build_evaluator(cfg.kei, "pedro-realtime", client=ScriptedKei())
    code, text = await confirm_command(cfg, pending.id, evaluator=evaluator)
    assert (code, text) == (0, "Saved as wf-1: your email summary every day at 15:00.")
    assert [i.id for i in store.active()] == ["wf-1"]


async def test_the_running_worker_delivers_a_due_reminder(root: Path) -> None:
    cfg = config(root).model_copy(update={"schedule_tick_s": 0.05})
    store = Store.open(cfg.state_db)
    now = local_now()
    store.create_reminder(
        now + timedelta(milliseconds=100), "stretch", key="k", now=now - timedelta(seconds=1)
    )
    sink = FakeSink()
    evaluator = build_evaluator(cfg.kei, "pedro-realtime", client=ScriptedKei())
    w = Worker(cfg, ScriptedModel(), evaluator, sink=sink)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run(stop))
    for _ in range(100):
        if sink.delivered:
            break
        await asyncio.sleep(0.02)
    stop.set()
    await task
    assert sink.delivered == [("wf-1", "Reminder: stretch")]
    assert json.loads(json.dumps(w.counters.__dict__))["fires"] == 1
