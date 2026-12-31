"""``pedro-worker --config worker.json`` serves; ``pedro-worker confirm <id> --config worker.json``
confirms a held write. Exit code 2 on a refused config."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import signal
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from haikeilabs.agentware.kei import KeiProxySocketAuthorizeClient
from haikeilabs.agentware.middleware import PolicyEvaluator
from haikeilabs.agentware.toolspec import ToolRegistrar, serialize_tool_specs

from pedro_protocol import Outcome
from pedro_protocol.private_log import log_text, start_logging

from .assistant import load_driver
from .audit import AuditLog
from .catalog import tool_definitions, tool_specs
from .config import ConfigError, WorkerConfig
from .confirm import Confirmer
from .delegate import AgentSlots, Delegation, load_delegation
from .handlers import FixtureHandlers
from .model import OpenAICompatibleModel
from .policy import build_evaluator
from .reasoning import print_reasoning
from .registration import RegistrationError, register_catalog
from .store import PENDING_ID, Store
from .transcript import SAVED
from .worker import Worker

logger = logging.getLogger("pedro_worker")


async def serve(
    config: WorkerConfig,
    *,
    registrar: ToolRegistrar | None = None,
    debug_reasoning: bool = False,
) -> dict[str, int]:
    """Register the catalog with kei-proxy (when configured), then serve until a signal.

    ``registrar`` is the test seam; by default it is Agentware's socket client.
    """
    # The registry (and, for OpenCode, the agent password) is read once, here (Step 14).
    delegation = load_delegation(config.agents)
    agents = delegation.agents
    driver, pi_logs = None, None
    if config.assistant is not None:
        driver, pi_logs = load_driver(config.assistant, keep_logs=config.debug.conversation_log)
    if config.kei.socket_path is not None:
        if registrar is None:
            registrar = KeiProxySocketAuthorizeClient(
                socket_path=str(config.kei.socket_path), timeout=config.kei.timeout_s
            )
        await register_catalog(registrar, agents, delegation.capabilities)
        logger.info("registered %d tools with kei-proxy", len(tool_specs(agents)))
    model = OpenAICompatibleModel(
        config.model,
        agents=agents,
        agent_descriptions=delegation.descriptions,
        ask_first=config.routing.ask_first,
        agent_capabilities=delegation.capabilities,
        email_to_assistant=config.email_to_assistant,
        one_voice=config.routing.one_voice,
        web_to_assistant=config.routing.web_to_assistant,
    )
    source = config.identity.source if config.identity else "pedro-realtime"
    worker = Worker(
        config,
        model,
        build_evaluator(config.kei, source),
        on_reasoning=print_reasoning if debug_reasoning else None,
        agents=agents,
        delegation=delegation,
        driver=driver,
        pi_logs=pi_logs,
    )
    if config.conversation_log is not None:
        logger.warning(SAVED, config.conversation_log.parent)
        if pi_logs is not None:
            logger.warning("Debug: the assistant's own logs are saved in %s", pi_logs)
    if config.identity is None:
        logger.warning("no identity configured: every request will be denied")
    if config.kei.socket_path is None:
        logger.warning("no kei.socket_path configured: every operation will be denied")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    logger.info("ready; Ctrl-C to stop")
    try:
        await worker.run(stop)
    finally:
        await model.aclose()
    return dataclasses.asdict(worker.counters)


async def confirm_command(
    config: WorkerConfig,
    pending_id: str,
    *,
    evaluator: PolicyEvaluator | None = None,
    delegation: Delegation | None = None,
    on_sending: Callable[[str], None] | None = None,
    slots: AgentSlots | None = None,
    now: Callable[[], datetime] | None = None,
) -> tuple[int, str]:
    """Confirm one pending write. Exit code 0 when it ran, 1 otherwise.

    ``evaluator`` and ``delegation`` are test seams; by default they are the same Kei
    path the worker uses and the registry plus password from config and env.
    ``on_sending`` hears the fixed text said before a delegation waits (voice).
    ``slots`` is the caller's record of working agents, so a busy one is refused.
    ``now`` is a test seam for the clock; by default the local time.
    """
    if evaluator is None:
        source = config.identity.source if config.identity else "pedro-realtime"
        evaluator = build_evaluator(config.kei, source)
    if delegation is None:
        delegation = load_delegation(config.agents)
    store = Store.open(config.state_db)
    try:
        handlers = FixtureHandlers(
            store=store, calendar_path=config.calendar_ics, delegator=delegation.delegator,
            slots=slots if slots is not None else AgentSlots(),
        )  # fmt: skip
        confirmer = Confirmer(
            config, store, evaluator, handlers, AuditLog(config.audit_log),
            agents=delegation.agents, capabilities=delegation.capabilities,
            **({} if now is None else {"now": now}),
        )  # fmt: skip
        result = await confirmer.confirm(pending_id, on_sending=on_sending)
    finally:
        store.close()
    return (0 if result.outcome is Outcome.EXECUTED else 1), result.text


def _pending_id(value: str) -> str:
    if not PENDING_ID.fullmatch(value):
        raise argparse.ArgumentTypeError("expected an id like p-1a2b3c4d")
    return value


def confirm_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="pedro-worker confirm",
        description="Confirm a pending write that the worker held (TOOLS-PLAN D1).",
    )
    parser.add_argument("pending_id", type=_pending_id)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        config = WorkerConfig.load(args.config)
        code, text = asyncio.run(confirm_command(config, args.pending_id))
    except (ConfigError, OSError) as exc:
        print(f"pedro-worker: {exc}", file=sys.stderr)
        return 2
    print(text)
    return code


def main(argv: list[str] | None = None) -> int:
    start_logging()
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["confirm"]:
        return confirm_main(argv[1:])
    parser = argparse.ArgumentParser(prog="pedro-worker", description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument(
        "--debug-reasoning",
        action="store_true",
        help="print bounded reasoning summaries to stderr (needs debug.conversation_log)",
    )
    export = parser.add_mutually_exclusive_group()
    export.add_argument(
        "--export-manifest",
        action="store_true",
        help="print the catalog as a kei.tool-manifest/v4 document and exit",
    )
    export.add_argument(
        "--export-tools",
        action="store_true",
        help="print the catalog as OpenAI-style tool schemas and exit",
    )
    args = parser.parse_args(argv)
    if args.export_manifest:
        print(json.dumps(serialize_tool_specs(tool_specs()), indent=2))
        return 0
    if args.export_tools:
        print(json.dumps(tool_definitions(), indent=2))
        return 0
    if args.config is None:
        parser.error("--config is required to serve")
    try:
        config = WorkerConfig.load(args.config)
        if config.debug.conversation_log:
            log_text()
        elif args.debug_reasoning:
            raise ConfigError("--debug-reasoning needs debug.conversation_log")
        counters = asyncio.run(serve(config, debug_reasoning=args.debug_reasoning))
    except (ConfigError, RegistrationError, OSError) as exc:
        print(f"pedro-worker: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(counters), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
