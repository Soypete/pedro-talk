"""``OpenShellDriver``: one assistant request through ``run-task`` in its OpenShell sandbox.

Offline only: the gateway is a fake ``SandboxClient`` with a tiny in-memory sandbox
file system (no grpc, no network). Request and result lines are the assistant contract
(``pedro_agents.contract``, ``fixtures/assistant``)."""

from __future__ import annotations

import ast
import json
import os
import stat
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pedro_agents import openshell as osh
from pedro_agents.contract import (
    MAX_LINE_BYTES,
    AssistantRequest,
    AssistantResult,
    decode_request,
    decode_result,
    encode_request,
    encode_result,
)
from pedro_agents.openshell import (
    KEEP_LOG,
    LABEL_AGENT,
    LABEL_CONFIG,
    LABEL_MANAGED_BY,
    LOG_DIR_IN_SANDBOX,
    MANAGED_BY,
    RUN_TASK,
    OpenShellDriver,
    SandboxFailure,
    SandboxProtocolError,
    SandboxTimeout,
    SandboxUnavailable,
    provider_for,
)
from pedro_agents.openshell_config import (
    AgentSandbox,
    GatewayConfig,
    OpenShellConfig,
    OpenShellConfigError,
    load_openshell_config,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "assistant"
AGENT = "assistant"
CID = "0123456789abcdef"
SECRET = "sk-test-should-never-leave-the-gateway"  # noqa: S105 - a canary, not a secret
REMOTE_LOG = f"{LOG_DIR_IN_SANDBOX}/{CID}.jsonl"
LOG_BODY = b'{"correlation_id":"0123456789abcdef","event":"model_message"}\n'


def request(cid: str = CID, task: str = "what's on my calendar today") -> AssistantRequest:
    return AssistantRequest.model_validate(
        {
            "correlation_id": cid,
            "task": task,
            "context": {
                "now": "2026-12-06T15:00:00-07:00",
                "time_zone": "America/Denver",
                "history": [],
                "active": [],
            },
        }
    )


def result_line(cid: str = CID, **kw: Any) -> bytes:
    doc: dict[str, Any] = {
        "correlation_id": cid,
        "status": "ok",
        "say": "You have one recording, at four.",
        "reason": None,
        "proposal": None,
        "draft": None,
    }
    doc.update(kw)
    return encode_result(AssistantResult.model_validate(doc))


# --- fakes ---


class FakeRpcError(Exception):
    """Looks like a grpc.RpcError / openshell GatewayError: ``code().name``."""

    def __init__(self, code: str) -> None:
        super().__init__(f"rpc failed: {code} with gateway detail {SECRET}")
        self._code = code

    def code(self) -> SimpleNamespace:
        return SimpleNamespace(name=self._code)


@dataclass(frozen=True)
class Ref:
    id: str
    labels: Mapping[str, str]
    status: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(phase=osh.READY_PHASE))


@dataclass(frozen=True)
class Chunk:
    stream: str
    data: bytes


@dataclass(frozen=True)
class Exit:
    exit_code: int


