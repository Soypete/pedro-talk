# OpenShell runtime

An agent made from this template runs in an [OpenShell](https://github.com/ai-openshell/openshell)
sandbox: one container image per agent, one sandbox per agent, one task per
`run-task` call. The herdr path (`scripts/start-herdr.sh`) is deprecated.

An agent is made of:

| Part | Where | What it does |
| --- | --- | --- |
| Agent code | `agent.json`, `skill/`, `tools/<id>/`, `bin/shim.sh` | The skill and its argument-allowlisted tool CLIs |
| Agentware Kei connector client | `internal/keiops` | A tool's live source authorizes each connector operation on the kei-proxy socket and gets the credential released for that call |
| kei-proxy install | `/opt/kei/bin/kei-proxy` in the image | Built from kei-connector-runtime at `020b39b42`: 0.16.0 plus the Gmail fix |
| Runtime credential | the agent's OpenShell provider `kei-<agent>` (profile `openshell/providers/kei-runtime.yaml`); fallback: mounted read-only at `/run/kei/credential` | Provider: the sandbox holds only a placeholder, swapped by the OpenShell proxy on kei-proxy's control-plane requests. Fallback: read only by `kei-proxy-launch`. Never copied, uploaded, baked in, or put in the environment as a real token |
| Tool and policy sync | `policy/kei-tools.json`, `policy/kei-policy.json`, `policy/openshell/` | Tools registered by `kei-proxy runtime bootstrap` at start-up; Kei policy applied by an admin; the sandbox policy generated per agent |
| Container image | `images/agent/` | Pi 1.5.2, kei-lime-pi a31beab (0.1.4), the guard, the conversation log extension, the agent, `run-task` |

## Build the image

```sh
images/agent/build.sh <agent-dir> [--tag localhost/pi-agent-<id>:dev] [--platform linux/arm64]
```

Needs podman, git, Go, and checkouts of kei-connector-runtime and kei-lime-pi
(`KEI_CONNECTOR_RUNTIME`, `KEI_LIME_PI`; both private). `build.sh`:

1. stages four build contexts from git: the agent (tracked and unignored files,
   never `.agent/`, `out/` or env files), this template's runtime, kei-proxy at
   `020b39b42` (0.16.0 plus the Gmail fix of #364, not released yet), kei-lime-pi at `a31beab`;
2. downloads Go modules into a staged module cache, which the build reads as a
   `file://` GOPROXY (`go.sum` still checks every module);
3. checks `policy/kei-tools.json` with kei-proxy's own `LoadToolManifest` at the
   pinned version, plus the template's v3 rules (`images/agent/_manifestcheck`);
4. refuses to build if the agent or template context holds anything that looks
   like a `kh_live_` token or a private key;
5. runs `podman build` (`images/agent/Containerfile`).

The image has digest-pinned `node:22-bookworm-slim` and `golang:1.27-bookworm`
bases, runs as uid/gid 1000, and keeps `/opt` read-only. `/sandbox` is the only
writable dir. It has bash, fd and rg, and no npm, npx, corepack or yarn.

## The task contract

`run-task` speaks the assistant contract v1. The rules, the error codes and
the shared good and bad lines are in
[cmd/runtask/testdata/assistant/](../cmd/runtask/testdata/assistant/README.md).
They are copied byte for byte from the Python worker (`SOURCE` records the
commit; a test checks the copy), and `cmd/runtask/contract.go` replays every
case with the same code. Parsing uses `encoding/json/jsontext` (json/v2):
repeated keys, wrong-case keys, invalid UTF-8 and lone surrogates are refused.

stdin is one request line:

```json
{"schema": "pedro.assistant-request/v1", "correlation_id": "0123456789abcdef",
 "task": "what about tomorrow",
 "context": {"now": "2026-12-06T15:00:00-07:00", "time_zone": "America/Denver",
             "history": [{"owner": "...", "pedro": "..."}], "active": []}}
```

stdout is one result line:

```json
{"schema": "pedro.assistant-result/v1", "correlation_id": "0123456789abcdef",
 "status": "ok", "say": "I can set that.", "reason": null,
 "proposal": {"operation": "set_reminder", "arguments": {"in_minutes": 20, "text": "stretch"}},
 "draft": null}
```

Exit codes: 0 for `ok` and `refused`, 1 for `error`. If no valid
`correlation_id` can be read from stdin, nothing is written to stdout and the
exit is 2. A refused request that still has a valid `correlation_id` is
answered with `error` and `request_<code>` (`request_bad_value`, ...). Every
answer carries the request's `correlation_id`, including a result the skill
saved before Pi failed or ran out of time. Logs go to stderr and never carry a
credential.

**One deadline:** 80 s for the whole run (kei-proxy start-up, the model
profile and Pi), plus at most 8 s to stop Pi and kei-proxy. That stays under the
driver's 90 s, so the driver always gets a result line.

**Stopping children:** an OpenShell sandbox refuses a signal to a process group
(`kill -TERM -- -PID`: "Operation not permitted"). run-task tries the group,
then signals each descendant it finds in `/proc` (same user, children first)
and the child itself. No wait is without a limit: if a process can't be
stopped, run-task logs its pid and short name and still answers.

**The skill's result file** is `out/<run_id>.json`: the result line's
`status`, `say`, `reason`, `proposal` and `draft`, plus `run_id` (no `schema`
or `correlation_id`). run-task checks and removes `run_id`, makes `say` one
line, cuts a `say` over 500 characters or 512 bytes at its last sentence end
that fits (adding nothing), adds `schema` and `correlation_id`, and checks the
whole line against the contract. The first valid file ends the run: run-task
stops Pi and answers with it.

**The prompt** is the run id, one `Context: {...}` line written as Python's
`json.dumps` writes it, then the owner's words. The line is `weekday`, which
run-task works out from `now` in its own UTC offset, then the request's
context. `weekday` is not part of the request contract. `prompt()` in the
assistant's eval suite (`agents/evals/assistant/build_suite.py`) must build the
same text. Pi gets `TZ` from `context.time_zone`. The image has no `/usr/share/zoneinfo`, so every Go tool is built with
`-tags=timetzdata` and carries its own time zone database. A tool that uses
zones should also `import _ "time/tzdata"`, in case its Makefile sets its own
`-tags`.

Error reasons:

| Reason | Meaning |
| --- | --- |
| `request_<code>` | the request breaks the contract (`request_bad_value`, `request_wrong_keys`, ...) |
| `env_token_forbidden` | `KEI_SESSION_ID`, or a `KEI_RUNTIME_TOKEN` or `BRAVE_SEARCH_API_KEY` that is not an OpenShell placeholder |
| `credential_missing` | no provider placeholder and nothing mounted at `/run/kei/credential` |
| `provider_unsupported` | a provider placeholder is present, but the image was built with a kei-proxy before 0.16.0, which cannot use one |
| `credential_unusable` | the mounted file is not one `kh_live_` token |
| `log_unavailable` | the conversation log cannot be opened |
| `tool_manifest_invalid` | `policy/kei-tools.json` cannot be read |
| `tool_sync_failed` | `kei-proxy runtime bootstrap` did not register the tools |
| `kei_proxy_failed`, `kei_proxy_not_ready` | kei-proxy serve did not start |
| `model_profile_unresolved` | no usable Kei model profile |
| `pi_failed`, `timeout` | Pi failed, or the run passed its deadline |
| `result_missing`, `result_invalid`, `result_not_json` | no usable `out/<run_id>.json` |
| `result_<code>` | the result file breaks the contract (`result_bad_value`, ...) |
| the skill's reason | the skill reported `status: "error"` |

Each run:

1. With `--conversation-log`, opens the conversation log (below). Then starts `kei-proxy-launch serve`.
   If `policy/kei-tools.json` lists tools, run-task sets `KEI_TOOL_MANIFEST`,
   and the launcher first runs `kei-proxy runtime bootstrap`. Bootstrap
   reports a failed tool sync only as a stderr line (`runtime bootstrap: tool
   sync: ...` or `... tool manifest: ...`) and still exits 0. The launcher
   therefore treats that line, or a nonzero exit, as fatal, and Pi never
   starts. Agents without connector tools set no `KEI_TOOL_MANIFEST`.
2. Resolves Pi's model: `kei-proxy model profile --metadata-only` (through the
   launcher) piped into `resolvemodel --profile-json -`. The token stays in
   kei-proxy.
3. Builds a fresh worktree in `/sandbox/runs/<run id>`, then runs Pi with the
   guard, kei-lime-pi in tokenless owner mode, the conversation log extension
   (last, only with `--conversation-log`), the skill and an allowlisted environment. Pi runs with `--print`
   and `--no-session`.
4. Checks `out/<run id>.json`, stops kei-proxy and removes the worktree.

## The conversation log

Off unless `run-task` is called with `--conversation-log`, which is for debugging. Without it there is no
log, and what Pi and kei-proxy print is dropped instead of going to stderr.

Pi keeps no session file (`--no-session`). With the flag, the `convlog` extension
([convlog/convlog.ts](../convlog/convlog.ts)), loaded last, appends one JSON
line per event to `/sandbox/logs/<correlation_id>.jsonl`:

- each provider request payload as sent and the response status;
- every message at its end: the prompt, and assistant messages with
  reasoning, text, tool calls, usage and stop reason, and tool results,
  including the guard's blocks;
- each tool execution with its arguments, result and duration;
- turn boundaries and shutdown.

The text of web search results is not kept ([web-search.md](web-search.md)).

run-task adds a `run_start` and a `run_end` line, holding codes and timings
only. So a killed run still ends with `run_end` and `reason: "timeout"`, and
every line before the kill is whole. Every line has `correlation_id`.

- **Modes:** the directory is 0700 and the file 0600, set explicitly whatever
  the umask. No symlinks are followed.
- **Outside the worktree:** the guard lets Pi read and write only inside the
  worktree, so Pi cannot read its own log. File modes alone would not stop it,
  since Pi and the logger run as the same user.
- **Redaction:** every value is redacted before it is written. That covers
  known credential values from secret-named variables, token patterns (Kei,
  bearer, JWT, OpenAI and Anthropic, GitHub, Slack, AWS, Google, private keys,
  `password=` style assignments) and secret-named keys (`authorization`,
  `api_key`, ...). Only the secret is replaced. The cases are in
  `convlog/redaction-cases.jsonl`, for the Mac-side log to share.
- **Fails closed:** if the log cannot be opened, Pi does not start (an
  extension that fails to load makes Pi exit 1). If a later write fails,
  every further tool call is blocked.
- **Copy-out:** with the flag, the driver copies each log out with `find`, `cat` and `rm`
  after every run. The image build checks that all three exist.

Pi's hooks give the parsed assistant message, not the raw response bytes.
The parsed message holds everything the log needs.

## Running Pi locally

Run Pi on a development machine only this way. **Clean environment:** Pi
gets only the variables it needs, as with `env -i`. These are `HOME`, `PATH`,
`TMPDIR`, `LANG`, `TZ`, `PI_CODING_AGENT_DIR`, `PI_OFFLINE=1` and the
`CONVLOG_*` pair. A key, token or proxy variable in your shell (an
`OPENAI_API_KEY` placeholder, for example) must never reach it.

**Loopback stub model:** `models.json` points the `kei-model-profile`
provider at an OpenAI-compatible stub on `127.0.0.1`, with the no-auth key.
No request leaves the machine.

`convlog/pi-local.test.ts` does exactly this, with the pinned Pi, and is part
of `cd convlog && npm test`. Copy its `cleanEnv` and `stubModel` for any other
local run. A run against a real model belongs in the sandbox, with the
model's key from the Kei model profile.

Do not use `kei harness sync --manifest`. It accepts only v2 manifests (route
as a string) and rejects this template's v3 manifest.

## The runtime credential

Each agent has its own Kei runtime installation. Its credential is the line
`kei bot credential --installation <id> --workspace <workspace>` prints.

### Provider

The credential belongs in the agent's OpenShell provider (README, "Kei
credentials in OpenShell"):

```sh
openshell provider profile import -f openshell/providers/kei-runtime.yaml   # once per gateway
# later, after a change to that file: scripts/update-kei-profile.sh
scripts/create-kei-provider.sh <agent> <credential-file>                    # once per agent
scripts/create-sandbox.sh <agent-dir> --image <image> --model-endpoint https://<model-host>/v1
scripts/provider-swap-test.sh <agent>                                       # checks the swap (calls Kei)
```

OpenShell refuses sandbox names over 19 characters. `create-sandbox.sh` uses
the agent id and stops before creating anything if it is too long, so pass
`--name` for a longer id. The provider is still
`kei-<agent id>`.

The sandbox holds only a placeholder in `KEI_RUNTIME_TOKEN`, one of the forms
OpenShell 0.1.11 issues (`crates/openshell-core/src/secrets.rs`):

- `openshell:resolve:env:v<revision>_KEI_RUNTIME_TOKEN` (revision a nonzero uint64)
- `openshell:resolve:env:s<64 lowercase hex>_KEI_RUNTIME_TOKEN` (a stable handle)
- `openshell:resolve:env:KEI_RUNTIME_TOKEN`

run-task and the launcher accept exactly these, the set kei-proxy 0.16.0
accepts; any other value is refused (`env_token_forbidden`). OpenShell
does not resolve the bare form for an endpoint-bound credential such as this
one (`resolve_placeholder` wants a revision or handle), so in practice the
sandbox sees one of the first two. run-task gives the placeholder and
`KEI_RUNTIME_TOKEN_SOURCE=openshell` to the launcher only
(`KEI_CREDENTIAL_SOURCE=provider`); the launcher requires both and reads no
file. Pi and its tools get neither (see
[Provider mode in the image](#provider-mode-in-the-image)). OpenShell prefers this route
over file mounts: see
[ai-openshell/openshell#5708](https://github.com/ai-openshell/openshell/issues/5708),
where Secret volumes were withdrawn because raw Secret mounts bypass the
provider credential plane (delivery, audit, rotation).

### Mounted file (the fallback)

Without a provider, the credential is **mounted**
read-only at `/run/kei/credential`
(`scripts/create-sandbox.sh ... --credential-mount <host file>`):

- `kei-proxy-launch` (POSIX sh) is the only reader. It reads the file with the
  `read` builtin, checks the `kh_live_` form, exports it in its own process
  only, and execs kei-proxy. The token is never on a command line. run-task
  only `stat`s the file.
- run-task, Pi and the tools never have it in their environment. run-task
  refuses to run if the driver sets `KEI_SESSION_ID`, or a `KEI_RUNTIME_TOKEN`
  that is not a provider placeholder.
- The launcher unsets `KEI_RUNTIME_TOKEN_SOURCE` in this mode: with it set to
  `openshell`, kei-proxy 0.16.0 refuses a real token.
- OpenShell runs the whole workload as one uid (1000), so a separate uid for
  kei-proxy is not possible. The guard's deny-list is the barrier: it refuses
  any read, write or bash argument under `/run/kei`, `/proc` (kei-proxy's
  `/proc/<pid>/environ` holds the token) and `/sandbox/kei`, both before and
  after following symlinks.
- Rotate the credential by changing the mounted object (the Kubernetes Secret
  or the host file), then restart the sandbox.

### Kubernetes (Foundry)

The target is a per-agent Secret mounted read-only on tmpfs at
`/run/kei/credential`. Rotation means updating the Secret. What OpenShell
0.1.11 offers today (checked against the v0.1.11 and main sources of the
Kubernetes compute driver):

- `driver_config` volumes are **PersistentVolumeClaims only**. There is no
  Secret volume (in 0.1.11 or on main). A Secret mount needs one of: an
  upstream feature, a mutating admission webhook that adds the volume (not
  verified), or a PVC. The PVC option stores the token on a volume, against
  the mount-only rule.
- User namespaces (`hostUsers: false`): set `enable_user_namespaces` in the
  gateway's Kubernetes driver config, or `SandboxTemplate.user_namespaces` per
  sandbox through the SDK.
- With `defaultMode: 0400` the Secret's files are root's, and uid 1000 cannot
  read them. Use `0440` with `fsGroup: 1000`.
- Mount targets may not be under `/opt/openshell`, `/etc/openshell` or
  `/run/openshell`. `/run/kei` is allowed.

### Local podman

A read-only file bind mount through `driver_config` needs these gateway
settings. They are **not** on by default, and this repo does not change them:

```toml
[openshell.drivers.podman]
allow_driver_config = true
enable_bind_mounts = true

[openshell.drivers.podman.resource_admission]
enabled = false
```

Then create the sandbox with:

```json
{"podman": {"mounts": [{"type": "bind", "source": "<absolute host path>", "target": "/run/kei/credential", "read_only": true}]}}
```

as `openshell sandbox create --driver-config-json '<that JSON>'`. A labelled
named volume needs only `allow_driver_config`, but it copies the token into
the volume, so it is not used. A plain `podman run -v <file>:/run/kei/credential:ro`
of the image was checked with a dummy file: uid 1000 can read it, the launcher
reads it, and the token is in no log.

### Provider mode in the image

kei-proxy 0.16.0 is the first release that accepts the placeholder, with
`KEI_RUNTIME_TOKEN_SOURCE=openshell`; 0.14.0 and 0.15.0 refuse it. run-task
learns the image's kei-proxy version at build time
(`-X main.keiProxyVersion=${KEI_PROXY_VERSION}` in the Containerfile's runtime
stage), and provider mode is on only when that version is at least
`firstProviderRelease` in `cmd/runtask/main.go`. To move the pin, change
`KEI_PROXY_VERSION` in `images/agent/Containerfile` (all three stages),
`proxy_rev` and `proxy_version` in `images/agent/build.sh`, and the pins in
`images/agent/image_test.go` and `openshell/providers_test.go`. The image
compiles kei-proxy from the release tag, so there is no archive checksum to
pin.

`cmd/runtask/keiproxy_release_test.go` runs the pinned kei-proxy through the
real launcher against a loopback control plane with a made-up placeholder. It
builds the release tag from a kei-connector-runtime checkout, or runs the
published binary named by `KEI_PROXY_RELEASE_BIN`. Bootstrap registers the
tools and serve starts. Every request carries the placeholder only in
`Authorization`. The socket serves the template's tokenless calls and answers
401 on token-only routes. A real token with the openshell source is refused
before any request.

What the template calls on kei-proxy's socket, against its rule in placeholder mode that
only `POST /v1/authorize`, `POST /v1/credentials:release`,
`POST /v1/mcp-manifests:sync`, `/healthz` and `/readyz` are served without a
token:

| Caller | Socket call | With a placeholder |
| --- | --- | --- |
| run-task | dials the socket (readiness), nothing else | works |
| `internal/keiops` (tools) | `POST /v1/authorize`, `POST /v1/credentials:release` | served, as the owner |
| kei-lime-pi a31beab, owner mode | `POST /v1/authorize` | served, as the owner |
| kei-lime-pi MCP manifest sync | `POST /v1/mcp-manifests:sync` | served; not used (Pi runs with `--no-mcp`) |
| kei-lime-pi model profile | `GET /v1/model-config` and others | would answer 401; off (`KEI_PI_MODEL_PROFILE` is never set; run-task resolves the model with `kei-proxy model profile`) |
| kei-lime-pi session report | runs `kei-proxy hook pi` | kei-proxy is not on Pi's PATH, so it does not run, as today |

The launcher's own kei-proxy commands (`runtime bootstrap`,
`model profile --metadata-only`, `serve`) are CLI commands, which 0.16.0
supports with a placeholder. None needs a design change.

### Rotating the credential

Provider mode (checked against OpenShell 0.1.11's `secrets.rs` and its
provider docs): `openshell provider update kei-<agent> --credential
KEI_RUNTIME_TOKEN --wait` installs the new token in every attached sandbox.
A process started after that gets the new placeholder, and its requests carry
the new token. A process that is already running keeps its old revision
placeholder, which resolves to the old value while OpenShell retains it.
Each run-task call is a new process, and its kei-proxy lives only for that
task, so the next task uses the new token. No sandbox restart is needed, and
`stable_placeholder` (one placeholder that follows value updates) is not
needed either. Revoke the old token in Kei only after `--wait` reports every
sandbox updated and the running tasks have ended. Recreate the sandbox only
when the provider is replaced or detached: that revokes the old placeholders.

File mode: update the mounted object (the host file or the Kubernetes
Secret), then restart the sandbox.

## The sandbox policy

`cmd/sandboxpolicy` writes it per agent. See
[policy/openshell/README.md](../policy/openshell/README.md):

- kei-proxy alone may reach `app.haikeilabs.com:443`;
- node (Pi) alone may reach the model endpoint, only `GET <base>/models` and
  `POST <base>/chat/completions` (with `allowed_ips` for a private address);
- each tool CLI (`/opt/agent/tools/bin/<id>-real`) may reach only its
  own API host (inbox: list and get messages at Gmail; web: the search at Brave).
- `/sandbox` (and so `/sandbox/logs`) is writable; the guard, not the policy,
  keeps Pi out of the logs.

OpenShell also matches a rule's binary against parent processes. So run-task
and the launcher appear in no rule, and kei-proxy and Pi are siblings, not
parent and child. Use the protobuf JSON form (`filesystem`) in the driver's
`SandboxSpec.policy` and the YAML form (`filesystem_policy`) with the CLI. An
explicit policy replaces OpenShell's defaults, so the policy lists every path
the workload needs.

## Verified, and what is not

Verified locally (podman 6.1.3 on arm64, OpenShell 0.1.11, dummy credentials
only):

- Both images build: the template agent and the socials agent.
- In a socials sandbox with no mount, `run-task` returns `credential_missing`
  and exit 1.
- Egress from node to `example.com`, `app.haikeilabs.com` and
  `hacker-news.firebaseio.com` is denied: `EACCES`, and the gateway logs OCSF
  `DENIED ... transparent_tcp_policy_denied`.
- With a dummy credential bind-mounted (plain `podman run`, no network):
  - the template agent stops at `tool_sync_failed`, because bootstrap cannot
    reach Kei;
  - without a tool manifest, run-task stops at `model_profile_unresolved`.
- The dummy token appeared in no output in any of these runs.

Provider route: the `kei-runtime` profile lints and is imported on the local
gateway (workspace scope). With a real credential, the owner created the
provider, `provider-swap-test.sh` got HTTP 200 from Kei, and
`create-sandbox.sh` created the sandbox.

Not verified: a credentialed run (tools registered, model profile resolved, Pi
answering), the podman bind mount through the OpenShell gateway (it needs the
settings above), and anything on Kubernetes.
