"""Run the real command: start, check the socket, SIGINT, check cleanup."""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time

from .helpers import short_dir


def run_bridge(*args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 - fixed argv, our own module
        [sys.executable, "-m", "pedro_bridge", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_starts_and_stops_cleanly_with_an_owner_only_socket() -> None:
    root = short_dir()
    sock = root / "run" / "bridge.sock"
    proc = run_bridge("--listen-port", "0", "--upstream", "ws://127.0.0.1:9", "--socket", str(sock))
    try:
        deadline = time.monotonic() + 10
        while not sock.exists():
            assert proc.poll() is None, proc.communicate()[1]
            assert time.monotonic() < deadline, "socket never appeared"
            time.sleep(0.05)
        time.sleep(0.2)  # let the listener come up after the socket
        assert stat.S_IMODE(os.lstat(sock).st_mode) == 0o600
        assert stat.S_IMODE(os.lstat(sock.parent).st_mode) == 0o700
        proc.send_signal(signal.SIGINT)
        _, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, err
        assert not sock.exists()
        counters = json.loads(err.strip().splitlines()[-1])
        assert counters["sessions"] == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        shutil.rmtree(root, ignore_errors=True)


def test_refuses_unsafe_arguments_with_exit_code_2() -> None:
    root = short_dir()
    sock = str(root / "run" / "bridge.sock")
    try:
        for args in (
            ["--listen-host", "0.0.0.0", "--upstream", "ws://127.0.0.1:8998"],  # noqa: S104
            ["--upstream", "ws://192.0.2.10:8998"],
            ["--upstream", "wss://localhost:8998"],
            ["--upstream", "ws://127.0.0.1:8998", "--stt", "whisper"],
            [
                "--upstream",
                "ws://127.0.0.1:8998",
                "--stt",
                "lfm",
                "--stt-url",
                "http://192.0.2.10:8080",
            ],
            ["--upstream", "ws://127.0.0.1:8998", "--stt", "lfm", "--stt-silence-ms", "10"],
        ):
            proc = run_bridge(*args, "--socket", sock)
            _, err = proc.communicate(timeout=10)
            assert proc.returncode == 2, (args, err)
            assert err.strip().splitlines()[-1].startswith("pedro-bridge: "), err
        assert not (root / "run").exists()
    finally:
        shutil.rmtree(root, ignore_errors=True)
