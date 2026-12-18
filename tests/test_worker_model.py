"""The OpenAI-compatible client and the config rules, offline (httpx.MockTransport)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from pedro_worker.catalog import CATALOG, tool_definitions
from pedro_worker.config import ConfigError, ModelConfig, WorkerConfig
from pedro_worker.model import MAX_RESPONSE_BYTES, ModelError, OpenAICompatibleModel, build_request

from .worker_fakes import SCHEDULE_3PM

EXAMPLE = Path(__file__).parent.parent / "config.example.json"


def completion(tool_calls: object) -> dict[str, object]:
    message = {"role": "assistant", "content": "", "tool_calls": tool_calls}
    return {"choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]}


async def test_request_shape_and_tool_calls_answer() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=completion(SCHEDULE_3PM))

    m = OpenAICompatibleModel(
        ModelConfig(model="qwen3.8-27b", timeout_s=5, max_tokens=256),
        transport=httpx.MockTransport(handler),
    )
    answer = await m.propose("check my email every day at 3pm")
    assert answer["tool_calls"] == SCHEDULE_3PM
    await m.aclose()
    [req] = seen
    assert req.url.path == "/v1/chat/completions"
    assert "authorization" not in req.headers
    body = json.loads(req.content)
    assert [t["function"]["name"] for t in body["tools"]] == list(CATALOG)
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert (body["max_tokens"], body["stream"]) == (256, False)
    system, user = body["messages"]
    assert system["role"] == "system"
    assert json.loads(user["content"]) == {"transcript": "check my email every day at 3pm"}


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="boom"),
        httpx.Response(302, headers={"location": "http://192.0.2.10/"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json=[1, 2]),
        httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1)),
    ],
)
async def test_bad_answers_raise_model_error(response: httpx.Response) -> None:
    m = OpenAICompatibleModel(
        ModelConfig(model="m", timeout_s=5, max_tokens=64),
        transport=httpx.MockTransport(lambda _req: response),
    )
    with pytest.raises(ModelError) as info:
        await m.propose("hi")
    assert "boom" not in str(info.value)
    await m.aclose()


async def test_a_timeout_raises_model_error() -> None:
    def slow(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("scripted")

    m = OpenAICompatibleModel(
        ModelConfig(model="m", timeout_s=5, max_tokens=64),
        transport=httpx.MockTransport(slow),
    )
    with pytest.raises(ModelError, match="ReadTimeout"):
        await m.propose("hi")
    await m.aclose()


def test_tool_definitions_are_closed_schemas() -> None:
    tools = {t["function"]["name"]: t["function"]["parameters"] for t in tool_definitions()}
    assert set(tools) == {
        "list_calendar_events", "read_email_summary", "list_workflows",
        "schedule_workflow", "set_reminder", "cancel_workflow",
    }  # fmt: skip
    assert all(p["additionalProperties"] is False for p in tools.values())
    assert tools["schedule_workflow"]["required"] == ["operation", "daily_at"]
    assert tools["list_calendar_events"]["required"] == ["day"]


@pytest.mark.parametrize(
    "base_url",
    [
        "http://192.0.2.10:8081",  # RFC 5737 documentation address
        "http://user:pw@127.0.0.1:8081",
        "http://127.0.0.1:8081/v1",
        "file:///etc/passwd",
        "http://model.example:8081",
    ],
)
def test_config_refuses_unsafe_model_urls(base_url: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - pydantic wraps the message
        ModelConfig(base_url=base_url)


def test_remote_model_needs_an_explicit_flag() -> None:
    assert ModelConfig(base_url="https://192.0.2.10:8081", allow_remote=True).allow_remote


def test_example_config_loads_and_unknown_keys_are_refused(tmp_path: Path) -> None:
    cfg = WorkerConfig.load(EXAMPLE)
    assert cfg.identity is not None
    assert cfg.kei.socket_path is None
    assert not str(cfg.result_socket).startswith("~")
    bad = json.loads(EXAMPLE.read_text())
    bad["model"]["api_key"] = "placeholder"
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad))
    with pytest.raises(ConfigError, match=r"model\.api_key"):
        WorkerConfig.load(path)


def test_default_request_keeps_thinking_off_and_the_step02_sampling() -> None:
    body = build_request(ModelConfig(), "hi")
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert (body["temperature"], body["top_p"], body["top_k"], body["presence_penalty"]) == (
        0.7, 0.8, 20, 1.5,
    )  # fmt: skip
    assert "seed" not in body


def test_thinking_and_sampling_come_from_config() -> None:
    cfg = ModelConfig.model_validate(
        {"thinking": True, "sampling": {"temperature": 0, "top_p": 1, "top_k": 1, "seed": 42}}
    )
    body = build_request(cfg, "hi")
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert (body["temperature"], body["top_p"], body["top_k"], body["seed"]) == (0, 1, 1, 42)


@pytest.mark.parametrize(
    "sampling", [{"temperature": 3}, {"top_p": 0}, {"top_k": 0}, {"seed": -1}, {"min_p": 0.1}]
)
def test_sampling_is_bounded_and_closed(sampling: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="sampling"):
        ModelConfig.model_validate({"sampling": sampling})


@pytest.mark.parametrize(
    ("name", "model", "host"),
    [
        ("config.pedrogpt.example.json", "qwen3.8-27b", "127.0.0.1"),
        ("config.spark-glm.example.json", "nvidia/GLM-5.3-Flash-FP4-Local", "127.0.0.1"),
    ],
)
def test_backend_examples_load_with_thinking_off(name: str, model: str, host: str) -> None:
    cfg = WorkerConfig.load(EXAMPLE.parent / name)
    assert (cfg.model.model, cfg.model.allow_remote, cfg.model.thinking) == (model, False, False)
    assert cfg.model.base_url == f"http://{host}:8081"
    assert cfg.calendar_ics is not None
    assert cfg.calendar_ics.name == "calendar.ics"
