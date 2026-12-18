"""``setup/`` behind ``make``, with stand-ins for every program and a throwaway home."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from pedro_agents.openshell_config import load_openshell_config
from pedro_voice.config import VoiceConfig
from pedro_worker.config import WorkerConfig

from .helpers import short_dir

SOL = Path(__file__).resolve().parent.parent
TOKEN = "kh_live_" + "not-a-real-token"
SETTINGS = {
    "model_url": "http://qwen.example.test:8000",
    "pi_qwen_url": "https://qwen.example.test/v1",
    "pi_qwen_ip": "100.64.0.10",
    "pi_qwen_profile": "the qwen one",
    "pi_glm_url": "https://glm.example.test/v1",
    "pi_glm_ip": "100.64.0.11",
    "pi_glm_profile": "the glm one",
    "kei_workspace": "a workspace",
    "pi_agent_id": "00000000-0000-0000-0000-00000000000a",
    "gmail_connector_id": "00000000-0000-0000-0000-00000000000b",
    "mic": "Test Mic",
    "speaker": "Test Speaker",
}


class Mac:
    """A copy of ``setup/`` in a folder where every program is a stand-in."""

    def __init__(self, root: Path) -> None:
        self.sol = root / "s" / "solution"
        self.bin = root / "bin"
        self.home = root / "h"
        self.pedro = self.home / ".pedro-realtime"
        self.calls = root / "calls"
        for d in (self.sol / ".venv/bin", self.sol / "client/.venv/bin", self.bin, self.pedro):
            d.mkdir(parents=True)
        self.calls.touch()
        shutil.copytree(SOL / "setup", self.sol / "setup")
        shutil.copy(SOL / "Makefile", self.sol)
        policy = root / "s" / "agents/assistant/policy/openshell/example.json"
        policy.parent.mkdir(parents=True)
        policy.write_text(json.dumps({
            "filesystem": {"read_only": []},
            "network_policies": {
                "kei_control_plane": {}, "tool_inbox_gmail": {},
                "tool_web_brave_search": {}, "model": {"endpoints": [{}]},
            },
        }))
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "CALLS": str(self.calls),
            "LFM_PORT": "19931",
            "BRIDGE_PORT": "18997",
        }
        self.program(self.sol / ".venv/bin/python", f'exec "{sys.executable}" "$@"')
        self.stub("uv")
        self.stub("pgrep", "exit 1")
        self.stub("lsof", "exit 1")

    def program(self, path: Path, body: str) -> None:
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)

    def stub(self, name: str, body: str = "", where: Path | None = None) -> None:
        """It notes its arguments, and whether it has a Kei token."""
        note = f'echo "{name} $* token=${{KEI_RUNTIME_TOKEN:+yes}}" >>"$CALLS"'
        self.program((where or self.bin) / name, f"{note}\n{body}")

    def settings(self, **changes: str) -> None:
        (self.pedro / "setup.json").write_text(json.dumps(SETTINGS | changes))

    def make(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["/usr/bin/make", *args],
            cwd=self.sol,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def setup(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = self.env | {"PEDRO_HOME": str(self.pedro), "PEDRO_MODELS": str(self.home)}
        return subprocess.run(  # noqa: S603
            [sys.executable, str(self.sol / "setup/pedro_setup.py"), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


@pytest.fixture
def mac() -> Iterator[Mac]:
    d = short_dir()
    yield Mac(d)
    shutil.rmtree(d, ignore_errors=True)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_make_alone_lists_every_target(mac: Mac) -> None:
    out = mac.make().stdout
    makefile = (SOL / "Makefile").read_text()
    phony = next(line for line in makefile.splitlines() if line.startswith(".PHONY:"))
    assert [line.split()[1] for line in out.splitlines()] == phony.split()[1:]


def test_the_files_are_private_and_the_worker_and_the_bridge_accept_them(
    mac: Mac, home: Path
) -> None:
    mac.settings()
    for name in ("LFM3-Audio-2B-Q4_K_M.gguf", "mmproj-LFM3-Audio-2B-Q8_0.gguf"):
        (mac.home / name).write_bytes(b"GGUF")
    mac.env["DEBUG"] = "1"
    done = mac.setup("write", "gmail", "one-voice")
    assert done.returncode == 0, done.stderr
    demo = mac.pedro / "demo"
    assert mode(demo) == 0o700
    assert {mode(p) for p in demo.iterdir()} == {0o600}

    worker = WorkerConfig.load(demo / "worker.json")
    assert worker.debug.conversation_log
    assert worker.routing.one_voice
    assert worker.routing.web_to_assistant
    assert worker.assistant is not None
    assert worker.assistant.openshell_config == demo / "pi-gmail.json"
    voice = VoiceConfig.load(demo / "voice.json")
    assert (voice.input_device, voice.keys.push_to_talk) == ("Test Mic", "space")

    tls = home / ".config/openshell/gateways/openshell/mtls"
    tls.mkdir(parents=True)
    for name in ("ca.crt", "tls.crt", "tls.key"):
        (tls / name).write_text("x")
        (tls / name).chmod(0o600)
    for mail in ("madeup", "gmail"):
        box = load_openshell_config(demo / f"pi-{mail}.json", ("example",)).agents["example"]
        assert box.sandbox == f"pedro-demo-{mail}"
        assert box.search_provider
        assert (box.gmail_connector_id is not None) == (mail == "gmail")


def test_a_sandbox_reaches_both_models_and_only_one_reaches_gmail(mac: Mac) -> None:
    mac.settings()
    mac.setup("write", "madeup", "one-voice")
    for mail, gmail in (("madeup", False), ("gmail", True)):
        doc = json.loads((mac.pedro / f"demo/pi-{mail}.policy.json").read_text())
        rules = doc["network_policies"]
        hosts = {e["host"]: e["allowed_ips"] for e in rules["model"]["endpoints"]}
        assert hosts == {
            "qwen.example.test": ["100.64.0.10/32"],
            "glm.example.test": ["100.64.0.11/32"],
        }
        assert ("tool_inbox_gmail" in rules) == gmail
        assert set(rules) - {"tool_inbox_gmail"} == {"model", "tool_web_brave_search"}


def test_a_policy_that_means_the_same_keeps_its_bytes(mac: Mac) -> None:
    """The sandbox is tied to them, so rewriting the file would need a new sandbox."""
    mac.settings()
    mac.setup("write", "madeup", "one-voice")
    path = mac.pedro / "demo/pi-gmail.policy.json"
    path.write_text(json.dumps(json.loads(path.read_text()), sort_keys=True))
    before = path.read_bytes()
    mac.setup("write", "madeup", "one-voice")
    assert path.read_bytes() == before
    mac.settings(pi_glm_ip="100.64.0.12")
    mac.setup("write", "madeup", "one-voice")
    assert path.read_bytes() != before


def test_the_example_has_every_setting() -> None:
    sys.path.insert(0, str(SOL / "setup"))
    os.environ.setdefault("PEDRO_HOME", "/nonexistent")
    import pedro_setup

    example = json.loads((SOL / "setup/settings.example.json").read_text())
    assert list(example) == list(pedro_setup.DEFAULTS)


def test_pi_model_tells_kei_and_shows_what_kei_says(mac: Mac) -> None:
    mac.settings()
    answer = {
        "model_profile_assignments": [
            {"display_name": "the qwen one", "is_default": False},
            {"display_name": "the glm one", "is_default": True},
        ]
    }
    mac.stub("kei", f"[ \"$2\" = set-agent-default ] || echo '{json.dumps(answer)}'")
    done = mac.make("pi-model", "MODEL=glm")
    assert done.stdout == "Pi now uses: the glm one\n"
    where = f"--workspace a workspace --agent {SETTINGS['pi_agent_id']} token="
    assert f"kei model-profiles set-agent-default the glm one {where}" in mac.calls.read_text()
    # Kei still says glm: not a success.
    assert mac.make("pi-model", "MODEL=qwen").returncode != 0
    assert "use: make pi-model MODEL=glm" in mac.make("pi-model", "MODEL=other").stderr


def live(mac: Mac) -> None:
    """Stand-ins for everything that make demo starts. LFM3 and Kei are up."""
    mac.settings()
    cred = mac.pedro / "kei/agents/pedro-voice.credential"
    cred.parent.mkdir(parents=True)
    cred.write_text(f"KEI_RUNTIME_TOKEN={TOKEN}\n")
    cred.chmod(0o600)
    mac.stub("curl", 'case "$*" in *http_code*) printf 200 ;; *) echo lfm3-audio-2b ;; esac')
    for name in ("pedro-worker", "pedro-bridge"):
        mac.stub(name, "exec sleep 120", mac.sol / ".venv/bin")
    real = f'"{sys.executable}"'
    python = f'case "$*" in "-m pedro_face"*) exec sleep 120 ;; esac; exec {real} "$@"'
    mac.stub("python", python, mac.sol / ".venv/bin")


def test_demo_with_debug_starts_everything_and_ctrl_c_saves_the_session(mac: Mac) -> None:
    live(mac)
    said = "not a log line\n"
    transcript = mac.pedro / "demo/transcript.jsonl"
    transcript.parent.mkdir(mode=0o700)
    transcript.write_text("an older session\n")
    mac.stub(
        "python",
        f"echo '{said.strip()}' >>\"$HOME/.pedro-realtime/demo/transcript.jsonl\"; exec sleep 120",
        mac.sol / "client/.venv/bin",
    )
    run = subprocess.Popen(
        ["/usr/bin/make", "demo", "NAME=try-1", "DEBUG=1"],
        cwd=mac.sol,
        env=mac.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    end = time.monotonic() + 60
    while "moshi_client.py" not in mac.calls.read_text() and time.monotonic() < end:
        time.sleep(0.1)
    os.killpg(run.pid, signal.SIGINT)  # what a terminal does with Ctrl-C
    out, _ = run.communicate(timeout=20)
    assert "hold the space bar and say yes" in out, out
    assert "***" not in out, out
    assert "Debug: this conversation is saved in" in out
    assert "session saved:" in out, out

    (session,) = (mac.pedro / "sessions").iterdir()
    assert session.name.endswith("_try-1")
    assert mode(session) == 0o700
    assert (session / "transcript.jsonl").read_text() == said
    assert json.loads((session / "session.json").read_text())["mode"] == "one-voice"
    assert {mode(p) for p in session.iterdir()} == {0o600}

    calls = mac.calls.read_text()
    assert TOKEN not in calls + out
    with_token = {c.split()[0] for c in calls.splitlines() if c.endswith("token=yes")}
    assert with_token == {"pedro-worker", "pedro-bridge"}
    assert "--upstream" not in calls
    left = subprocess.run(  # noqa: S603
        ["/usr/bin/pgrep", "-f", str(mac.sol)], capture_output=True, text=True, check=False
    )
    assert left.stdout == ""


def test_demo_says_what_is_missing_and_starts_nothing(mac: Mac) -> None:
    done = mac.make("demo")
    assert "Run: make config" in done.stderr
    live(mac)
    mac.env["DEBUG"] = "1"
    mac.stub("pgrep", "echo 1 pedro-worker")
    assert "already running" in mac.make("demo").stderr
    mac.stub("pgrep", "exit 1")
    assert "session name" in mac.make("demo", "NAME=a/b").stderr
    assert "your own terminal" in mac.make("demo-gmail").stderr
    assert not (mac.pedro / "sessions").exists()
    assert "pedro-worker" not in mac.calls.read_text()


def test_without_debug_the_session_has_only_the_programs_logs(mac: Mac) -> None:
    live(mac)
    mac.stub("python", "", mac.sol / "client/.venv/bin")  # a client that stops at once
    done = mac.make("demo")
    assert "Ready." in done.stdout, done.stderr
    shown = done.stdout.splitlines()
    assert [line.split(".")[0] for line in shown if line] == ["Starting Pedro", "Ready", "Stopping"]
    assert "space bar" in done.stdout
    worker = json.loads((mac.pedro / "demo/worker.json").read_text())
    assert not {"transcript_log", "debug"} & set(worker)
    (session,) = (mac.pedro / "sessions").iterdir()
    assert {p.name for p in session.iterdir() if p.suffix != ".log"} == {"session.json"}


def test_lfm_stop_leaves_a_server_that_make_did_not_start(mac: Mac) -> None:
    live(mac)
    assert "stays up" in mac.make("lfm-stop").stdout
    (mac.pedro / "run").mkdir()
    (mac.pedro / "run/lfm-19931.pid").write_text(str(os.getpid()))  # another program's number
    assert "stays up" in mac.make("lfm-stop").stdout


def test_nothing_private_is_in_the_repo() -> None:
    """No id, tailnet name or address, also not in a comment."""
    import re

    private = re.compile(
        r"\b(?!00000000-)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-|[a-z0-9-]+\.ts\.net|/Users/"
        r"|\b100\.(?!64\.0\.)\d+\.\d+\.\d+|pedrogpt"
    )
    files = [
        SOL / "Makefile",
        SOL / "README.md",
        *(p for p in (SOL / "setup").iterdir() if p.is_file()),
    ]
    found = {p.name: m[0] for p in files if (m := private.search(p.read_text()))}
    assert found == {}


def test_lfm_uses_a_file_only_with_the_right_checksum(mac: Mac) -> None:
    good = hashlib.sha256(b"model\n").hexdigest()
    mac.env |= {"LFM_URL": "https://models.example.test", "LFM_FILES": f"a.gguf {good}"}
    mac.stub("llama", "echo 'version: 0.8.0 (build 11960)'; echo 'build: b11960'")
    mac.stub("llama-tts")
    mac.stub("brew")
    # The stand-in for curl writes what comes after -o.
    save = 'while [ $# -gt 0 ]; do [ "$1" != -o ] || out=$2; shift; done; echo {} >"$out"'
    mac.stub("curl", save.format("broken"))
    done = mac.make("lfm")
    models = next((mac.pedro / "models").iterdir())
    assert "wrong checksum" in done.stderr, done.stdout + done.stderr
    assert not (models / "a.gguf").exists()
    mac.stub("curl", save.format("model"))
    assert "a.gguf: checksum right" in mac.make("lfm").stdout
    assert (models / "a.gguf").read_text() == "model\n"
    assert "a.gguf: here, checksum right" in mac.make("lfm").stdout
    assert "brew " not in mac.calls.read_text()  # this llama.cpp is new enough


def test_pi_prints_the_owners_steps_and_makes_no_sandbox_without_providers(mac: Mac) -> None:
    mac.settings()
    for name in ("podman", "go", "git"):
        mac.stub(name)
    mac.stub("openshell", '[ "$1" != status ] || echo Connected')
    done = mac.make("pi")
    assert "create-kei-provider.sh example" in done.stdout, done.stderr
    assert "create-search-provider.sh example" in done.stdout
    assert "No sandbox was made" in done.stderr
    calls = mac.calls.read_text()
    assert "provider create" not in calls
    assert "sandbox create" not in calls


def test_check_lists_everything_and_changes_nothing(mac: Mac) -> None:
    before = sorted(mac.home.rglob("*"))
    done = mac.make("check")
    assert done.returncode == 0, done.stderr
    assert "optional kei-proxy" in done.stdout
    assert "0.20.0" in done.stdout
    assert sorted(mac.home.rglob("*")) == before
