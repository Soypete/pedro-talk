"""Bounded skill fetch: clone a public skills repo at a pinned commit, copy skills out.

Mirrors the ``skills_repo`` connector contract: skill folders under ``skills/``, each
with a ``SKILL.md`` whose frontmatter ``name`` equals the folder name. Errors carry a
fixed reason category and never echo git output (it can contain URLs).
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

MAX_FILES = 500
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_SKILL_MD_BYTES = 256 * 1024
GIT_TIMEOUT_S = 120

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_REPO_RE = re.compile(r"^https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


class SkillFetchError(Exception):
    """A refused fetch. ``reason`` is a fixed category."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _frontmatter_name(text: str) -> str | None:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    top: str | None = None
    meta: str | None = None
    in_meta = False
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indented = line[0] in " \t"
        if not indented:
            in_meta = line.strip() == "metadata:"
            key, _, val = line.partition(":")
            if key.strip() == "name":
                top = val.strip().strip("'\"")
        elif in_meta:
            key, _, val = line.strip().partition(":")
            if key.strip() == "name":
                meta = val.strip().strip("'\"")
    return top if top is not None else meta


def _validate(skill_dir: Path, name: str) -> None:
    files = 0
    total = 0
    stack = [skill_dir]
    while stack:
        cur = stack.pop()
        with os.scandir(cur) as it:
            entries = list(it)
        for e in entries:
            mode = e.stat(follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                raise SkillFetchError("symlink")
            if e.name == ".gitmodules":
                raise SkillFetchError("symlink")
            if stat.S_ISDIR(mode):
                if os.path.lexists(os.path.join(e.path, ".git")) and os.path.isfile(
                    os.path.join(e.path, ".git")
                ):
                    raise SkillFetchError("symlink")
                stack.append(Path(e.path))
            elif stat.S_ISREG(mode):
                size = e.stat(follow_symlinks=False).st_size
                files += 1
                if files > MAX_FILES:
                    raise SkillFetchError("too_many_files")
                if size > MAX_FILE_BYTES:
                    raise SkillFetchError("file_too_large")
                total += size
                if total > MAX_TOTAL_BYTES:
                    raise SkillFetchError("too_large")
            else:
                raise SkillFetchError("symlink")  # device, fifo, socket
    md = skill_dir / "SKILL.md"
    if not md.is_file():
        raise SkillFetchError("missing")
    if md.stat().st_size > MAX_SKILL_MD_BYTES:
        raise SkillFetchError("skill_md_too_large")
    if _frontmatter_name(md.read_text(encoding="utf-8", errors="replace")) != name:
        raise SkillFetchError("name_mismatch")


def copy_skill(src_root: Path, name: str, dest_dir: Path) -> Path:
    """Validate ``src_root/skills/<name>`` and copy it to ``dest_dir/<name>``."""
    if not _NAME_RE.fullmatch(name):
        raise SkillFetchError("name_invalid")
    skills = src_root / "skills"
    if skills.is_symlink():
        raise SkillFetchError("symlink")
    src = skills / name
    if src.is_symlink():
        raise SkillFetchError("symlink")
    if not src.is_dir():
        raise SkillFetchError("missing")
    _validate(src, name)
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / name
    tmp = Path(tempfile.mkdtemp(dir=dest_dir, prefix=f".{name}."))
    try:
        staged = tmp / name
        shutil.copytree(src, staged, symlinks=True)
        if final.is_symlink():
            final.unlink()  # never follow a symlinked destination
        elif final.exists():
            shutil.rmtree(final)
        os.replace(staged, final)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return final


def clone_at_commit(
    repo_url: str,
    commit: str,
    into: Path,
    *,
    run: Callable[..., Any] = subprocess.run,
) -> Path:
    """Fetch exactly ``commit`` (depth 1) into ``into`` and verify HEAD equals it."""
    if commit == "0" * 40:
        raise SkillFetchError("commit_mismatch")
    if not _REPO_RE.fullmatch(repo_url) or not _COMMIT_RE.fullmatch(commit):
        raise SkillFetchError("clone_failed")
    into.mkdir(parents=True, exist_ok=True)
    # Credentials, if any, come only from the caller's GIT_ASKPASS environment.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def git(*args: str) -> Any:
        try:
            res = run(
                ["git", "-C", str(into), *args],
                check=False,
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_S,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError):
            raise SkillFetchError("clone_failed") from None
        if res.returncode != 0:
            raise SkillFetchError("clone_failed")
        return res

    git("init", "--quiet")
    git("fetch", "--quiet", "--depth", "1", repo_url, commit)
    git("checkout", "--quiet", "--detach", "FETCH_HEAD")
    head = git("rev-parse", "HEAD").stdout.strip()
    if head != commit:
        raise SkillFetchError("commit_mismatch")
    return into
