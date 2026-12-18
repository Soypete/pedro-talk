"""The conversation log: secrets removed, 14 days kept, safe with two writers."""

from __future__ import annotations

import json
import os
import stat
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from pedro_worker.redact import redact, redact_text
from pedro_worker.transcript import TranscriptLog, prune_pi_logs

CASES = [
    json.loads(line)
    for line in (Path(__file__).parent / "fixtures" / "redaction-cases.jsonl")
    .read_text()
    .splitlines()
]
T0 = datetime(2026, 12, 6, 12, tzinfo=UTC)


def entries(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_the_cases_shared_with_pis_log(case: dict[str, Any]) -> None:
    assert redact_text(case["input"], case["known"]) == case["want"]


def test_nested_values_and_secret_fields_are_redacted() -> None:
    value = {"headers": [{"Authorization": "abc"}], "n": 3, "password": "", "text": "hello"}
    assert redact(value) == {**value, "headers": [{"Authorization": "[REDACTED:field]"}]}


def test_secrets_never_reach_the_file(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEI_RUNTIME_TOKEN", "placeholder-credential")
    path = root / "logs" / "conversation.jsonl"
    log = TranscriptLog(path)
    log.record("c1", "utterance", text='say "placeholder-credential" and kh_live_DUMMYdummy00 🙂')
    [entry] = entries(path)
    assert entry["text"] == 'say "[REDACTED:known]" and [REDACTED:kei_token] 🙂'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_entries_are_deleted_after_14_days(root: Path) -> None:
    path, clock = root / "logs" / "conversation.jsonl", [T0]
    log = TranscriptLog(path, now=lambda: clock[0])
    log.record("old", "utterance", text="a")
    clock[0] += timedelta(days=13)
    log.record("newer", "utterance", text="b")
    assert [e["correlation_id"] for e in entries(path)] == ["old", "newer"]
    clock[0] += timedelta(days=1, minutes=1)
    log.record("now", "utterance", text="c")
    assert [e["correlation_id"] for e in entries(path)] == ["newer", "now"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    clock[0] += timedelta(days=30)
    TranscriptLog(path, now=lambda: clock[0])  # at start too
    assert path.read_text() == ""


def test_two_writers_lose_nothing_while_one_prunes(root: Path) -> None:
    path, clock = root / "logs" / "conversation.jsonl", [T0]
    worker = TranscriptLog(path, now=lambda: clock[0])
    for n in range(20):
        worker.record(f"old-{n}", "utterance")
    clock[0] += timedelta(days=15)
    voice = TranscriptLog(root / "logs" / "other.jsonl", now=lambda: clock[0])
    voice._path = path  # opened before the old entries were pruned

    def write(log: TranscriptLog, name: str) -> None:
        for n in range(200):
            log.record(f"{name}-{n}", "utterance")
            log._pruned_at = T0  # prune on every write

    threads = [threading.Thread(target=write, args=a) for a in ((worker, "w"), (voice, "v"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(e["correlation_id"] for e in entries(path)) == sorted(
        f"{name}-{n}" for name in "wv" for n in range(200)
    )


def test_old_assistant_logs_are_deleted_and_nothing_else(root: Path) -> None:
    logs = root / "pi"
    logs.mkdir()
    target = root / "elsewhere.jsonl"
    target.write_text("keep")
    old = (T0 - timedelta(days=14, minutes=1)).timestamp()
    gone = ["0123abcd.jsonl", "0123abcd.1.jsonl", ".0123abcd.partial"]
    for name in [*gone, "notes.txt", "Upper.jsonl"]:
        (logs / name).write_text("x")
        os.utime(logs / name, (old, old))
    (logs / "new.jsonl").write_text("x")
    os.utime(logs / "new.jsonl", (T0.timestamp(), T0.timestamp()))
    (logs / "link.jsonl").symlink_to(target)
    assert prune_pi_logs(logs, now=T0) == 3
    assert sorted(p.name for p in logs.iterdir()) == [
        "Upper.jsonl", "link.jsonl", "new.jsonl", "notes.txt",
    ]  # fmt: skip
    assert prune_pi_logs(root / "missing", now=T0) == 0
