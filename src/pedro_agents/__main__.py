"""Command line entry point for the skill-bound agents."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from pedro_agents.policycheck import KeiCliChecker, PolicyChecker
from pedro_agents.registry import RegistryError, load_registry
from pedro_agents.render import RenderError, render_config
from pedro_agents.skillfetch import SkillFetchError, clone_at_commit, copy_skill

CloneFn = Callable[[str, str, Path], Path]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pedro-agents")
    sub = parser.add_subparsers(dest="command")
    render = sub.add_parser("render", help="render the OpenCode config, gated by Kei")
    render.add_argument("--registry", type=Path, default=Path("agents.json"))
    render.add_argument("--workspace", required=True)
    render.add_argument("--out", type=Path, required=True)
    render.add_argument("--model-base-url", required=True)
    fetch = sub.add_parser("fetch-skills", help="fetch each agent's skill at the pinned commit")
    fetch.add_argument("--registry", type=Path, default=Path("agents.json"))
    fetch.add_argument("--dest", type=Path, required=True)
    return parser


def write_atomic(path: Path, text: str) -> None:
    """Temp file in the same directory, then ``os.replace``; mode 0644."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _render(args: argparse.Namespace, checker: PolicyChecker | None) -> int:
    try:
        reg = load_registry(args.registry)
    except RegistryError as exc:
        print(f"pedro-agents render: registry refused ({exc.reason})", file=sys.stderr)
        return 2
    checker = checker or KeiCliChecker(args.workspace)
    try:
        config = render_config(reg, checker, model_base_url=args.model_base_url)
    except RenderError as exc:
        print(f"pedro-agents render: refused ({exc.reason})", file=sys.stderr)
        for item in exc.denied:
            print(item, file=sys.stderr)
        return 3
    write_atomic(args.out, json.dumps(config, indent=2) + "\n")
    return 0


def _fetch_skills(args: argparse.Namespace, clone: CloneFn) -> int:
    try:
        reg = load_registry(args.registry)
    except RegistryError as exc:
        print(f"pedro-agents fetch-skills: registry refused ({exc.reason})", file=sys.stderr)
        return 2
    dest: Path = args.dest
    try:
        dest.mkdir(parents=True, exist_ok=True)
        with (
            tempfile.TemporaryDirectory() as work,
            tempfile.TemporaryDirectory(dir=dest, prefix=".stage-") as stage,
        ):
            src = clone(reg.skills_repo, reg.skills_commit, Path(work) / "repo")
            names = list(dict.fromkeys(a.skill for a in reg.agents))
            for name in names:  # stage everything first; any failure aborts with nothing written
                copy_skill(src, name, Path(stage))
            _install(Path(stage), dest, names)
    except SkillFetchError as exc:
        print(f"pedro-agents fetch-skills: refused ({exc.reason})", file=sys.stderr)
        return 3
    except OSError:
        print("pedro-agents fetch-skills: refused (write_failed)", file=sys.stderr)
        return 3
    return 0


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _install(stage: Path, dest: Path, names: list[str]) -> None:
    """Move staged skills into ``dest``; on any failure restore what was there before."""
    backups: dict[str, Path] = {}
    moved: list[str] = []
    try:
        for name in names:  # rename (never follow) any existing entry aside
            final = dest / name
            if final.is_symlink() or final.exists():
                backup = stage / f".bak-{name}"
                os.replace(final, backup)
                backups[name] = backup
        for name in names:
            os.replace(stage / name, dest / name)
            moved.append(name)
    except BaseException:
        for name in moved:
            _remove(dest / name)
        for name, backup in backups.items():
            os.replace(backup, dest / name)
        raise
    # backups live in the stage dir and are deleted with it, only after every move succeeded


def main(
    argv: Sequence[str] | None = None,
    *,
    checker: PolicyChecker | None = None,
    clone: CloneFn = clone_at_commit,
) -> int:
    """``checker`` and ``clone`` are for offline tests; the command line uses the real ones."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    if args.command is None:
        parser.print_usage(sys.stderr)
        return 2
    if args.command == "render":
        return _render(args, checker)
    if args.command == "fetch-skills":
        return _fetch_skills(args, clone)
    print(f"pedro-agents {args.command}: not implemented", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
