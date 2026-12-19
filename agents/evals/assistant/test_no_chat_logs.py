"""No chat log of these agents is in git, not even from an eval (owner, 2026-12-06).

The same rules as tests/test_no_chat_logs.py.
"""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).resolve().parents[2]
RAW_NAMES = (
    "transcript*.jsonl", "conversation*.jsonl", "audit*.jsonl", "server-errors.jsonl",
    "*.wav", "*.ogg", "*.opus",
)
RAW_FOLDERS = {"raw", "out", "audio", "sessions"}


def is_raw(path: str) -> bool:
    p = PurePosixPath(path)
    if p.is_relative_to("evals/results"):
        return p.name not in {"scores.json", "SUMMARY.md"}
    return any(p.match(name) for name in RAW_NAMES) or bool(RAW_FOLDERS & set(p.parts[:-1]))


def git(*args: str) -> list[str]:
    done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    if done.returncode not in (0, 1):
        pytest.skip("not a git checkout")
    return done.stdout.splitlines()


def test_no_raw_conversation_file_is_tracked() -> None:
    assert [p for p in git("ls-files") if is_raw(p)] == []


def test_gitignore_covers_raw_files_and_nothing_that_is_tracked() -> None:
    raw = [
        "evals/raw/run/anything.json",
        "evals/out/qwen/assistant/transcripts.jsonl",
        "evals/results/run/transcripts.jsonl",
        "evals/results/run/run.log",
        "assistant/sessions/a.jsonl",
        "assistant/conversation-1.jsonl",
        "answer.wav",
    ]
    assert all(is_raw(p) for p in raw)
    assert git("check-ignore", "--no-index", *raw) == raw
    assert git("ls-files", "--cached", "--ignored", "--exclude-standard") == []