class FakeClient:
    """A ``SandboxClient`` stand-in: records calls and keeps the sandbox's files.

    ``run-task`` answers ``stdout``/``exit_code`` (default: a good result echoing the
    request's id) and, like the Pi logging extension, writes
    ``/sandbox/logs/<id>.jsonl``. ``find``, ``cat`` and ``rm`` act on ``files``.
    """

    def __init__(
        self,
        *,
        existing: Ref | None = None,
        stdout: bytes | None = None,
        exit_code: int | None = None,
        events: list[Any] | None = None,
        writes_log: bool = True,
        get_error: Exception | None = None,
        create_error: Exception | None = None,
        ready_error: Exception | None = None,
        exec_error: Exception | None = None,
        ready_phase: int = osh.READY_PHASE,
    ) -> None:
        self.existing = existing
        self.stdout = stdout
        self.exit_code = exit_code
        self.events = events
        self.writes_log = writes_log
        self.get_error = get_error
        self.create_error = create_error
        self.ready_error = ready_error
        self.exec_error = exec_error
        self.ready_phase = ready_phase
        self.files: dict[str, bytes] = {}
        self.fail: dict[str, Exception] = {}
        """Per-command failures (``"cat"``, ``"rm"``, ``"find"``) raised at exec."""
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.created: Ref | None = None
        self.closed = False
        self.rm_exit = 0
        self.log_body = LOG_BODY
        self.say: str | None = None
        self.stream_closed = False
        self.in_run_task: threading.Event | None = None
        self.release: threading.Event | None = None

    # sandbox CRUD

    def get(self, name: str, *, workspace: str) -> Ref:
        self.calls.append(("get", {"name": name, "workspace": workspace}))
        if self.get_error is not None:
            raise self.get_error
        ref = self.created or self.existing
        if ref is None:
            raise FakeRpcError("NOT_FOUND")
        return ref

    def create(
        self,
        *,
        workspace: str,
        spec: Any = None,
        name: str | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> Ref:
        self.calls.append(
            ("create", {"workspace": workspace, "spec": spec, "name": name, "labels": labels})
        )
        if self.create_error is not None:
            raise self.create_error
        self.created = Ref(id="sbx-created", labels=dict(labels or {}))
        return self.created

    def wait_ready(self, name: str, *, workspace: str, timeout_seconds: float) -> Ref:
        self.calls.append(("wait_ready", {"name": name, "timeout_seconds": timeout_seconds}))
        if self.ready_error is not None:
            raise self.ready_error
        ref = self.created or self.existing
        assert ref is not None
        return Ref(ref.id, ref.labels, SimpleNamespace(phase=self.ready_phase))

    # exec

    def exec_stream(
        self,
        sandbox: str,
        command: Sequence[str],
        *,
        workspace: str,
        stdin: bytes | None = None,
        timeout_seconds: int | None = None,
        no_login_shell: bool = False,
        **extra: Any,
    ) -> Iterator[Any]:
        argv = list(command)
        self.calls.append(
            (
                "exec",
                {
                    "sandbox": sandbox,
                    "command": argv,
                    "stdin": stdin,
                    "timeout_seconds": timeout_seconds,
                    "no_login_shell": no_login_shell,
                    "extra": extra,
                },
            )
        )
        if argv[0] in self.fail:
            raise self.fail[argv[0]]
        if argv[0] == RUN_TASK:
            assert argv[1:] in ([], [KEEP_LOG])
            return self._stream(self._run_task(stdin or b""))
        if argv[0] == "find":
            names = sorted(p for p in self.files if p.startswith(LOG_DIR_IN_SANDBOX + "/"))
            out = "".join(f"{p}\n" for p in names).encode()
            return self._stream([Chunk("stdout", out), Exit(0)])
        if argv[:2] == ["cat", "--"]:
            body = self.files.get(argv[2])
            if body is None:
                return self._stream([Chunk("stderr", b"no such file"), Exit(1)])
            return self._stream([Chunk("stdout", body), Exit(0)])
        if argv == ["rm", "-rf", "--", LOG_DIR_IN_SANDBOX]:
            for path in [p for p in self.files if p.startswith(LOG_DIR_IN_SANDBOX + "/")]:
                del self.files[path]
            return self._stream([Exit(self.rm_exit)])
        if argv[:3] == ["rm", "-f", "--"]:
            self.files.pop(argv[3], None)
            return self._stream([Exit(0)])
        raise AssertionError(f"unexpected command {argv}")

    def _run_task(self, stdin: bytes) -> list[Any]:
        if self.exec_error is not None:
            raise self.exec_error
        cid = decode_request(stdin).correlation_id
        if self.writes_log:
            self.files[f"{LOG_DIR_IN_SANDBOX}/{cid}.jsonl"] = self.log_body
        if self.in_run_task is not None and self.release is not None:
            self.in_run_task.set()
            self.release.wait(5)
        if self.events is not None:
            return self.events
        said = {} if self.say is None else {"say": self.say}
        out = self.stdout if self.stdout is not None else result_line(cid, **said)
        code = self.exit_code if self.exit_code is not None else 0
        return [Chunk("stdout", out), Exit(code)]

    def _stream(self, events: list[Any]) -> Iterator[Any]:
        try:
            for e in events:
                if isinstance(e, Exception):
                    raise e
                yield e
        finally:
            self.stream_closed = True

    def close(self) -> None:
        self.closed = True

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def execs(self) -> list[list[str]]:
        return [c[1]["command"] for c in self.calls if c[0] == "exec"]


# --- config helpers ---


def _tls(tmp: Path) -> dict[str, str]:
    paths = {}
    for name in ("ca.crt", "tls.crt", "tls.key"):
        p = tmp / name
        p.write_text("-----BEGIN PLACEHOLDER-----\n")
        p.chmod(0o600)
        paths[name] = str(p)
    return {"ca_path": paths["ca.crt"], "cert_path": paths["tls.crt"], "key_path": paths["tls.key"]}


def config_doc(tmp: Path, agents: tuple[str, ...] = (AGENT,)) -> dict[str, Any]:
    policy = tmp / "policy.json"
    policy.write_text(json.dumps({"version": 1}))
    return {
        "version": 1,
        "log_dir": str(tmp / "logs"),
        "gateway": {"endpoint": "https://localhost:17670", **_tls(tmp)},
        "agents": {
            a: {
                "sandbox": f"pedro-{a}",
                "image": f"localhost/pedro-agent-{a}:test",
                "policy_path": str(policy),
                "start_timeout_s": 60,
                "run_timeout_s": 30,
            }
            for a in agents
        },
    }


def write_config(tmp: Path, doc: dict[str, Any]) -> Path:
    path = tmp / "openshell.json"
    path.write_text(json.dumps(doc))
    return path


Specs = list[tuple[AgentSandbox, tuple[str, ...]]]


def make(
    tmp: Path, client: FakeClient, *, keep_logs: bool = True, **settings: Any
) -> tuple[OpenShellDriver, OpenShellConfig, Specs]:
    doc = config_doc(tmp)
    doc["agents"][AGENT].update(settings)
    cfg = load_openshell_config(write_config(tmp, doc), (AGENT,))
    specs: Specs = []

    def spec(sandbox: AgentSandbox, providers: tuple[str, ...]) -> dict[str, Any]:
        specs.append((sandbox, providers))
        return {"image": sandbox.image, "providers": [*providers]}

    driver = OpenShellDriver(
        cfg, client_factory=lambda gw: client, spec_factory=spec, keep_logs=keep_logs
    )
    return driver, cfg, specs


def owned(cfg: OpenShellConfig, agent: str = AGENT) -> Ref:
    return Ref(
        id="sbx-existing",
        labels={
            LABEL_MANAGED_BY: MANAGED_BY,
            LABEL_AGENT: agent,
            LABEL_CONFIG: cfg.agents[agent].fingerprint(provider_for(agent)),
        },
    )


def run(tmp: Path, client: FakeClient, req: AssistantRequest | None = None) -> AssistantResult:
    d, _, _ = make(tmp, client)
    return d.run(AGENT, req or request())


def local_logs(tmp: Path) -> dict[str, bytes]:
    root = tmp / "logs"
    return {p.name: p.read_bytes() for p in sorted(root.iterdir())} if root.exists() else {}


# --- happy path and lifecycle ---


def test_happy_path_creates_sandbox_execs_once_and_returns_the_result(tmp_path: Path) -> None:
    client = FakeClient()
    d, cfg, specs = make(tmp_path, client)
    req = request()
    result = d.run(AGENT, req)
    assert encode_result(result) == result_line()
    assert client.names()[:4] == ["get", "create", "wait_ready", "exec"]
    create = client.calls[1][1]
    assert create["name"] == "pedro-assistant"
    assert create["labels"] == {
        LABEL_MANAGED_BY: MANAGED_BY,
        LABEL_AGENT: AGENT,
        LABEL_CONFIG: cfg.agents[AGENT].fingerprint("kei-assistant"),
    }
    assert specs == [(cfg.agents[AGENT], ("kei-assistant",))]
    ex = client.calls[3][1]
    assert ex["command"] == [RUN_TASK, KEEP_LOG]
    assert ex["no_login_shell"] is True
    assert ex["timeout_seconds"] == 30
    assert ex["extra"] == {}  # no env, no workdir
    assert ex["stdin"] == encode_request(req)  # exactly the contract line
    assert client.closed


def test_the_provider_is_kei_and_the_agent_name() -> None:
    assert provider_for("assistant") == "kei-assistant"
    assert provider_for("podcast-inbox") == "kei-podcast-inbox"


def test_the_search_provider_is_attached_only_when_it_is_set(tmp_path: Path) -> None:
    for settings, wanted in (
        ({}, ("kei-assistant",)),
        ({"search_provider": False}, ("kei-assistant",)),
        ({"search_provider": True}, ("kei-assistant", "search-assistant")),
    ):
        client = FakeClient()
        d, _, specs = make(tmp_path, client, **settings)
        assert d.run(AGENT, request()).status == "ok"
        assert [providers for _, providers in specs] == [wanted]


def test_a_sandbox_without_the_search_provider_is_not_used_for_search(tmp_path: Path) -> None:
    client = FakeClient()
    _, without, _ = make(tmp_path, client)
    d, _, _ = make(tmp_path, client, search_provider=True)
    client.existing = owned(without)
    with pytest.raises(SandboxUnavailable) as exc:
        d.run(AGENT, request())
    assert exc.value.reason == "sandbox_config_changed"
    assert client.names() == ["get"]


def test_the_fingerprint_of_a_sandbox_without_search_is_as_before(tmp_path: Path) -> None:
    """Computed before ``search_provider`` existed. Another value would refuse every sandbox
    that is in use."""
    policy = tmp_path / "policy.json"
    policy.write_text('{"version": 1}')
    sandbox = AgentSandbox(sandbox="s", image="localhost/example:1", policy_path=policy)
    assert sandbox.fingerprint(*osh.providers_for("example", sandbox)) == "6fe1452ddc25d236"


def test_reuses_an_owned_sandbox_without_creating(tmp_path: Path) -> None:
    client = FakeClient()
    d, cfg, _ = make(tmp_path, client)
    client.existing = owned(cfg)
    assert d.run(AGENT, request()).status == "ok"
    assert client.names()[:3] == ["get", "wait_ready", "exec"]
    assert "create" not in client.names()


def test_refuses_a_same_name_sandbox_it_did_not_create(tmp_path: Path) -> None:
    client = FakeClient(existing=Ref(id="sbx-hand-made", labels={}))
    with pytest.raises(SandboxUnavailable) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "sandbox_not_owned"
    assert client.names() == ["get"]  # nothing created, run or copied


def test_an_owned_sandbox_without_the_provider_is_refused(tmp_path: Path) -> None:
    """A sandbox from the old driver (other provider, so other fingerprint) is not reused."""
    client = FakeClient()
    d, cfg, _ = make(tmp_path, client)
    old = cfg.agents[AGENT].fingerprint("pedro-model")
    client.existing = Ref("sbx-old", {**owned(cfg).labels, LABEL_CONFIG: old})
    with pytest.raises(SandboxUnavailable) as exc:
        d.run(AGENT, request())
    assert exc.value.reason == "sandbox_config_changed"
    assert client.names() == ["get"]


def test_never_deletes_or_stops_a_sandbox() -> None:
    tree = ast.parse(Path(osh.__file__).read_text())
    called = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not called & {"delete", "stop", "suspend", "wait_deleted"}


def test_phases_match_the_sdk() -> None:
    pb2 = pytest.importorskip("openshell._proto.openshell_pb2")
    assert pb2.SANDBOX_PHASE_READY == osh.READY_PHASE
    assert pb2.SANDBOX_PHASE_ERROR == osh.ERROR_PHASE


# --- results: the contract fixtures ---


def _good() -> list[bytes]:
    return (FIXTURES / "result.good.jsonl").read_bytes().splitlines(keepends=True)


def _bad() -> list[dict[str, str]]:
    return [json.loads(line) for line in (FIXTURES / "result.bad.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("line", _good())
def test_every_good_fixture_result_is_returned(tmp_path: Path, line: bytes) -> None:
    doc = json.loads(line)
    client = FakeClient(stdout=line, exit_code=1 if doc["status"] == "error" else 0)
    result = run(tmp_path, client, request(cid=doc["correlation_id"]))
    assert result == decode_result(line, doc["correlation_id"])


@pytest.mark.parametrize("case", _bad(), ids=lambda c: c["name"])
def test_every_bad_fixture_result_is_refused_with_its_code(
    tmp_path: Path, case: dict[str, str]
) -> None:
    client = FakeClient(stdout=case["line"].encode(), exit_code=0)
    with pytest.raises(SandboxProtocolError) as exc:
        run(tmp_path, client)
    assert exc.value.reason == case["error"]


def test_a_result_for_another_request_is_refused(tmp_path: Path) -> None:
    client = FakeClient(stdout=result_line("fedcba9876543210"))
    with pytest.raises(SandboxProtocolError) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "wrong_correlation_id"


def test_an_error_result_is_returned_for_the_worker(tmp_path: Path) -> None:
    line = result_line(status="error", say="I couldn't reach your mail.", reason="tool_failed")
    result = run(tmp_path, FakeClient(stdout=line, exit_code=1))
    assert result.status == "error"
    assert result.reason == "tool_failed"


def test_a_refusal_is_returned(tmp_path: Path) -> None:
    line = result_line(status="refused", say="I can't send email.", reason="not_allowed")
    assert run(tmp_path, FakeClient(stdout=line)).status == "refused"


@pytest.mark.parametrize(("status", "code"), [("ok", 1), ("refused", 1), ("error", 0)])
def test_status_and_exit_code_must_agree(tmp_path: Path, status: str, code: int) -> None:
    reason = None if status == "ok" else "x"
    client = FakeClient(stdout=result_line(status=status, reason=reason), exit_code=code)
    with pytest.raises(SandboxProtocolError) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "exit_status_mismatch"


def test_exit_2_means_run_task_refused_the_request(tmp_path: Path) -> None:
    with pytest.raises(SandboxProtocolError) as exc:
        run(tmp_path, FakeClient(stdout=b"", exit_code=2))
    assert exc.value.reason == "request_rejected"


@pytest.mark.parametrize("code", [3, 127, 137])
def test_other_exit_codes_fail(tmp_path: Path, code: int) -> None:
    with pytest.raises(SandboxProtocolError) as exc:
        run(tmp_path, FakeClient(stdout=b"Traceback\n", exit_code=code))
    assert exc.value.reason == "nonzero_exit"


def test_oversized_stdout_is_cut_off_while_streaming(tmp_path: Path) -> None:
    big = Chunk("stdout", b"x" * (MAX_LINE_BYTES // 2))
    client = FakeClient(events=[big, big, big, Exit(0)])
    with pytest.raises(SandboxProtocolError) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "line_too_long"
    assert client.stream_closed


def test_stderr_flood_is_cut_off(tmp_path: Path) -> None:
    client = FakeClient(events=[Chunk("stderr", b"e" * (65 * 1024)), Exit(0)])
    with pytest.raises(SandboxProtocolError) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "output_too_large"


def test_stderr_is_ignored(tmp_path: Path) -> None:
    events = [Chunk("stderr", b"pi debug"), Chunk("stdout", result_line()), Exit(0)]
    assert run(tmp_path, FakeClient(events=events)).status == "ok"


def test_stream_without_exit_is_an_unknown_outcome(tmp_path: Path) -> None:
    with pytest.raises(SandboxUnavailable) as exc:
        run(tmp_path, FakeClient(events=[Chunk("stdout", result_line())]))
    assert exc.value.reason == "exec_outcome_unknown"


# --- timeouts and gateway failures ---


def test_run_timeout_is_not_retried(tmp_path: Path) -> None:
    client = FakeClient(events=[Chunk("stdout", b"{"), FakeRpcError("DEADLINE_EXCEEDED")])
    with pytest.raises(SandboxTimeout) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "run_timeout"
    assert [argv[0] for argv in client.execs()].count(RUN_TASK) == 1


def test_broken_exec_stream_is_not_retried(tmp_path: Path) -> None:
    client = FakeClient(events=[FakeRpcError("INTERNAL")])
    with pytest.raises(SandboxUnavailable) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "exec_outcome_unknown"
    assert [argv[0] for argv in client.execs()].count(RUN_TASK) == 1


def test_sandbox_not_ready_in_time(tmp_path: Path) -> None:
    client = FakeClient(ready_error=RuntimeError("sandbox was not ready within timeout"))
    with pytest.raises(SandboxTimeout) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "sandbox_not_ready"
    assert "exec" not in client.names()


def test_sandbox_in_error_phase(tmp_path: Path) -> None:
    client = FakeClient(ready_error=RuntimeError("sandbox entered error phase"))
    d, _, _ = make(tmp_path, client)
    original_get = client.get

    def get(name: str, *, workspace: str) -> Ref:
        ref = original_get(name, workspace=workspace)
        if client.created is not None:
            return Ref(ref.id, ref.labels, SimpleNamespace(phase=osh.ERROR_PHASE))
        return ref

    client.get = get  # type: ignore[method-assign]
    with pytest.raises(SandboxUnavailable) as exc:
        d.run(AGENT, request())
    assert exc.value.reason == "sandbox_error"


def test_completed_sandbox_is_not_ready(tmp_path: Path) -> None:
    with pytest.raises(SandboxUnavailable) as exc:
        run(tmp_path, FakeClient(ready_phase=6))
    assert exc.value.reason == "sandbox_not_ready"


@pytest.mark.parametrize("code", ["UNAVAILABLE", "UNAUTHENTICATED"])
def test_gateway_down(tmp_path: Path, code: str) -> None:
    client = FakeClient(get_error=FakeRpcError(code))
    with pytest.raises(SandboxUnavailable) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "gateway_unavailable"
    assert SECRET not in str(exc.value)
    assert exc.value.__suppress_context__


def test_gateway_client_cannot_be_built(tmp_path: Path) -> None:
    cfg = load_openshell_config(write_config(tmp_path, config_doc(tmp_path)), (AGENT,))

    def broken(gw: GatewayConfig) -> FakeClient:
        raise OSError("cannot read key")

    d = OpenShellDriver(cfg, client_factory=broken, spec_factory=lambda s, p: None)
    with pytest.raises(SandboxUnavailable) as exc:
        d.run(AGENT, request())
    assert exc.value.reason == "gateway_client_failed"


def test_sandbox_create_fails(tmp_path: Path) -> None:
    client = FakeClient(create_error=FakeRpcError("INVALID_ARGUMENT"))
    with pytest.raises(SandboxUnavailable) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "sandbox_create_failed"
    assert "exec" not in client.names()


def test_sandbox_created_by_someone_else_meanwhile(tmp_path: Path) -> None:
    client = FakeClient(create_error=FakeRpcError("ALREADY_EXISTS"))
    with pytest.raises(SandboxUnavailable) as exc:
        run(tmp_path, client)
    assert exc.value.reason == "sandbox_not_owned"


def test_bad_policy_at_create(tmp_path: Path) -> None:
    client = FakeClient()
    cfg = load_openshell_config(write_config(tmp_path, config_doc(tmp_path)), (AGENT,))

    def spec(s: AgentSandbox, p: tuple[str, ...]) -> None:
        raise OpenShellConfigError("policy_invalid")

    d = OpenShellDriver(cfg, client_factory=lambda g: client, spec_factory=spec)
    with pytest.raises(SandboxUnavailable) as exc:
        d.run(AGENT, request())
    assert exc.value.reason == "policy_invalid"


# --- one run at a time per agent; nothing secret goes in ---


def test_unknown_agent(tmp_path: Path) -> None:
    client = FakeClient()
    d, _, _ = make(tmp_path, client)
    with pytest.raises(SandboxUnavailable) as exc:
        d.run("socials", request())
    assert exc.value.reason == "unknown_agent"
    assert client.calls == []


def test_a_second_run_for_a_busy_agent_is_refused(tmp_path: Path) -> None:
    client = FakeClient()
    client.in_run_task, client.release = threading.Event(), threading.Event()
    d, _, _ = make(tmp_path, client)
    first: list[AssistantResult] = []
    t = threading.Thread(target=lambda: first.append(d.run(AGENT, request())))
    t.start()
    assert client.in_run_task.wait(5)
    with pytest.raises(SandboxUnavailable) as exc:
        d.run(AGENT, request(cid="second-run"))
    assert exc.value.reason == "agent_busy"
    client.release.set()
    t.join(5)
    assert first[0].status == "ok"
    client.in_run_task = client.release = None
    assert d.run(AGENT, request(cid="third-run")).status == "ok"  # free again


def test_no_secret_reaches_argv_env_or_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    monkeypatch.setenv("KEI_RUNTIME_TOKEN", SECRET)
    client = FakeClient()
    run(tmp_path, client)
    dumped = repr(client.calls)
    assert SECRET not in dumped
    assert "BEGIN PLACEHOLDER" not in dumped  # mTLS material is never read by the driver
    assert all(c[1]["extra"] == {} for c in client.calls if c[0] == "exec")


# --- conversation logs: copied out after every run, then removed ---


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_log_is_copied_out_and_removed_after_a_good_run(tmp_path: Path) -> None:
    client = FakeClient()
    run(tmp_path, client)
    assert local_logs(tmp_path) == {f"{CID}.jsonl": LOG_BODY}
    assert _mode(tmp_path / "logs") == 0o700
    assert _mode(tmp_path / "logs" / f"{CID}.jsonl") == 0o600
    assert client.files == {}
    assert client.execs()[1:] == [
        ["find", LOG_DIR_IN_SANDBOX, "-maxdepth", "1", "-type", "f", "-name", "*.jsonl"],
        ["cat", "--", REMOTE_LOG],
        ["rm", "-f", "--", REMOTE_LOG],
    ]


@pytest.mark.parametrize(
    "client",
    [
        FakeClient(stdout=b"not json\n"),
        FakeClient(stdout=result_line("fedcba9876543210")),
        FakeClient(events=[Chunk("stdout", b"{"), FakeRpcError("DEADLINE_EXCEEDED")]),
        FakeClient(events=[FakeRpcError("INTERNAL")]),
        FakeClient(stdout=b"", exit_code=137),
    ],
    ids=["malformed", "wrong_id", "timeout", "broken_stream", "killed"],
)
def test_log_is_copied_out_after_a_failed_run(tmp_path: Path, client: FakeClient) -> None:
    with pytest.raises(SandboxFailure):
        run(tmp_path, client)
    assert local_logs(tmp_path) == {f"{CID}.jsonl": LOG_BODY}
    assert client.files == {}


def test_a_failed_copy_leaves_the_log_and_the_next_run_retries(tmp_path: Path) -> None:
    client = FakeClient()
    d, _, _ = make(tmp_path, client)
    client.fail["cat"] = FakeRpcError("UNAVAILABLE")
    assert d.run(AGENT, request()).status == "ok"  # a copy failure never fails the run
    assert client.files == {REMOTE_LOG: LOG_BODY}
    assert local_logs(tmp_path) == {}
    del client.fail["cat"]
    d.run(AGENT, request(cid="next-run"))
    assert local_logs(tmp_path) == {f"{CID}.jsonl": LOG_BODY, "next-run.jsonl": LOG_BODY}
    assert client.files == {}


def test_a_failed_remove_never_overwrites_the_local_copy(tmp_path: Path) -> None:
    client = FakeClient()
    d, _, _ = make(tmp_path, client)
    client.fail["rm"] = FakeRpcError("UNAVAILABLE")
    d.run(AGENT, request())
    client.files[REMOTE_LOG] = LOG_BODY + b'{"later":1}\n'  # the logger appended meanwhile
    del client.fail["rm"]
    d.run(AGENT, request(cid="next-run"))
    assert local_logs(tmp_path) == {
        f"{CID}.jsonl": LOG_BODY,
        f"{CID}.1.jsonl": LOG_BODY + b'{"later":1}\n',
        "next-run.jsonl": LOG_BODY,
    }


def test_no_log_is_fine(tmp_path: Path) -> None:
    client = FakeClient(writes_log=False)
    assert run(tmp_path, client).status == "ok"
    assert local_logs(tmp_path) == {}


def test_a_failed_listing_is_fine(tmp_path: Path) -> None:
    client = FakeClient(writes_log=False)
    client.fail["find"] = FakeRpcError("INTERNAL")
    assert run(tmp_path, client).status == "ok"


@pytest.mark.parametrize(
    "name",
    [
        f"{LOG_DIR_IN_SANDBOX}/../etc/passwd.jsonl",
        f"{LOG_DIR_IN_SANDBOX}/Upper.jsonl",
        f"{LOG_DIR_IN_SANDBOX}/x.jsonl.tmp",
        f"{LOG_DIR_IN_SANDBOX}/sub/x.jsonl",
        f"{LOG_DIR_IN_SANDBOX}/-rf.jsonl",
        "/etc/shadow",
    ],
)
def test_odd_names_from_the_sandbox_are_skipped(tmp_path: Path, name: str) -> None:
    client = FakeClient(writes_log=False)
    client.files[name] = b"x"
    run(tmp_path, client)
    assert local_logs(tmp_path) == {}
    assert client.files == {name: b"x"}
    assert all(argv[0] == "find" for argv in client.execs()[1:])


def test_an_oversized_log_is_left_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(osh, "MAX_LOG_BYTES", 16)
    client = FakeClient()
    assert run(tmp_path, client).status == "ok"
    assert client.files == {REMOTE_LOG: LOG_BODY}
    assert local_logs(tmp_path) == {}


def test_at_most_max_logs_are_copied_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(osh, "MAX_LOGS_PER_RUN", 2)
    client = FakeClient(writes_log=False)
    for i in range(4):
        client.files[f"{LOG_DIR_IN_SANDBOX}/old-{i}.jsonl"] = b"x\n"
    run(tmp_path, client)
    assert len(local_logs(tmp_path)) == 2
    assert len(client.files) == 2


def test_the_local_log_dir_refuses_a_symlink(tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", tmp_path / "logs")
    client = FakeClient()
    assert run(tmp_path, client).status == "ok"  # the run still answers
    assert client.files == {REMOTE_LOG: LOG_BODY}  # the log stays in the sandbox
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_an_existing_log_dir_is_tightened_to_0700(tmp_path: Path) -> None:
    (tmp_path / "logs").mkdir(mode=0o755)
    run(tmp_path, FakeClient())
    assert _mode(tmp_path / "logs") == 0o700


# --- no conversation logs (the default): removed in the sandbox, never copied ---

REMOVE = ["rm", "-rf", "--", LOG_DIR_IN_SANDBOX]


def test_logs_are_off_unless_they_are_asked_for(tmp_path: Path) -> None:
    cfg = load_openshell_config(write_config(tmp_path, config_doc(tmp_path)), (AGENT,))
    client = FakeClient()
    OpenShellDriver(cfg, client_factory=lambda gw: client, spec_factory=lambda s, p: {}).run(
        AGENT, request()
    )
    assert client.execs() == [[RUN_TASK], REMOVE]
    assert client.files == {}
    assert not (tmp_path / "logs").exists()


def test_run_task_is_asked_for_a_log_only_when_it_is_kept(tmp_path: Path) -> None:
    client = FakeClient()
    run(tmp_path, client)
    assert client.execs()[0] == [RUN_TASK, KEEP_LOG]


@pytest.mark.parametrize(
    "client",
    [
        FakeClient(stdout=b"not json\n"),
        FakeClient(events=[Chunk("stdout", b"{"), FakeRpcError("DEADLINE_EXCEEDED")]),
        FakeClient(events=[FakeRpcError("INTERNAL")]),
        FakeClient(events=[KeyboardInterrupt()]),
        FakeClient(stdout=b"", exit_code=137),
    ],
    ids=["malformed", "timeout", "broken_stream", "cancelled", "killed"],
)
def test_the_log_is_removed_after_a_failed_run(tmp_path: Path, client: FakeClient) -> None:
    driver, _, _ = make(tmp_path, client, keep_logs=False)
    with pytest.raises((SandboxFailure, KeyboardInterrupt)):
        driver.run(AGENT, request())
    assert client.execs()[-1] == REMOVE
    assert client.files == {}
    assert not (tmp_path / "logs").exists()


def test_leftover_logs_go_at_the_start_whatever_they_are_called(tmp_path: Path) -> None:
    client = FakeClient()
    client.files = {REMOTE_LOG: LOG_BODY, f"{LOG_DIR_IN_SANDBOX}/Odd name": b"x"}
    driver, _, _ = make(tmp_path, client, keep_logs=False)
    driver.prepare(AGENT)
    assert client.files == {}
    assert client.execs() == [REMOVE]
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize("how", ["error", "exit"])
def test_a_log_that_cannot_be_removed_is_reported_and_tried_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, how: str
) -> None:
    client = FakeClient()
    driver, _, _ = make(tmp_path, client, keep_logs=False)
    if how == "error":
        client.fail["rm"] = FakeRpcError("UNAVAILABLE")
    else:
        client.rm_exit = 1
    driver.prepare(AGENT)  # the assistant works all the same
    assert driver.run(AGENT, request()).status == "ok"
    assert caplog.text.count("could not be removed") == 2
    client.fail.clear()
    client.rm_exit = 0
    driver.run(AGENT, request(cid="next-run"))
    assert client.files == {}


# --- config ---


def test_config_loads(tmp_path: Path) -> None:
    cfg = load_openshell_config(write_config(tmp_path, config_doc(tmp_path)), (AGENT,))
    assert cfg.gateway_for(AGENT).grpc_target() == "localhost:17670"
    assert cfg.agents[AGENT].sandbox == "pedro-assistant"
    assert cfg.log_dir == tmp_path / "logs"
    assert len(cfg.agents[AGENT].fingerprint("kei-assistant")) == 16
    assert cfg.agents[AGENT].fingerprint("kei-a") != cfg.agents[AGENT].fingerprint("kei-b")


def test_prepare_makes_the_sandbox_and_runs_nothing(tmp_path: Path) -> None:
    client = FakeClient()
    driver, _, specs = make(tmp_path, client)
    driver.prepare(AGENT)
    assert client.names() == ["get", "create", "wait_ready"]
    assert client.closed
    driver.run(AGENT, request())
    assert len(specs) == 1  # the same sandbox


def test_prepare_fails_like_a_run_and_leaves_the_agent_free(tmp_path: Path) -> None:
    client = FakeClient(get_error=FakeRpcError("UNAVAILABLE"))
    driver, _, _ = make(tmp_path, client)
    for _ in range(2):
        with pytest.raises(osh.SandboxUnavailable) as exc:
            driver.prepare(AGENT)
        assert exc.value.reason == "gateway_unavailable"
    with pytest.raises(osh.SandboxUnavailable) as exc:
        driver.prepare("other")
    assert exc.value.reason == "unknown_agent"


CONNECTOR = "00000000-0000-4000-8000-000000000001"


@pytest.mark.parametrize("connector", [None, CONNECTOR])
def test_only_run_task_gets_only_the_gmail_connector(tmp_path: Path, connector: str | None) -> None:
    doc = config_doc(tmp_path)
    if connector is not None:
        doc["agents"][AGENT]["gmail_connector_id"] = connector
    cfg = load_openshell_config(write_config(tmp_path, doc), (AGENT,))
    client = FakeClient()
    driver = OpenShellDriver(
        cfg, client_factory=lambda gw: client, spec_factory=lambda s, p: {}, keep_logs=True
    )
    driver.run(AGENT, request())
    envs = {c["command"][0]: c["extra"].get("env") for n, c in client.calls if n == "exec"}
    assert set(envs) == {RUN_TASK, "find", "cat", "rm"}
    assert envs.pop(RUN_TASK) == (connector and {"KEI_GMAIL_CONNECTOR_ID": connector})
    assert set(envs.values()) == {None}


@pytest.mark.parametrize(
    "value",
    [
        "",
        "gmail",
        CONNECTOR.replace("-", ""),
        CONNECTOR + "\n",
        f"{{{CONNECTOR}}}",
        "../" + CONNECTOR,
    ],
)
def test_a_connector_that_is_not_a_uuid_is_refused(tmp_path: Path, value: str) -> None:
    doc = config_doc(tmp_path)
    doc["agents"][AGENT]["gmail_connector_id"] = value
    with pytest.raises(OpenShellConfigError) as exc:
        load_openshell_config(write_config(tmp_path, doc), (AGENT,))
    assert exc.value.reason == "invalid"


def test_the_connector_is_not_part_of_the_sandbox(tmp_path: Path) -> None:
    """It goes to one exec, so the same sandbox works with and without it."""
    doc = config_doc(tmp_path)
    without = load_openshell_config(write_config(tmp_path, doc), (AGENT,))
    doc["agents"][AGENT]["gmail_connector_id"] = CONNECTOR
    with_it = load_openshell_config(write_config(tmp_path, doc), (AGENT,))
    prints = {c.agents[AGENT].fingerprint("kei-a") for c in (without, with_it)}
    assert len(prints) == 1


def test_the_run_deadline_defaults_to_90_seconds(tmp_path: Path) -> None:
    doc = config_doc(tmp_path)
    del doc["agents"][AGENT]["run_timeout_s"]
    cfg = load_openshell_config(write_config(tmp_path, doc), (AGENT,))
    assert cfg.agents[AGENT].run_timeout_s == 90


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(extra=1),
        lambda d: d.pop("log_dir"),
        lambda d: d.update(log_dir="relative/logs"),
        lambda d: d["gateway"].update(endpoint="http://localhost:17670"),
        lambda d: d["gateway"].update(endpoint="https://user:pw@localhost:17670"),
        lambda d: d["gateway"].update(endpoint="https://localhost"),
        lambda d: d["gateway"].update(ca_path="/nonexistent/ca.crt"),
        lambda d: d["gateway"].update(token="x"),  # noqa: S106 - unknown key
        lambda d: d["agents"][AGENT].update(sandbox="Bad_Name"),
        lambda d: d["agents"][AGENT].update(image="IMG; rm -rf /"),
        lambda d: d["agents"][AGENT].update(provider="kei-assistant"),  # derived, never set
        lambda d: d["agents"][AGENT].update(run_timeout_s=0),
        lambda d: d["agents"][AGENT].update(run_timeout_s=601),
        lambda d: d["agents"][AGENT].update(env={"KEY": "v"}),
        lambda d: d["agents"][AGENT].update(policy_path="relative.json"),
        lambda d: d.pop("gateway"),
        lambda d: d["agents"].update(socials=dict(d["agents"][AGENT])),
    ],
)
def test_config_is_strict(tmp_path: Path, mutate: Any) -> None:
    doc = config_doc(tmp_path)
    mutate(doc)
    with pytest.raises(OpenShellConfigError) as exc:
        load_openshell_config(write_config(tmp_path, doc), (AGENT,))
    assert exc.value.reason == "invalid"


def test_config_agents_must_match(tmp_path: Path) -> None:
    path = write_config(tmp_path, config_doc(tmp_path))
    with pytest.raises(OpenShellConfigError) as exc:
        load_openshell_config(path, (AGENT, "socials"))
    assert exc.value.reason == "agents_mismatch"


def test_config_refuses_a_shared_key(tmp_path: Path) -> None:
    doc = config_doc(tmp_path)
    Path(doc["gateway"]["key_path"]).chmod(0o644)
    with pytest.raises(OpenShellConfigError):
        load_openshell_config(write_config(tmp_path, doc), (AGENT,))


def test_config_refuses_a_symlinked_policy(tmp_path: Path) -> None:
    doc = config_doc(tmp_path)
    link = tmp_path / "link.json"
    os.symlink(doc["agents"][AGENT]["policy_path"], link)
    doc["agents"][AGENT]["policy_path"] = str(link)
    with pytest.raises(OpenShellConfigError):
        load_openshell_config(write_config(tmp_path, doc), (AGENT,))


def test_config_refuses_a_non_object_policy(tmp_path: Path) -> None:
    doc = config_doc(tmp_path)
    Path(doc["agents"][AGENT]["policy_path"]).write_text("[]")
    with pytest.raises(OpenShellConfigError) as exc:
        load_openshell_config(write_config(tmp_path, doc), (AGENT,))
    assert exc.value.reason == "policy_invalid"


def test_sdk_spec_attaches_the_kei_provider_and_parses_the_policy(tmp_path: Path) -> None:
    pytest.importorskip("openshell")
    cfg = load_openshell_config(write_config(tmp_path, config_doc(tmp_path)), (AGENT,))
    sandbox = cfg.agents[AGENT]
    spec = osh.sdk_spec(sandbox, (provider_for(AGENT),))
    assert spec.template.image == sandbox.image
    assert list(spec.providers) == ["kei-assistant"]
    assert spec.policy.version == 1
    assert not spec.environment
    both = osh.sdk_spec(sandbox, ("kei-assistant", "search-assistant"))
    assert list(both.providers) == ["kei-assistant", "search-assistant"]
    sandbox.policy_path.write_text(json.dumps({"version": 1, "filesystem_policy": {}}))
    with pytest.raises(OpenShellConfigError):
        osh.sdk_spec(sandbox, (provider_for(AGENT),))


def test_the_example_config_loads(tmp_path: Path) -> None:
    """``openshell.example.json`` as shipped; only the file paths that must exist (mTLS
    bundle, policy) point at temporary files, so every key and value is checked."""
    doc = json.loads((Path(__file__).parent.parent / "openshell.example.json").read_text())
    tls = _tls(tmp_path)
    for key in ("ca_path", "cert_path", "key_path"):
        assert doc["gateway"][key].startswith("~/.config/openshell/gateways/")
        doc["gateway"][key] = tls[key]
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"version": 1}))
    for sandbox in doc["agents"].values():
        assert sandbox["policy_path"].startswith("~/")
        sandbox["policy_path"] = str(policy)
    cfg = load_openshell_config(write_config(tmp_path, doc), (AGENT,))
    assert cfg.log_dir == Path("~/.pedro-realtime/logs/sandbox").expanduser()
    assert cfg.agents[AGENT].sandbox == "pedro-assistant"
    assert cfg.agents[AGENT].run_timeout_s == 90
    assert cfg.gateway_for(AGENT).grpc_target() == "localhost:17670"
    assert provider_for(AGENT) == "kei-assistant"
