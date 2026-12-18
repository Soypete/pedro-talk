"""No chat log is in git, not even from an eval (owner, 2026-12-06)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "evals"))

from publish import SCORES, clean_file, publish, without_text  # noqa: E402

RAW_NAMES = (
    "transcript*.jsonl",
    "routing.jsonl",
    "heard.jsonl",
    "worker-loop.json",
    "server-errors.jsonl",
    "conversation*.jsonl",
    "audit*.jsonl",
    "*.wav",
    "*.ogg",
    "*.opus",
)
RAW_FOLDERS = {"raw", "audio", "sessions"}


def is_raw(path: str) -> bool:
    """A raw conversation file. In a results folder, everything but scores and summaries."""
    p = PurePosixPath(path)
    if p.is_relative_to("evals/results"):
        return p.name not in SCORES | {"SUMMARY.md"}
    return any(p.match(name) for name in RAW_NAMES) or bool(RAW_FOLDERS & set(p.parts[:-1]))


def git(*args: str) -> list[str]:
    binary = shutil.which("git")
    if binary is None:
        pytest.skip("no git")
    done = subprocess.run(  # noqa: S603 - fixed arguments
        [binary, *args], cwd=ROOT, capture_output=True, text=True, check=False, timeout=30
    )
    if done.returncode != 0:
        pytest.skip("not a git checkout")
    return done.stdout.splitlines()


def test_no_raw_conversation_file_is_tracked() -> None:
    assert [p for p in git("ls-files") if is_raw(p)] == []


def test_gitignore_covers_raw_files_and_nothing_that_is_tracked() -> None:
    raw = [
        "evals/raw/run/anything.json",
        "evals/audio/a.wav",
        "evals/results/run/heard.jsonl",
        "evals/results/run/spoken.suite.json",
        "evals/results/run/routing/transcripts.jsonl",
        "evals/results/run/worker-loop.json",
        "sessions/2026/conversation.jsonl",
        "audit.jsonl",
        "answer.wav",
    ]
    assert all(is_raw(p) for p in raw)
    assert git("check-ignore", "--no-index", *raw) == raw
    assert git("ls-files", "--cached", "--ignored", "--exclude-standard") == []


def test_hand_written_cases_and_fixtures_are_not_raw() -> None:
    for path in ("evals/voice_cases.json", "evals/gate/heldout.json", "fixtures/a.v3.jsonl"):
        assert not is_raw(path)


def test_publish_copies_scores_only(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    (raw / "routing").mkdir(parents=True)
    for name in ("report.md", "heard.jsonl", "routing/benchmark.json", "routing/transcripts.jsonl"):
        (raw / name).write_text("{}")
    out = tmp_path / "out"
    publish(raw, out)
    found = sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())
    assert found == ["report.md", "routing/benchmark.json"]


def test_published_reasons_hold_no_reply_and_no_text_argument() -> None:
    page = "error: Exception: HTTP 502: <html> what the server said </html> "
    assert without_text(f"repeat 1/3: {page}; repeat 2/3: {page}") == (
        "repeat 1/3: error: Exception: HTTP 502; repeat 2/3: error: Exception: HTTP 502"
    )
    assert without_text(f"| a-1 | {page.strip()} |") == "| a-1 | error: Exception: HTTP 502 |"
    wrong = "invalid first call to x: argument 'request' is {}, expected 'b'"
    for said in ("'tell my sister'", '"tell my sister\'s dog"'):
        assert without_text(wrong.format(said)) == wrong.format("other text")
    for kept in ("1200", "None", "'podcast-inbox'", "'draft_post'", "'list_workflows'", "'15:00'"):
        assert without_text(wrong.format(kept)) == wrong.format(kept)
    free = "invalid first call to x: argument 'agent' is 'call my sister', expected 'socials'"
    assert "sister" not in without_text(free)


def test_committed_scores_are_clean() -> None:
    for path in git("ls-files", "evals/results"):
        name = PurePosixPath(path).name
        if name in SCORES:
            text = (ROOT / path).read_text()
            old = json.loads(text) if name.endswith(".json") else text
            new = clean_file(name, text)
            assert (json.loads(new) if name.endswith(".json") else new) == old, path


def test_gate_results_quote_only_the_hand_written_cases() -> None:
    gate = ROOT / "evals" / "gate"
    cases = {
        c["id"]: c["text"]
        for name in ("tune.json", "heldout.json")
        for c in json.loads((gate / name).read_text())
    }
    for path in sorted((gate / "results").glob("*.txt")):
        for line in path.read_text().splitlines():
            found = re.fullmatch(r"  (?:SEND|DROP) wrong \d+x (\S+): (.*)", line)
            if found:
                assert cases[found[1]] == found[2], path.name
            else:
                score_line = r"(lfm3|qwen), |  (real requests|other speech|median|PASS|FAIL)"
                assert re.match(score_line, line), path.name


@pytest.mark.parametrize("script", ["run-voice.sh", "run-routing.sh"])
def test_runners_write_raw_output_owner_only_to_the_ignored_folder(script: str) -> None:
    text = (ROOT / "evals" / script).read_text()
    assert "umask 077" in text
    assert 'out="$here/raw/' in text
    assert 'publish.py "$out" "$scores"' in text
