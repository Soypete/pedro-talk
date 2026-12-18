"""Skill fetch: contract bounds, symlink refusal, and pinned-commit clone (offline)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pedro_agents.__main__ import main
from pedro_agents.skillfetch import SkillFetchError, clone_at_commit, copy_skill

FIXTURES = Path(__file__).parent / "fixtures" / "skills"  # src_root; skills live in skills/
COMMIT = "a" * 40
OTHER = "b" * 40
REPO = "https://github.com/example/skills"


def _skill(root: Path, name: str, body: str | None = None) -> Path:
    d = root / "skills" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(body if body is not None else f"---\nname: {name}\n---\nhi\n")
    return d


def _reason(fn: Any, *a: Any, **kw: Any) -> str:
    with pytest.raises(SkillFetchError) as ei:
        fn(*a, **kw)
    return ei.value.reason


def test_copy_skill_ok(tmp_path: Path) -> None:
    out = copy_skill(FIXTURES, "dinner", tmp_path / "dest")
    assert out == tmp_path / "dest" / "dinner"
    assert (out / "SKILL.md").read_text().startswith("---\nname: dinner")


def test_copy_skill_replaces_existing(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    (dest / "dinner").mkdir(parents=True)
    (dest / "dinner" / "stale.txt").write_text("x")
    copy_skill(FIXTURES, "dinner", dest)
    assert not (dest / "dinner" / "stale.txt").exists()


def test_frontmatter_under_metadata(tmp_path: Path) -> None:
    _skill(tmp_path, "meta", "---\nmetadata:\n  name: meta\n  version: 1\n---\n")
    assert copy_skill(tmp_path, "meta", tmp_path / "d").is_dir()


def test_fetch_refuses_symlink(tmp_path: Path) -> None:
    d = _skill(tmp_path, "evil-link")
    (tmp_path / "secret").write_text("s")
    os.symlink(tmp_path / "secret", d / "leak.txt")
    assert _reason(copy_skill, tmp_path, "evil-link", tmp_path / "d") == "symlink"
    assert not (tmp_path / "d" / "evil-link").exists()


def test_fetch_refuses_symlinked_skill_dir(tmp_path: Path) -> None:
    real = _skill(tmp_path / "elsewhere", "real")
    (tmp_path / "skills").mkdir()
    os.symlink(real, tmp_path / "skills" / "real")
    assert _reason(copy_skill, tmp_path, "real", tmp_path / "d") == "symlink"


def test_fetch_refuses_symlinked_skills_root(tmp_path: Path) -> None:
    _skill(tmp_path / "elsewhere", "x")
    os.symlink(tmp_path / "elsewhere" / "skills", tmp_path / "skills")
    assert _reason(copy_skill, tmp_path, "x", tmp_path / "d") == "symlink"


def test_fetch_refuses_submodule(tmp_path: Path) -> None:
    d = _skill(tmp_path, "sub")
    (d / "vendored").mkdir()
    (d / "vendored" / ".git").write_text("gitdir: ../../.git/modules/v")
    assert _reason(copy_skill, tmp_path, "sub", tmp_path / "d") == "symlink"
    d2 = _skill(tmp_path, "sub2")
    (d2 / ".gitmodules").write_text("[submodule]")
    assert _reason(copy_skill, tmp_path, "sub2", tmp_path / "d") == "symlink"


def test_fetch_name_mismatch(tmp_path: Path) -> None:
    _skill(tmp_path, "dinner", "---\nname: lunch\n---\n")
    assert _reason(copy_skill, tmp_path, "dinner", tmp_path / "d") == "name_mismatch"


def test_fetch_missing_frontmatter_name(tmp_path: Path) -> None:
    _skill(tmp_path, "dinner", "no frontmatter\n")
    assert _reason(copy_skill, tmp_path, "dinner", tmp_path / "d") == "name_mismatch"


def test_fetch_missing_skill(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    assert _reason(copy_skill, tmp_path, "nope", tmp_path / "d") == "missing"


def test_fetch_missing_skill_md(tmp_path: Path) -> None:
    (tmp_path / "skills" / "x").mkdir(parents=True)
    assert _reason(copy_skill, tmp_path, "x", tmp_path / "d") == "missing"


def test_fetch_too_many_files(tmp_path: Path) -> None:
    d = _skill(tmp_path, "big")
    for i in range(500):  # plus SKILL.md = 501
        (d / f"f{i}.txt").write_text("x")
    assert _reason(copy_skill, tmp_path, "big", tmp_path / "d") == "too_many_files"


def test_fetch_500_files_ok(tmp_path: Path) -> None:
    d = _skill(tmp_path, "big")
    for i in range(499):
        (d / f"f{i}.txt").write_text("x")
    copy_skill(tmp_path, "big", tmp_path / "d")


def test_fetch_file_too_large(tmp_path: Path) -> None:
    d = _skill(tmp_path, "fat")
    (d / "blob.bin").write_bytes(b"\0" * (2 * 1024 * 1024 + 1))
    assert _reason(copy_skill, tmp_path, "fat", tmp_path / "d") == "file_too_large"


def test_fetch_total_too_large(tmp_path: Path) -> None:
    d = _skill(tmp_path, "huge")
    for i in range(5):  # 5 x 2 MiB = 10 MiB > 8 MiB
        (d / f"b{i}.bin").write_bytes(b"\0" * (2 * 1024 * 1024))
    assert _reason(copy_skill, tmp_path, "huge", tmp_path / "d") == "too_large"


def test_fetch_skill_md_too_large(tmp_path: Path) -> None:
    _skill(tmp_path, "wide", "---\nname: wide\n---\n" + "x" * (256 * 1024))
    assert _reason(copy_skill, tmp_path, "wide", tmp_path / "d") == "skill_md_too_large"


@pytest.mark.parametrize("bad", ["../etc", "a/b", "", ".hidden", "x" * 65, "a b"])
def test_fetch_rejects_dotdot_name(tmp_path: Path, bad: str) -> None:
    assert _reason(copy_skill, FIXTURES, bad, tmp_path / "d") == "name_invalid"


class FakeRun:
    def __init__(self, head: str = COMMIT, fail_on: str | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.head = head
        self.fail_on = fail_on

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kw))
        rc = 1 if self.fail_on and self.fail_on in argv else 0
        out = self.head + "\n" if "rev-parse" in argv else ""
        return subprocess.CompletedProcess(argv, rc, out, "https://tok@x secret")


def test_clone_ok(tmp_path: Path) -> None:
    fake = FakeRun()
    assert clone_at_commit(REPO, COMMIT, tmp_path / "c", run=fake) == tmp_path / "c"
    assert any("init" in c[0] for c in fake.calls)
    assert any("fetch" in c[0] and COMMIT in c[0] and "--depth" in c[0] for c in fake.calls)
    assert any("checkout" in c[0] and "FETCH_HEAD" in c[0] for c in fake.calls)
    for _argv, kw in fake.calls:
        assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert kw["check"] is False
        assert kw["timeout"] == 120
        assert not kw.get("shell")


def test_clone_commit_mismatch(tmp_path: Path) -> None:
    assert _reason(clone_at_commit, REPO, COMMIT, tmp_path / "c", run=FakeRun(head=OTHER)) == (
        "commit_mismatch"
    )


def test_clone_refuses_zero_commit_before_subprocess(tmp_path: Path) -> None:
    fake = FakeRun()
    assert _reason(clone_at_commit, REPO, "0" * 40, tmp_path / "c", run=fake) == "commit_mismatch"
    assert fake.calls == []


@pytest.mark.parametrize(
    ("repo", "commit"),
    [("https://evil.example/x/y", COMMIT), (REPO, "main"), (REPO, "A" * 40), (REPO + "?x", COMMIT)],
)
def test_clone_validates_inputs(tmp_path: Path, repo: str, commit: str) -> None:
    fake = FakeRun()
    assert _reason(clone_at_commit, repo, commit, tmp_path / "c", run=fake) == "clone_failed"
    assert fake.calls == []


def test_clone_failure_reason_has_no_stderr(tmp_path: Path) -> None:
    with pytest.raises(SkillFetchError) as ei:
        clone_at_commit(REPO, COMMIT, tmp_path / "c", run=FakeRun(fail_on="fetch"))
    assert ei.value.reason == "clone_failed"
    assert "tok" not in str(ei.value)
    assert "secret" not in str(ei.value)


def test_clone_timeout_is_clone_failed(tmp_path: Path) -> None:
    def boom(argv: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, 120)

    assert _reason(clone_at_commit, REPO, COMMIT, tmp_path / "c", run=boom) == "clone_failed"


def test_clone_never_puts_token_in_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_ASKPASS", "/usr/local/bin/askpass")
    fake = FakeRun()
    clone_at_commit(REPO, COMMIT, tmp_path / "c", run=fake)
    for argv, kw in fake.calls:
        args = [a for a in argv if a != str(tmp_path / "c")]
        assert all("@" not in a and "token" not in a.lower() for a in args)
        assert kw["env"]["GIT_ASKPASS"] == "/usr/local/bin/askpass"
    assert any(REPO in a for argv, _kw in fake.calls for a in argv)


# --- CLI ---------------------------------------------------------------------


def _registry(tmp_path: Path, skills: tuple[str, ...] = ("dinner", "calendar")) -> Path:
    agents = [
        {
            "name": s,
            "description": "d",
            "skill": s,
            "kei_group": f"g-{s}",
            "capabilities": ["search"],
            "clis": [],
            "mcp": [],
            "model": "m",
        }
        for s in skills
    ]
    p = tmp_path / "agents.json"
    p.write_text(
        json.dumps({"version": 1, "skills_repo": REPO, "skills_commit": COMMIT, "agents": agents})
    )
    return p


def _fake_clone(src: Path) -> Any:
    def clone(repo: str, commit: str, into: Path, **kw: Any) -> Path:
        return src

    return clone


def test_cli_fetch_skills_ok(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    rc = main(
        ["fetch-skills", "--registry", str(_registry(tmp_path)), "--dest", str(dest)],
        clone=_fake_clone(FIXTURES),
    )
    assert rc == 0
    assert (dest / "dinner" / "SKILL.md").is_file()
    assert (dest / "calendar" / "SKILL.md").is_file()


def test_cli_fetch_skills_all_or_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = tmp_path / "dest"
    reg = _registry(tmp_path, ("dinner", "ghost"))
    rc = main(
        ["fetch-skills", "--registry", str(reg), "--dest", str(dest)], clone=_fake_clone(FIXTURES)
    )
    assert rc == 3
    assert "missing" in capsys.readouterr().err
    assert not (dest / "dinner").exists()


def test_cli_fetch_skills_clone_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def clone(repo: str, commit: str, into: Path, **kw: Any) -> Path:
        raise SkillFetchError("clone_failed")

    rc = main(
        ["fetch-skills", "--registry", str(_registry(tmp_path)), "--dest", str(tmp_path / "d")],
        clone=clone,
    )
    assert rc == 3
    assert "clone_failed" in capsys.readouterr().err


def test_cli_fetch_skills_bad_registry(tmp_path: Path) -> None:
    rc = main(["fetch-skills", "--registry", str(tmp_path / "none.json"), "--dest", str(tmp_path)])
    assert rc == 2


def test_cli_move_failure_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = tmp_path / "dest"
    (dest / "dinner").mkdir(parents=True)
    (dest / "dinner" / "old.txt").write_text("old")
    real = os.replace

    def flaky(src: Any, dst: Any) -> None:
        if ".stage-" in str(src) and Path(src).name == "calendar":
            raise OSError("boom")
        real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    rc = main(
        ["fetch-skills", "--registry", str(_registry(tmp_path)), "--dest", str(dest)],
        clone=_fake_clone(FIXTURES),
    )
    assert rc == 3
    assert "write_failed" in capsys.readouterr().err
    assert (dest / "dinner" / "old.txt").read_text() == "old"
    assert not (dest / "dinner" / "SKILL.md").exists()
    assert not (dest / "calendar").exists()


def test_copy_skill_replaces_symlinked_dest(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k")
    dest = tmp_path / "dest"
    dest.mkdir()
    os.symlink(outside, dest / "dinner")
    out = copy_skill(FIXTURES, "dinner", dest)
    assert not out.is_symlink()
    assert (out / "SKILL.md").is_file()
    assert [p.name for p in outside.iterdir()] == ["keep.txt"]


def test_cli_symlinked_dest_untouched(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k")
    dest = tmp_path / "dest"
    dest.mkdir()
    os.symlink(outside, dest / "dinner")
    rc = main(
        ["fetch-skills", "--registry", str(_registry(tmp_path)), "--dest", str(dest)],
        clone=_fake_clone(FIXTURES),
    )
    assert rc == 0
    assert not (dest / "dinner").is_symlink()
    assert (dest / "dinner" / "SKILL.md").is_file()
    assert [p.name for p in outside.iterdir()] == ["keep.txt"]
