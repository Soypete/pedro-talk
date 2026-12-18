"""Serve the worker's routing as an OpenAI-compatible endpoint, for the routing evals.

Agentware's eval runner talks to a chat model. To measure what the *worker*
decides (its model request, the optional ask-first call, the Agentware guardrails
and the catalog's structural validation), this loopback server sits between the
runner and the LFM3 server:

    agentware-evals -> worker_router (127.0.0.1, ephemeral port) -> llama serve

For each request it takes the transcript from the user message, runs the worker's
own code (``OpenAICompatibleModel.propose``, ``ModelGuard``,
``parse_tool_call_list``, ``spoken_answer``) and answers as a chat completion:

* proposals the worker would act on: the tool calls (up to four), with the
  validated arguments; Agentware guardrails as in the worker's loop (one nudged
  follow-up for an unknown tool or call-shaped text, ``--no-guardrails`` to measure);
* no tool call from the model: its text as the worker would speak it
  (``spoken_answer``; with ask-first, the answer);
* an invalid proposal: no tool call, the worker's fixed "couldn't" phrase;
* a model call that failed: HTTP 502, never an answer. The runner counts an error, and
  ``answered.py`` makes the run invalid.

This measures the loop's first step only (routing). A follow-up request carrying
a tool result gets an empty final answer. Nothing here executes an operation.

    uv run python evals/worker_router.py --upstream http://127.0.0.1:<port> \\
        [--ask-first] [--no-guardrails] [--trace FILE]

Run it through ``evals/run-routing.sh`` (``PEDRO_ROUTING=worker``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from live import wait_while_live

from pedro_agents.registry import (
    agent_capabilities,
    agent_descriptions,
    agent_names,
    load_registry,
)
from pedro_worker.catalog import ProposalError, parse_tool_call_list, tool_definitions
from pedro_worker.config import ModelConfig, Sampling, WorkerConfig
from pedro_worker.guardrails import ModelGuard
from pedro_worker.model import ModelError, OpenAICompatibleModel
from pedro_worker.worker import TEXT_INVALID, spoken_answer

ROOT = Path(__file__).resolve().parent.parent
MAX_BODY_BYTES = 1024 * 1024


def brain_config(args: argparse.Namespace) -> ModelConfig:
    """The model request. ``--upstream`` is always this machine (``ModelConfig`` checks)."""
    if args.worker_config is None:
        # Temperature and seed as the lfm3-audio-2b eval profile; the rest of the
        # sampling is the worker's own default request.
        return ModelConfig(
            base_url=args.upstream,
            model=args.model,
            max_tokens=256,
            timeout_s=60,
            thinking=False,
            sampling=Sampling(temperature=0, seed=42),
        )
    # A worker's own settings: sampling, thinking, token and time limits.
    own = WorkerConfig.load(args.worker_config).model
    if own.model != args.model:
        raise SystemExit(f"{args.worker_config} is for {own.model}, not {args.model}")
    here = {"base_url": args.upstream, "allow_remote": False}
    return ModelConfig.model_validate({**own.model_dump(), **here})


class Router:
    def __init__(self, args: argparse.Namespace) -> None:
        registry = load_registry(ROOT / "agents.json")
        self.agents = agent_names(registry)
        self.descriptions = agent_descriptions(registry)
        self.capabilities = agent_capabilities(registry)
        self.config = brain_config(args)
        self.pause_when_live = args.pause_when_live
        self.ask_first = args.ask_first
        self.trace = args.trace
        names = [t["function"]["name"] for t in tool_definitions(self.agents)]
        self.guard = ModelGuard(names) if args.guardrails else None

    async def route(self, transcript: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """The worker's first step: the model call, the guardrails (one nudged follow-up,
        as in the loop) and the catalog's validation of every call. No check on the
        owner's words exists any more (Step 14, round 5)."""
        model = OpenAICompatibleModel(
            self.config,
            agents=self.agents,
            agent_descriptions=self.descriptions,
            ask_first=self.ask_first,
            agent_capabilities=self.capabilities,
        )
        trace: dict[str, Any] = {"model_calls": 1}
        try:
            message = await model.propose(transcript)
            if self.guard is not None:
                verdict = self.guard.check(message, "eval", transcript)
                message = verdict.message
                trace["rescued"] = verdict.rescued
                if verdict.nudge is not None:
                    trace["nudge"] = verdict.nudge.kind.value
                    trace["model_calls"] = 2
                    history = [
                        {"role": "assistant", "content": message.get("content") or ""},
                        {"role": verdict.nudge.role, "content": verdict.nudge.content},
                    ]
                    message = self.guard.check(
                        await model.follow_up(transcript, history), "eval", transcript
                    ).message
        finally:
            await model.aclose()
        try:
            calls = parse_tool_call_list(message.get("tool_calls"), self.agents, self.capabilities)
        except ProposalError as exc:
            reason = {"outcome": "invalid_proposal", "reason": exc.reason}
            return {"content": TEXT_INVALID}, {**trace, **reason}
        if not calls:
            content = message.get("content")
            trace["raw"] = content  # before the cleanup; the eval texts are synthetic
            text = spoken_answer(content) if isinstance(content, str) else ""
            return {"content": text}, {**trace, "outcome": "no_action", "reason": "no_tool_call"}
        trace["operations"] = [p.operation for _, p in calls]
        tool_calls = [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": p.operation, "arguments": json.dumps(p.args_dict())},
            }
            for call_id, p in calls
        ]
        return {"content": None, "tool_calls": tool_calls}, {**trace, "outcome": "proposed"}

    def complete(self, body: dict[str, Any]) -> dict[str, Any] | None:
        """The chat completion, or ``None`` when the brain gave no answer."""
        messages = body.get("messages") or []
        transcript = _transcript(messages)
        if any(m.get("role") == "tool" for m in messages):
            message: dict[str, Any] = {"content": ""}
            trace: dict[str, Any] = {"outcome": "after_tool"}
        elif transcript is None:
            # The runner's reachability probe: not an utterance, so no routing.
            message, trace = {"content": "ok"}, {"outcome": "probe"}
        else:
            if self.pause_when_live:
                wait_while_live()
            t0 = time.monotonic()
            try:
                message, trace = asyncio.run(self.route(transcript))
            except ModelError as exc:
                message, trace = {"content": ""}, {"outcome": "failed", "reason": str(exc)}
            trace = {"transcript": transcript, **trace, "ms": int((time.monotonic() - t0) * 1000)}
        if self.trace is not None:
            with self.trace.open("a") as f:
                f.write(json.dumps(trace) + "\n")
        if trace["outcome"] == "failed":
            return None
        finish = "tool_calls" if message.get("tool_calls") else "stop"
        return {
            "object": "chat.completion",
            "model": self.config.model,
            "choices": [
                {"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}
            ],
            "usage": {},
        }


def _transcript(messages: list[dict[str, Any]]) -> str | None:
    """The transcript of the last user message, when it is the worker's JSON shape."""
    users = [m for m in messages if m.get("role") == "user"]
    try:
        transcript = json.loads(users[-1]["content"])["transcript"]
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    return transcript if isinstance(transcript, str) else None


def make_server(router: Router) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if self.path.rstrip("/") != "/v1/chat/completions" or length > MAX_BODY_BYTES:
                self.send_error(404)
                return
            answer = router.complete(json.loads(self.rfile.read(length)))
            if answer is None:
                # The runner reports an error, not an empty answer that was scored.
                self.send_error(502, "the brain did not answer")
                return
            reply = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def serve(router: Router) -> None:
    server = make_server(router)
    print(f"PORT {server.server_address[1]}", flush=True)
    server.serve_forever()


def add_brain_arguments(parser: argparse.ArgumentParser) -> None:
    """Which brain: shared with ``voice_loop.py``."""
    parser.add_argument("--upstream", required=True, help="llama server, scheme://host:port")
    parser.add_argument("--model", default="lfm3-audio-2b")
    parser.add_argument(
        "--worker-config", type=Path, help="use this worker.json's sampling, thinking and limits"
    )
    parser.add_argument(
        "--pause-when-live", action="store_true", help="wait while Pedro runs on this Mac"
    )


def main(argv: list[str]) -> int:
    os.umask(0o077)  # transcripts and audio: owner-only
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_brain_arguments(parser)
    parser.add_argument("--ask-first", action="store_true")
    parser.add_argument("--no-guardrails", dest="guardrails", action="store_false")
    parser.add_argument("--trace", type=Path, help="append one JSON line per routed request")
    serve(Router(parser.parse_args(argv)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
