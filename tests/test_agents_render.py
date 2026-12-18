"""Kei-gated OpenCode config rendering, offline."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pedro_agents.__main__ import main
from pedro_agents.policycheck import KeiCliChecker, targets
from pedro_agents.registry import BUILTIN_AGENTS, Registry, load_registry
from pedro_agents.render import RenderError, render_config

REGISTRY = Path(__file__).resolve().parent / "fixtures" / "agents.opencode.json"
"""The OpenCode-era registry the golden render was made from."""
GOLDEN = Path(__file__).parent / "fixtures" / "opencode.agents.json"
URL = "http://glm-server:8000/v1"


class Fake:
    """Allows (group, target) pairs from a set; records every ask."""

    def __init__(self, allow: set[tuple[str, str]] | None = None, everything: bool = False):
        self.allow = allow or set()
        self.everything = everything
        self.asked: list[tuple[str, str]] = []

    def allowed(self, target: str, group: str) -> bool:
        self.asked.append((target, group))
        return self.everything or (group, target) in self.allow


@pytest.fixture
def reg() -> Registry:
    return load_registry(REGISTRY)


def test_render_matches_golden(reg: Registry) -> None:
    got = render_config(reg, Fake(everything=True), model_base_url=URL)
    assert got == json.loads(GOLDEN.read_text())


def test_render_refuses_when_one_target_denied(reg: Registry) -> None:
    allow = {(a.kei_group, t) for a in reg.agents for t in targets(a)}
    allow.discard(("pedro-dinner-agent", "shell:pantry"))
    with pytest.raises(RenderError) as exc:
        render_config(reg, Fake(allow), model_base_url=URL)
    assert exc.value.denied == ["dinner:shell:pantry"]


def test_agent_blocks_do_not_share_grants(reg: Registry) -> None:
    # A checker that would allow shell:ics for the calendar group only.
    fake = Fake(
        {("pedro-dinner-agent", "skill:dinner"), ("pedro-dinner-agent", "shell:pantry"),
         ("pedro-calendar-agent", "skill:calendar"), ("pedro-calendar-agent", "shell:ics"),
         ("pedro-calendar-agent", "shell:pantry")}
    )  # fmt: skip
    cfg = render_config(reg, fake, model_base_url=URL)
    dinner, calendar = cfg["agent"]["dinner"], cfg["agent"]["calendar"]
    assert "ics" not in dinner["permission"]["bash"]
    assert "calendar" not in dinner["permission"]["skill"]
    assert "pantry" not in calendar["permission"]["bash"]
    assert "dinner" not in calendar["permission"]["skill"]
    # Every ask used the asking agent's own group.
    assert ("shell:ics", "pedro-dinner-agent") not in fake.asked


def test_dinner_denied_when_only_calendar_group_allows(reg: Registry) -> None:
    fake = Fake(
        {("pedro-calendar-agent", "shell:pantry"), ("pedro-calendar-agent", "skill:dinner")}
    )
    with pytest.raises(RenderError):
        render_config(reg, fake, model_base_url=URL)


def test_builtin_agents_disabled(reg: Registry) -> None:
    cfg = render_config(reg, Fake(everything=True), model_base_url=URL)
    for name in BUILTIN_AGENTS:
        assert cfg["agent"][name] == {"disable": True}
    assert cfg["permission"] == {"*": "deny"}
    assert cfg["autoupdate"] is False
    assert cfg["share"] == "disabled"
    for a in reg.agents:
        p = cfg["agent"][a.name]["permission"]
        assert p["*"] == p["bash"]["*"] == p["skill"]["*"] == "deny"


def _runner(exc: Exception | None = None, code: int = 0, out: str = "") -> Any:
    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if exc:
            raise exc
        return subprocess.CompletedProcess(argv, code, out, "")

    return run


def test_policy_check_error_fails_closed(reg: Registry) -> None:
    checker = KeiCliChecker("Main", run=_runner(subprocess.TimeoutExpired("kei", 10)))
    assert checker.allowed("skill:dinner", "pedro-dinner-agent") is False
    with pytest.raises(RenderError):
        render_config(reg, checker, model_base_url=URL)


def test_kei_checker_nonzero_exit_is_deny() -> None:
    checker = KeiCliChecker("Main", run=_runner(code=1, out='{"decision": "allow"}'))
    assert checker.allowed("skill:dinner", "pedro-dinner-agent") is False


@pytest.mark.parametrize("out", ["", "allow", "[]", '{"decision": "deny"}', '{"decision": "ask"}'])
def test_kei_checker_unparseable_or_deny(out: str) -> None:
    checker = KeiCliChecker("Main", run=_runner(out=out))
    assert checker.allowed("skill:dinner", "pedro-dinner-agent") is False


@pytest.mark.parametrize(
    ("out", "expected"),
    [
        ('{"decision": "deny", "allowed": true}', False),
        ('{"decision": "allow", "allowed": false}', False),
        ('{"decision": "allow"}', True),
        ('{"allowed": true}', True),
        ('{"decision": "allow", "allowed": true}', True),
        ("{}", False),
        ('{"decision": "ALLOW"}', False),
        ('{"allowed": "true"}', False),
    ],
)
def test_kei_checker_signals_must_agree(out: str, expected: bool) -> None:
    checker = KeiCliChecker("Main", run=_runner(out=out))
    assert checker.allowed("skill:dinner", "pedro-dinner-agent") is expected


def test_kei_checker_allow_and_argv() -> None:
    seen: list[list[str]] = []

    def run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        assert kw["timeout"] == 10.0
        return subprocess.CompletedProcess(argv, 0, '{"decision": "allow"}', "")

    assert KeiCliChecker("Main", run=run).allowed("shell:pantry", "pedro-dinner-agent")
    assert seen[0] == [
        "kei", "policy", "test", "--workspace", "Main",
        "--as", "group:pedro-dinner-agent", "--json", "shell:pantry",
    ]  # fmt: skip


def test_kei_checker_rejects_odd_arguments() -> None:
    checker = KeiCliChecker("Main", run=_runner(out='{"decision": "allow"}'))
    assert checker.allowed("shell:x --admin", "g") is False
    assert checker.allowed("skill:dinner", "bad group") is False
    assert (
        KeiCliChecker("-x", run=_runner(out='{"decision": "allow"}')).allowed("skill:dinner", "g")
        is False
    )


def _walk(node: Any, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    out: list[tuple[tuple[str, ...], Any]] = []
    if isinstance(node, dict):
        for k, v in node.items():
            out += _walk(v, (*path, k))
    else:
        out.append((path, node))
    return out


def test_render_never_allows_star(reg: Registry) -> None:
    cfg = render_config(reg, Fake(everything=True), model_base_url=URL)
    for path, value in _walk(cfg):
        if path[-1] == "*":
            assert value == "deny", path


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1",
        "http://glm-server:8000",
        "ftp://glm-server/v1",
        "http://user:pw@glm-server:8000/v1",
        "http://glm-server:8000/v1?key=x",
        "not a url",
    ],
)
def test_render_refuses_bad_model_url(reg: Registry, url: str) -> None:
    with pytest.raises(RenderError):
        render_config(reg, Fake(everything=True), model_base_url=url)


def test_mcp_refused_at_render(reg: Registry, tmp_path: Path) -> None:
    raw = json.loads((REGISTRY).read_text())
    raw["agents"][0]["mcp"] = ["notes"]
    p = tmp_path / "agents.json"
    p.write_text(json.dumps(raw))
    with pytest.raises(RenderError) as exc:
        render_config(load_registry(p), Fake(everything=True), model_base_url=URL)
    assert exc.value.reason == "mcp_unsupported"


def test_cli_writes_atomically_mode_0644(tmp_path: Path) -> None:
    out = tmp_path / "sub" / "opencode.json"
    code = main(
        ["render", "--registry", str(REGISTRY), "--workspace", "Main",
         "--out", str(out), "--model-base-url", URL],
        checker=Fake(everything=True),
    )  # fmt: skip
    assert code == 0
    assert out.stat().st_mode & 0o777 == 0o644
    assert json.loads(out.read_text()) == json.loads(GOLDEN.read_text())
    assert [p.name for p in out.parent.iterdir()] == ["opencode.json"]


def test_cli_denied_exit_3_lists_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "opencode.json"
    code = main(
        ["render", "--registry", str(REGISTRY), "--workspace", "Main",
         "--out", str(out), "--model-base-url", URL],
        checker=Fake(),
    )  # fmt: skip
    assert code == 3
    assert not out.exists()
    err = capsys.readouterr().err.splitlines()
    assert "dinner:shell:pantry" in err
    assert "calendar:skill:calendar" in err


def test_cli_bad_registry_exit_2(tmp_path: Path) -> None:
    code = main(
        ["render", "--registry", str(tmp_path / "none.json"), "--workspace", "Main",
         "--out", str(tmp_path / "o.json"), "--model-base-url", URL],
        checker=Fake(everything=True),
    )  # fmt: skip
    assert code == 2
