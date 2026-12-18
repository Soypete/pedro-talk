"""probe_endpoint: which keys a live server's assistant message carries. Shapes only."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from pedro_worker.config import ModelConfig
from pedro_worker.probe import probe

from .worker_fakes import SCHEDULE_3PM

THOUGHT = "private chain of thought"


def server(message: dict[str, Any]) -> httpx.MockTransport:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"index": 0, "message": message}]})

    return httpx.MockTransport(handler)


async def test_qwen_style_string_arguments_and_reasoning_content() -> None:
    msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": SCHEDULE_3PM,
        "reasoning_content": THOUGHT,
    }
    report = await probe(ModelConfig(), "check my email at 3pm", transport=server(msg))
    assert report == {
        "tool_calls": 1,
        "tool_names": ["schedule_workflow"],
        "arguments_type": "string",
        "reasoning_fields": {"reasoning_content": len(THOUGHT)},
        "thinking_tags_in_content": False,
        "content_chars": 0,
        "pedro_verdict": "proposal: schedule_workflow",
    }
    assert THOUGHT not in repr(report)


async def test_glm_style_object_arguments_and_reasoning_field() -> None:
    call = {"id": "c", "type": "function", "function": {"name": "list_workflows", "arguments": {}}}
    msg = {"role": "assistant", "content": None, "tool_calls": [call], "reasoning": THOUGHT}
    report = await probe(ModelConfig(), "what workflows do I have", transport=server(msg))
    assert report["arguments_type"] == "object"
    assert report["reasoning_fields"] == {"reasoning": len(THOUGHT)}
    assert report["pedro_verdict"] == "proposal: list_workflows"


async def test_no_tool_calls_and_a_refused_answer_are_reported() -> None:
    report = await probe(
        ModelConfig(), "hi", transport=server({"role": "assistant", "content": "hello"})
    )
    assert (report["tool_calls"], report["arguments_type"], report["pedro_verdict"]) == (
        0, None, "no tool call",
    )  # fmt: skip
    bad = {"role": "assistant", "content": "<thinking>unclosed", "tool_calls": SCHEDULE_3PM}
    report = await probe(ModelConfig(), "hi", transport=server(bad))
    assert report["pedro_verdict"] == "refused: malformed_reasoning"


@pytest.mark.parametrize("thinking", [False, True])
async def test_the_probe_sends_pedros_real_request(thinking: bool) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant"}}]})

    await probe(ModelConfig(thinking=thinking), "hi", transport=httpx.MockTransport(handler))
    [req] = seen
    assert json.loads(req.content)["chat_template_kwargs"] == {"enable_thinking": thinking}
