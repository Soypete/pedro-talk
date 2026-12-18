"""Voice config, the private-brain rule and the ``pedro-voice`` command."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pedro_voice.__main__ import main
from pedro_voice.brain import BrainError, check_brain, private_host
from pedro_voice.config import ConfigError, TimingConfig, VoiceConfig
from pedro_worker.config import ModelConfig, WorkerConfig
from pedro_worker.model import build_request

from .worker_fakes import config as worker_config

HERE = Path(__file__).resolve().parent.parent


def worker_with(root: Path, base_url: str, timeout_s: float = 30.0) -> WorkerConfig:
    model = ModelConfig(base_url=base_url, allow_remote=True, timeout_s=timeout_s)
    return worker_config(root).model_copy(update={"model": model})


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "localhost", "pedrogpt", "glm-server", "100.64.0.10", "10.0.0.5",
     "192.168.1.20", "pedrogpt.tail1234.ts.net", "mac-studio.local", "::1"],
)  # fmt: skip
def test_private_brain_hosts(host: str) -> None:
    assert private_host(host)


@pytest.mark.parametrize(
    "host", ["api.openai.com", "api.anthropic.com", "8.8.8.8", "example.com", ""]
)
def test_hosted_brain_hosts_are_refused(host: str) -> None:
    assert not private_host(host)


def test_check_brain_names_the_host(root: Path) -> None:
    brain = check_brain(worker_with(root, "http://glm-server:8000"), give_up_s=45)
    assert brain.host == "glm-server"


@pytest.mark.parametrize(
    ("base_url", "spoken"),
    [("http://127.0.0.1:8081", "this Mac"), ("http://localhost:8081", "this Mac"),
     ("http://[::1]:8081", "this Mac"), ("http://pedrogpt:8000", "pedrogpt")],
)  # fmt: skip
def test_the_brain_is_named_aloud_by_where_it_runs(root: Path, base_url: str, spoken: str) -> None:
    assert check_brain(worker_with(root, base_url), give_up_s=45).spoken == spoken


def test_check_brain_refuses_a_hosted_model(root: Path) -> None:
    with pytest.raises(BrainError, match="never uses a hosted model"):
        check_brain(worker_with(root, "https://api.openai.com"), give_up_s=45)


def test_give_up_must_outlast_the_worker_timeout(root: Path) -> None:
    with pytest.raises(BrainError, match="give_up_s"):
        check_brain(worker_with(root, "http://pedrogpt:8000", timeout_s=30), give_up_s=30)


def write(path: Path, obj: object) -> Path:
    path.write_text(json.dumps(obj))
    return path


def test_worker_config_path_is_relative_to_the_voice_config(root: Path) -> None:
    cfg = VoiceConfig.load(write(root / "voice.json", {"worker_config": "worker.json"}))
    assert cfg.worker_config == (root / "worker.json").resolve()


@pytest.mark.parametrize(
    ("patch", "where"),
    [
        ({"timing": {"approval_window_s": 60}}, "approval_window_s"),
        ({"timing": {"approval_window_s": 1}}, "approval_window_s"),
        ({"timing": {"slow_after_s": 50, "give_up_s": 40}}, "timing"),
        ({"timing": {"ack_after_s": 6, "slow_after_s": 6}}, "ack_after_s must be less"),
        ({"timing": {"ack_after_s": 7, "slow_after_s": 6}}, "ack_after_s must be less"),
        ({"timing": {"ack_after_s": 0}}, "timing.ack_after_s"),
        # A short slow_after_s needs its own ack_after_s: the 1.5 s default is too long.
        ({"timing": {"slow_after_s": 1}}, "ack_after_s must be less"),
        ({"tts": {"model": "relative.gguf", "mmproj": "/m/p.gguf"}}, "tts.model"),
        ({"tts": {"model": "/m/x.bin", "mmproj": "/m/p.gguf"}}, "tts.model"),
        ({"keys": {"push_to_talk": "alt r; rm"}}, "keys.push_to_talk"),
        ({"surprise": True}, "surprise"),
    ],
)
def test_bad_voice_configs_are_refused(root: Path, patch: dict[str, object], where: str) -> None:
    with pytest.raises(ConfigError, match=where):
        VoiceConfig.load(write(root / "voice.json", {"worker_config": "w.json", **patch}))


def test_a_config_without_ack_after_s_still_loads(root: Path) -> None:
    timing = {"approval_window_s": 10, "slow_after_s": 6, "give_up_s": 45, "pause_wait_max_s": 10}
    cfg = VoiceConfig.load(
        write(root / "voice.json", {"worker_config": "worker.json", "timing": timing})
    )
    assert (cfg.timing.ack_after_s, cfg.timing.slow_after_s) == (1.5, 6)
    assert cfg.timing.still_every_s == 20


def test_the_default_wait_outlasts_the_assistants_90_second_deadline() -> None:
    assert TimingConfig().give_up_s == 100


def test_requests_need_the_talk_key_unless_the_owner_turns_it_off(root: Path) -> None:
    path = root / "voice.json"
    cfg = VoiceConfig.load(write(path, {"worker_config": "w.json"}))
    assert cfg.requests_need_push_to_talk
    off = {"worker_config": "w.json", "requests_need_push_to_talk": False}
    assert not VoiceConfig.load(write(path, off)).requests_need_push_to_talk


def test_examples_check_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    for name, host in [
        ("config.voice.example.json", "127.0.0.1"),  # the default: the brain on this Mac
        ("config.voice.pedrogpt.example.json", "127.0.0.1"),  # fallback: a GPU server
        ("config.voice.spark-glm.example.json", "127.0.0.1"),  # fallback: GLM on a cluster
    ]:
        assert main(["--config", str(HERE / name), "--check"]) == 0
        assert json.loads(capsys.readouterr().out)["brain_host"] == host


def test_moshi_mode_is_a_seam_not_built(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--config", str(HERE / "config.voice.example.json"), "--front-end", "moshi"])
    assert code == 2
    assert "not built in Step 09" in capsys.readouterr().err


def test_a_hosted_brain_refuses_to_start(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    worker = json.loads((HERE / "config.pedrogpt.example.json").read_text())
    worker["model"]["base_url"] = "https://api.openai.com"
    worker["model"]["allow_remote"] = True
    write(root / "worker.json", worker)
    voice = write(root / "voice.json", {"worker_config": "worker.json"})
    assert main(["--config", str(voice), "--check"]) == 2
    assert "hosted model" in capsys.readouterr().err


def test_running_live_without_tts_is_refused(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(root / "worker.json", json.loads((HERE / "config.pedrogpt.example.json").read_text()))
    voice = write(root / "voice.json", {"worker_config": "worker.json"})
    assert main(["--config", str(voice)]) == 2
    assert "tts is required" in capsys.readouterr().err


def test_the_default_brain_is_qwen_on_this_mac() -> None:
    """Owner decision 2026-11-27: Qwen3.8-27B on the Mac's own llama-server, thinking off."""
    voice = VoiceConfig.load(HERE / "config.voice.example.json")
    worker = WorkerConfig.model_validate_json(voice.worker_config.read_text())
    assert (worker.model.base_url, worker.model.model) == ("http://127.0.0.1:8081", "qwen3.8-27b")
    assert worker.model.allow_remote is False  # loopback only: no network brain by accident
    assert build_request(worker.model, "hi")["chat_template_kwargs"] == {"enable_thinking": False}
    fallback = WorkerConfig.model_validate_json((HERE / "config.pedrogpt.example.json").read_text())
    assert worker.model.sampling == fallback.model.sampling  # same model, same settings


def test_optional_named_audio_devices(root: Path) -> None:
    cfg = VoiceConfig.load(
        write(
            root / "voice.json",
            {
                "worker_config": "worker.json",
                "input_device": "test mic",
                "output_device": "test speaker",
            },
        )
    )
    assert cfg.input_device == "test mic"
    assert cfg.output_device == "test speaker"
