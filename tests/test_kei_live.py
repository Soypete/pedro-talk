"""The worker against a daemon with kei-proxy 0.14.0's rules, over a real Unix socket."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from haikeilabs.agentware.kei import KeiProxySocketAuthorizeClient
from pydantic import ValidationError

from pedro_protocol import Outcome
from pedro_worker.__main__ import confirm_command
from pedro_worker.audit import pseudonym
from pedro_worker.catalog import CATALOG
from pedro_worker.config import ConfigError, KeiConfig, WorkerConfig
from pedro_worker.policy import build_evaluator
from pedro_worker.registration import RegistrationError, register_catalog
from pedro_worker.worker import Worker

from .kei_daemon import PRINCIPAL, TOKEN, KeiDaemon, serving
from .worker_fakes import OWNER, SCHEDULE_3PM, ScriptedModel, call, config, utterance

ENV = {"KEI_RUNTIME_TOKEN": TOKEN}
READ = call("read_email_summary", {"since_hours": 24})
OPEN_PRINCIPAL = {"schema": "kei.session/v2", "service_principal_name": PRINCIPAL}


@pytest.fixture
def daemon(root: Path) -> Iterator[KeiDaemon]:
    with serving(KeiDaemon(permits={"read_email_summary"}), root / "kei.sock") as running:
        yield running


def worker(
    root: Path,
    calls: Any = READ,
    *,
    principal: str | None = PRINCIPAL,
    env: dict[str, str] | None = None,
) -> Worker:
    kei = KeiConfig(socket_path=root / "kei.sock", timeout_s=2, service_principal_name=principal)
    cfg = config(root).model_copy(update={"kei": kei})
    evaluator = build_evaluator(kei, "pedro-realtime", env=ENV if env is None else env)
    return Worker(cfg, ScriptedModel(calls), evaluator)


# Registration ----------------------------------------------------------------------------


async def test_the_catalog_registers_with_the_daemon(root: Path, daemon: KeiDaemon) -> None:
    client = KeiProxySocketAuthorizeClient(socket_path=str(root / "kei.sock"), env=ENV)
    await register_catalog(client)
    assert [tool["name"] for tool in daemon.tools] == list(CATALOG)
    assert {(tool["service"], tool["source"]) for tool in daemon.tools} == {
        ("pedro-realtime", "pedro_realtime")
    }


async def test_the_old_source_is_refused(root: Path, daemon: KeiDaemon) -> None:
    """Guards the fake: the manifest that failed on the real daemon fails here too."""

    class OldSource(KeiProxySocketAuthorizeClient):
        async def register_tools(self, manifest: Any) -> dict[str, Any]:
            tools = [{**tool, "source": "pedro-realtime"} for tool in manifest["tools"]]
            return await super().register_tools({**manifest, "tools": tools})

    with pytest.raises(RegistrationError) as refused:
        await register_catalog(OldSource(socket_path=str(root / "kei.sock"), env=ENV))
    assert refused.value.reason == "invalid_manifest"
    assert daemon.tools == []


# The principal session -------------------------------------------------------------------


async def test_an_allowed_read_runs_as_the_principal(root: Path, daemon: KeiDaemon) -> None:
    w = worker(root)
    assert (await w.handle(utterance())).outcome is not Outcome.DENIED
    assert w.handlers.calls == ["read_email_summary"]
    assert daemon.session_bodies == [OPEN_PRINCIPAL]
    assert OWNER not in json.dumps([daemon.session_bodies, daemon.authorize_bodies])
    assert {entry.subject for entry in w.audit.entries} == {pseudonym(OWNER)}


async def test_one_session_serves_many_calls(root: Path, daemon: KeiDaemon) -> None:
    w = worker(root)
    await w.handle(utterance())
    await w.handle(utterance())
    assert len(daemon.authorize_bodies) >= 2
    assert daemon.session_bodies == [OPEN_PRINCIPAL]


@pytest.mark.parametrize(
    ("denies", "reason"), [({"schedule_workflow"}, "deny"), (set(), "unknown_decision")]
)
async def test_a_deny_or_no_matching_policy_runs_nothing(
    root: Path, daemon: KeiDaemon, denies: set[str], reason: str
) -> None:
    daemon.denies = denies
    w = worker(root, SCHEDULE_3PM)
    assert (await w.handle(utterance())).outcome is Outcome.DENIED
    assert w.handlers.calls == []
    assert reason in {entry.reason_class for entry in w.audit.entries}


async def test_the_model_cannot_choose_the_principal(root: Path, daemon: KeiDaemon) -> None:
    w = worker(root, call("read_email_summary", {"service_principal_name": "sp-admin"}))
    await w.handle(utterance())
    assert w.handlers.calls == []
    assert "sp-admin" not in json.dumps([daemon.session_bodies, daemon.authorize_bodies])


# Sessions end ----------------------------------------------------------------------------


async def test_an_expired_session_is_reopened_as_the_principal(
    root: Path, daemon: KeiDaemon
) -> None:
    w = worker(root)
    await w.handle(utterance())
    daemon.expire_sessions()
    assert (await w.handle(utterance())).outcome is not Outcome.DENIED
    assert daemon.session_bodies == [OPEN_PRINCIPAL, OPEN_PRINCIPAL]
    assert len(w.handlers.calls) == 2


async def test_a_session_is_reopened_only_once(root: Path, daemon: KeiDaemon) -> None:
    daemon.sessions_last = False
    w = worker(root)
    assert (await w.handle(utterance())).outcome is Outcome.DENIED
    assert len(daemon.session_bodies) == 2
    assert w.handlers.calls == []


# Everything else fails closed --------------------------------------------------------------


async def test_the_proxy_going_down_denies(root: Path) -> None:
    daemon = KeiDaemon(permits={"read_email_summary"})
    w = worker(root)
    with serving(daemon, root / "kei.sock"):
        assert (await w.handle(utterance())).outcome is not Outcome.DENIED
    assert (await w.handle(utterance())).outcome is Outcome.DENIED
    assert len(w.handlers.calls) == 1
    assert "proxy_unavailable" in {entry.reason_class for entry in w.audit.entries}


@pytest.mark.parametrize(
    ("principal", "env", "reason"),
    [
        ("sp-unknown", ENV, "proxy_error"),
        (PRINCIPAL, {"KEI_RUNTIME_TOKEN": "wrong"}, "proxy_error"),
        (PRINCIPAL, {}, "missing_token"),
    ],
)
async def test_a_refused_sign_in_denies(
    root: Path, daemon: KeiDaemon, principal: str, env: dict[str, str], reason: str
) -> None:
    w = worker(root, principal=principal, env=env)
    assert (await w.handle(utterance())).outcome is Outcome.DENIED
    assert daemon.authorize_bodies == []
    assert reason in {entry.reason_class for entry in w.audit.entries}


async def test_a_session_for_anyone_else_is_not_used(root: Path, daemon: KeiDaemon) -> None:
    daemon.subject_type = "user"
    w = worker(root)
    assert (await w.handle(utterance())).outcome is Outcome.DENIED
    assert daemon.authorize_bodies == []
    assert "malformed_response" in {entry.reason_class for entry in w.audit.entries}


# Confirm and config ----------------------------------------------------------------------


async def test_confirm_signs_in_as_the_principal_too(
    root: Path, daemon: KeiDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEI_RUNTIME_TOKEN", TOKEN)
    daemon.permits = {"schedule_workflow"}
    w = worker(root, SCHEDULE_3PM)
    held = await w.handle(utterance())
    assert held.outcome is Outcome.NEEDS_CONFIRMATION
    code, _ = await confirm_command(w.config, held.text.rsplit(" ", 1)[-1])
    assert code == 0
    assert daemon.session_bodies == [OPEN_PRINCIPAL, OPEN_PRINCIPAL]


async def test_without_the_setting_the_user_session_is_unchanged(
    root: Path, daemon: KeiDaemon
) -> None:
    w = worker(root, principal=None)
    assert (await w.handle(utterance())).outcome is Outcome.DENIED
    assert daemon.session_bodies == [
        {"schema": "kei.session/v2", "source": "pedro-realtime", "external_id": OWNER}
    ]


def test_the_setting_is_optional_and_checked(root: Path) -> None:
    assert KeiConfig().service_principal_name is None
    for wrong in ("", "Pedro", "sp pedro", "p", "a" * 49, "sp-pedro\n"):
        with pytest.raises(ValidationError):
            KeiConfig(service_principal_name=wrong)
    path = root / "worker.json"
    body = json.loads(config(root).model_dump_json())
    body["kei"] = {"socket_path": str(root / "kei.sock"), "service_principal_name": PRINCIPAL}
    path.write_text(json.dumps(body))
    assert WorkerConfig.load(path).kei.service_principal_name == PRINCIPAL
    body["kei"]["runtime_token"] = "never-in-the-file"  # noqa: S105 - refused
    path.write_text(json.dumps(body))
    with pytest.raises(ConfigError):
        WorkerConfig.load(path)
