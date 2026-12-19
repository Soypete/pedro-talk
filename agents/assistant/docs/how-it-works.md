# How it works

The runtime is an OpenShell sandbox per agent: the image, `run-task`, the
mounted credential, tool registration and the sandbox policy are described in
[openshell.md](openshell.md). The call path below is the same in the sandbox.
There, `run-task` takes the place of `scripts/start-herdr.sh` (deprecated): it
builds the worktree under `/sandbox/runs/<run id>`, and the kei-proxy socket is
`/sandbox/kei/kei.sock`.

## Call path

```
Pi (bash / read / write)          owner mode: no runtime credential, no session id
  -> guard extension            blocks anything outside the agent's allowlist
  -> kei-lime-pi extension      intercepts each tool call
  -> kei-proxy                  over its owner-only socket (KEI_RUNTIME_SOCKET_PATH),
                                no token; holds the runtime credential; allow or deny
       deny  -> Pi gets a block reason; nothing runs
       allow -> .agent/bin/inbox (shim)
                  -> tools/bin/inbox-run (any KEI_* runtime credential removed)
                       -> tools/bin/inbox-real --source gmail ...   (internal/keiops)
                            per Gmail operation, on the same socket, no token:
                            POST /v1/authorize          tool inbox.gmail_read
                            POST /v1/credentials:release  -> credential for this call
                            Gmail API call with it
                  -> JSON output returned to Pi (never the credential)
```

Pi is started with `--no-skills --skill ./skill --no-context-files --no-mcp
--no-extensions -e <worktree>/guard/guard.ts -e <kei-lime-pi> --tools bash,read,write
... --provider kei-model-profile --model <profile model>` (see `cmd/piargs`). Only the guard and kei-lime-pi extensions are loaded, in that
order, and Pi has no tools beyond `bash`, `read` and `write`.

Kei harness targets are `shell:<command>`, `skill:<name>` and `path:<prefix>`. This
template's policy (`policy/kei-policy.json`) allows `shell:inbox` plus `path:` prefixes
(reads under the worktree, writes under `out/`) and denies `path:<worktree>/.agent/**`,
where the runtime env lives. `shell:inbox` matches any arguments,
so `tools/inbox` allowlists its own subcommands (`search`, `get`), flags and value
ranges. kei-lime-pi also refuses shell syntax it cannot interpret safely (chaining,
pipes, redirects, substitution).

## The guard

Kei alone cannot say "only these commands" or "writes only under `out/`": kei-proxy
answers `unmatched` for a shell command no `shell:` policy names, and kei-lime-pi then
lets Pi run it; a `path:` allow never grants a file call (only a `path:` deny
blocks). `guard/guard.ts` is a Pi extension loaded before kei-lime-pi that blocks,
with a fixed reason, every call that is not one of:

- `bash` whose command is at most 4096 bytes, contains none of `;` `|` `&` `$`
  `<` `>` `(` `)` `{` `}`, a backtick, a backslash or a control character (newline, CR, tab, ...), and whose first word is
  exactly one of `agent.json` `toolIds`;
- `read` of `agent.json` or of a path that resolves (symlinks followed) strictly
  under `skill/` or `out/`; never `.agent/` (the runtime env), `tools/`, `guard/` or
  `.git/`;
- `write` or `edit` of a path that resolves inside `<worktree>/out/`.

Paths must use only `A-Z a-z 0-9 . _ / -`, because Pi rewrites `~`, a leading `@`,
`file:` URLs and some unicode before opening a file. Any other tool is blocked. The
guard reads `$AGENT_ROOT/agent.json` (the worktree; Pi's working directory if unset)
when Pi loads it; if that file is unreadable, a `toolIds` entry is invalid or
reserved (a bash builtin or keyword, an exec wrapper such as `env` or `xargs`, a
shell or interpreter, or `pi`/`fd`/`rg`/`kei-proxy`, which run ahead of the shim), a
tool has no owner-executable regular-file shim at `.agent/bin/<id>`, a program of
the same name exists in Pi's bin dir (`$PI_CODING_AGENT_DIR/bin` or
`~/.pi/agent/bin`) or in `/bin`, `/usr/bin`, `/sbin`, `/usr/sbin`, `/usr/local/bin`
or `/opt/homebrew/bin`, or Pi's working directory is not
the worktree, every call is blocked. The guard also checks Pi's environment when
it loads. If `KEI_RUNTIME_TOKEN` or `KEI_SESSION_ID` is present (even empty),
`KEI_PI_SESSION_MODE` is not `owner`, or `KEI_RUNTIME_SOCKET_PATH` is not an
absolute path (an unset one would send calls to a default socket, possibly another
agent's kei-proxy), every call is blocked. Pi's bash tool also runs with this
environment: if `BASH_ENV`, `ENV`, `SHELLOPTS`,
`BASHOPTS` or `PS4` is set, or any `BASH_FUNC_*` variable exists (bash would source
a file, set options, trace with a command substitution, or import a function that
replaces the shim before the command runs), or the first `PATH` entry that is not
Pi's bin dir is not `<worktree>/.agent/bin` (compared by real path; an empty or
relative entry fails), every call is blocked. Pi's bin dir is computed the way Pi
1.5.2 does: `PI_CODING_AGENT_DIR` with a leading `~` or `~/` is expanded to the home
directory. Calls the guard lets
through still go to Kei, which decides and audits them.

## The shim

`bin/shim.sh` is copied to `.agent/bin/<toolId>` and put first on `PATH`. It:

1. refuses a first argument starting with `-`, so the model cannot choose `--source`
   or `--fixture`;
2. if the tool's live-source variable (`KEI_GMAIL_CONNECTOR_ID` for inbox) is set,
   runs `<worktree>/tools/bin/inbox-run --source gmail "$@"` (refused with
   `{"error":"socket_missing"}` if `KEI_RUNTIME_SOCKET_PATH` is unset);
3. otherwise runs `<worktree>/tools/bin/inbox-run --source fixture "$@"` against
   the offline mailbox.

`tools/bin/<toolId>-run` is `bin/strip-run.sh`, installed by `make build`. It unsets
`KEI_RUNTIME_TOKEN`, `KEI_SESSION_ID`, `KEI_RUNTIME_CONTROL_PLANE_URL` and
`KEI_PI_MODEL_API_KEY` and execs `tools/bin/<toolId>-real`: the CLI never gets the
runtime credential, session id, control-plane URL or model key. In owner mode Pi
has none of them; the wrapper stays as defense in depth. Every other variable,
including `KEI_RUNTIME_SOCKET_PATH` and `KEI_GMAIL_CONNECTOR_ID`, passes through.

## Connector calls through Kei (`internal/keiops`)

The live Gmail source uses the Agentware Go SDK (`github.com/haikeilabs/agentware/go`
v0.20.0): its operation Runner (`kei/operations`) authorizes each generated
operation (`gmailops.OpListMessages`, `gmailops.OpGetMessage` from
`kei-connector-contracts/gen/go` v0.21.1), has kei-proxy release the scoped
credential for exactly that call (`POST /v1/credentials:release`), and hands the
CLI a connection to `https://gmail.googleapis.com` that already carries it. The
CLI never reads a provider token from its environment.

Agentware's socket client (`kei/runtimesocket.Client`) always sends
`KEI_RUNTIME_TOKEN` and a named session, which owner mode must not have, so keiops
implements the Runner's `Authorizer` interface with a small tokenless client: the
same request bodies and schemas (`kei.authorize-request/v1`,
`kei.credential-release-request/v1`), no `Authorization` header and no
`X-Kei-Session`. On the owner-only socket those two routes are the only tokenless
ones; kei-proxy binds them to the installation owner's session. (`POST
/v1/commands:run`, which `kei-proxy run` uses, is token-only, so it cannot serve
owner mode; the template no longer uses it.)

keiops refuses to start if `KEI_RUNTIME_TOKEN` or `KEI_SESSION_ID` is in its
environment, if `KEI_RUNTIME_SOCKET_PATH` is not absolute, or if
`KEI_GMAIL_CONNECTOR_ID` is not a plain id. A deny, enrollment or connect answer,
a refused tokenless call (e.g. `owner_subject_unavailable`, `invalid_runtime_token`
when owner sessions are off) or an unreachable daemon stops before Gmail is called
and becomes a fixed error and exit code; only Kei's snake_case reason code is
passed on, never a daemon message, provider text or credential.

The generated `GetMessage` response carries only id, thread, snippet and date, so
for `gmail.messages.get` the CLI calls the same endpoint on the released
connection with Gmail's `format` parameter (`metadata` with From/Subject for
search, `full` for get) and keeps its own header and HTML handling. The
authorization is for that operation either way.

What the bundle needs before a call is allowed: the tool `inbox.gmail_read`
registered with the installation (`policy/kei-tools.json`, a v3 `harness_executor`
tool, registered at start-up by `kei-proxy runtime bootstrap` with
`KEI_TOOL_MANIFEST`; not `kei harness sync`, which takes only v2 manifests), a
group permit that names the Gmail connector (`kei policy create ... --allow
tool:inbox.gmail_read --connector <gmail>`; without the connector the call is
allowed but no credential is released, `connector_not_named`), and the
installation owner's linked Google identity in the verified v2 bundle. See the
README, "Gmail through Kei".

## Worktree as the unit

(The herdr path described here is deprecated; in OpenShell, `run-task` builds
the same worktree shape for each task.)

`scripts/start-herdr.sh` creates a herdr worktree for the agent. Everything the
agent uses lives inside it:

```
<worktree>/
  agent.json  skill/SKILL.md  policy/
  tools/bin/inbox-real      built by `make build` in the worktree
  tools/bin/inbox-run       strip wrapper (bin/strip-run.sh), installed by `make build`
  .agent/env                copied (no credential), mode 600, deleted by the pane once sourced
  .agent/bin/inbox          the shim
  .agent/sessions/          Pi session files (herdr only; the sandbox keeps none)
  out/                      the only place the agent may write
```

Outside the worktree, in the agent's own directory `<dir>`:

```
<dir>/.agent/env            pane env template, mode 600, no credential
<dir>/.agent/proxy.env      per-agent kei-proxy only: KEI_RUNTIME_TOKEN, KEI_RUNTIME_CONTROL_PLANE_URL; mode 600
<dir>/.agent/proxy/         per-agent kei-proxy state, mode 700 (KEI_RUNTIME_STATE_DIR)
<dir>/.agent/proxy/kei.sock per-agent kei-proxy socket (the default KEI_RUNTIME_SOCKET_PATH)
<dir>/.agent/pi/            Pi's agent dir (PI_CODING_AGENT_DIR), mode 700
<dir>/.agent/pi/models.json the Kei model profile as a Pi provider, mode 600, rewritten on every start
```

With a shared kei-proxy the last three are `<home>/proxy.env`, `<home>/proxy/` and
`<home>/proxy/kei.sock` instead, and `start-herdr.sh --socket` names the socket.

## The runtime credential

Only kei-proxy holds the runtime credential. Run one per host for a shared
installation, or one per agent for its own installation, identity and policy group:

```sh
scripts/start-kei-proxy.sh --shared <home> --port N   # credential <home>/proxy.env
scripts/start-kei-proxy.sh <dir> [--port N]           # credential <dir>/.agent/proxy.env
```

It checks the credential file (`check-env.sh`), creates the state dir (mode 700),
refuses a socket path over 95 bytes (kei-proxy binds in a staging path 8 bytes
longer), refuses to start if a kei-proxy already answers on the socket (removes a
stale one), drops the caller's environment except `HOME`, `PATH`, `TMPDIR`, user,
locale, time zone, TLS and proxy variables, sources the credential file, sets
`KEI_RUNTIME_SOCKET_PATH`, `KEI_RUNTIME_STATE_DIR`,
`KEI_PROXY_LISTEN_ADDR=127.0.0.1:<port>`, `KEI_TOKENLESS_OWNER_SESSION=true`,
`KEI_CREDENTIAL_RELEASE=identity` and `KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=false`,
and execs `kei-proxy serve` with no other
arguments. The credential is in its environment, never on a command line.

- `KEI_TOKENLESS_OWNER_SESSION=true`: kei-proxy serves tokenless owner calls only
  with it on, and it defaults to off when `ENV=production` or
  `KEI_RUNTIME_DEPLOYMENT=server`. `check-env.sh` refuses a credential file that
  sets it to anything but `true`, sets `ENV`, or sets `KEI_RUNTIME_DEPLOYMENT`
  without it (`env_owner_session_off`). Owner mode also needs the v2 policy bundle
  to carry a verified installation owner subject; without one, tokenless calls are
  refused with `owner_subject_unavailable`.
- `KEI_CREDENTIAL_RELEASE=identity`: kei-proxy serves `POST /v1/credentials:release`
  (and loads the owner's linked connector credentials) only in this mode. It also
  enables the token-only `POST /v1/commands:run`, which nothing here calls and a
  tokenless caller cannot reach.

Pi runs in kei-lime-pi's tokenless owner mode (`src/local-pdp-client.ts`): with
`KEI_PI_SESSION_MODE=owner` and no `KEI_SESSION_ID`, it sends no bearer token, and
the kei-proxy behind the socket binds every call to its installation owner.
kei-lime-pi's own model-profile option (`KEI_PI_MODEL_PROFILE=1`) is not used: it
runs `kei-proxy model profile` as Pi's child and needs the credential in Pi. The
profile is resolved before Pi starts instead (see "The model" below).

`start-herdr.sh` takes the socket from `--socket <path>` (absolute, only
`A-Z a-z 0-9 . _ / -`, because it is quoted into the pane command) or defaults to
`<dir>/.agent/proxy/kei.sock`, and refuses to start if it is not a socket
(`kei_proxy_not_running`; skipped with `--machine`). With `--socket` it checks only
`<dir>/.agent/env`. It copies `<dir>/.agent/env` (mode 600, no credential) into the
worktree only after `--policy-applied`, then runs this in the pane before
`herdr agent start`:

```sh
unset BASH_ENV ENV PS4; unset SHELLOPTS BASHOPTS 2>/dev/null; cd '<wt>'; set -a; . '<wt>/.agent/env'; set +a; rm -f '<wt>/.agent/env'; [ -n "${BASH_VERSION:-}" ] && { export -n SHELLOPTS BASHOPTS; for f in $(compgen -A function); do export -fn "$f"; done; }; unset KEI_RUNTIME_TOKEN KEI_SESSION_ID KEI_RUNTIME_CONTROL_PLANE_URL KEI_PI_MODEL_PROFILE KEI_PI_MODEL_PROFILE_ID KEI_PI_MODEL_API_KEY; export KEI_PI_SESSION_MODE=owner KEI_RUNTIME_SOCKET_PATH='<socket>' PI_CODING_AGENT_DIR='<dir>/.agent/pi' AGENT_ROOT='<wt>' PATH='<wt>/.agent/bin':"$PATH"
```

In bash, `SHELLOPTS` and `BASHOPTS` are readonly, so they are un-exported rather than
unset, and exported functions (which children receive as `BASH_FUNC_*` variables)
are un-exported; zsh does not pass `BASH_FUNC_*` variables on. The runtime
variables are unset in case the operator's shell had them, and owner mode, the
socket and Pi's agent dir are set last, so they win over anything in the env file.

`check-env.sh` refuses an `.agent/env` that sets `KEI_RUNTIME_TOKEN`,
`KEI_SESSION_ID`, `KEI_RUNTIME_CONTROL_PLANE_URL`, `KEI_PI_MODEL_PROFILE`,
`KEI_PI_MODEL_PROFILE_ID`, `KEI_PI_MODEL_API_KEY`, `PI_CODING_AGENT_DIR`,
`GMAIL_ACCESS_TOKEN` or a `KEI_PI_SESSION_MODE` other than `owner`, requires a credential file to be mode 600 with both of its keys, and
refuses `PATH`, `BASH_ENV`, `ENV`, `SHELLOPTS`, `BASHOPTS`, `PS4`, `LD_*`, `DYLD_*`,
`NODE_OPTIONS` and shell functions in either file. The guard re-checks Pi's
environment when it loads.

So Pi, the pane once it has run that line, the bash Pi starts, the shim and the tool
CLIs never hold the runtime credential or a session id; the worktree never holds a
credential file. The inbox CLI holds a released Gmail credential for the one call it
was released for. The socket is owner-only (same OS user), which is a same-user
boundary, not a per-process one.

With a shared kei-proxy, every agent on the host is the same installation owner to
Kei: one identity, one policy group. Per-agent limits come from the guard (each Pi
runs only its own `agent.json` `toolIds`) and from each worktree holding only its own
shims. Kei's audit still names the tool on every call (`shell:<toolId>` from
kei-lime-pi, `inbox.gmail_read` from the CLI).

In Kubernetes, run kei-proxy as a sidecar in the agent's pod: mount the runtime
credential Secret as a file into the sidecar only (not as container environment
variables, and not into the Pi container), set `KEI_TOKENLESS_OWNER_SESSION=true`
and `KEI_CREDENTIAL_RELEASE=identity` on the sidecar (a server deployment turns
owner sessions off by default), and share the socket directory with the Pi
container through an `emptyDir` volume; both containers run as the same UID,
because the socket is owner-only.

Pi's working directory, the shims, the env file, and the Kei `path:` policy
(`{{WORKTREE}}` is replaced with the worktree path by `policy/apply.sh`) all refer to
that one directory. Several agents therefore do not share tools or write locations;
with a shared kei-proxy they do share the Kei installation and its identity.

## The model

The Kei model profile decides Pi's model. kei-proxy is not on the inference path:
Pi calls the profile's endpoint directly. After `--policy-applied`, on every start,
`start-herdr.sh` runs:

```sh
scripts/resolve-model.sh --proxy-env <proxy.env> --socket <socket> --out <dir>/.agent/pi --worktree <wt> [--agent-id <uuid>] [--profile-id <uuid>]
```

`resolve-model.sh` checks `proxy.env` (`check-env.sh --proxy-env`), drops the
caller's environment except `HOME`, `PATH`, `TMPDIR`, user, locale and time zone,
sources `proxy.env`, and runs `cmd/resolvemodel` with only those paths and ids as
arguments. `proxy.env` defaults to `<dir>/.agent/proxy.env`, or to
`<home>/proxy.env` for `--socket <home>/proxy/kei.sock`; `--proxy-env` overrides
it. The profile id is `--model-profile-id` or `agent.json` `modelProfileId`
(`"default"` sends none); the agent id is `--kei-agent-id` (default: none, the
runtime's default agent).

`cmd/resolvemodel`:

1. checks that `--out` is outside the worktree (symlinks resolved; refused before
   any request with `config_in_worktree`), is a real directory owned by you
   (`pi_dir_unsafe`), and uses only quote-free characters (`bad_path`); creates it
   with mode 700 and removes any earlier `models.json`;
2. sends `GET /v1/model-config[?agent_id=..&profile_id=..]` on the socket with
   `Authorization: Bearer <token from its environment>`, no proxy, no redirects,
   a 10 s timeout and a 64 KiB response cap;
3. refuses `{"status":"no_profile"}` / `"profile_revoked"`, a response with a key
   (`credential` non-empty or `api_key`: `model_credential_in_listing`), a
   different profile or agent than asked for, a model id that is not a plain argv
   word, an endpoint that is not `http(s)` or has credentials, a query or a
   fragment, and an `auth_type` other than `none` or `api_key`;
4. for `api_key`, builds Pi's `"!command"` from `secret_ref` (AWS Secrets Manager,
   Azure Key Vault or GCP Secret Manager only; anything else is
   `secret_ref_unsupported`), with the cloud CLI's absolute path, found on the
   operator's `PATH` now and outside the worktree, because the worktree's
   `.agent/bin` is first on Pi's `PATH`;
5. writes `models.json` atomically (mode 600):

```json
{
  "providers": {
    "kei-model-profile": {
      "baseUrl": "https://api.openai.com/v1",
      "api": "openai-completions",
      "apiKey": "!'/opt/homebrew/bin/aws' secretsmanager get-secret-value --region 'us-east-1' --secret-id 'prod/pi/openai' --query SecretString --output text",
      "models": [{ "id": "gpt-4.1" }]
    }
  }
}
```

(`"apiKey": "kei-no-auth"` for `auth_type: none`). Pi 1.5.2 runs a `!command`
with `/bin/sh` when it first needs the key (10 s timeout, stderr discarded) and
caches the output in memory for the process lifetime; it is not put in Pi's
environment, so Pi's bash and the tools do not inherit it.

`cmd/piargs <wt> --models <dir>/.agent/pi/models.json` then adds `--provider
kei-model-profile --model <id>`, after checking the file holds exactly that one
provider and model. The pane exports `PI_CODING_AGENT_DIR=<dir>/.agent/pi`. Any
failure stops the start with `model_profile_unresolved` before the pane runs; Pi
never starts on a fallback model.

The runtime token reaches `resolvemodel` by environment only and is sent only on
the owner-only socket; `models.json` holds endpoint, model id, API kind and the
key command, never the token or the key. Only OpenAI Chat Completions endpoints
work (`openai-completions`); a Bedrock-native profile does not.

`kei-proxy model profile --metadata-only` (current runtime source) would give
the same data, but it calls the control plane directly and kei-proxy 0.9.1 has
no `--metadata-only` (it prints the key), so the socket route is used.

## Result-file contract

The agent writes one file, `out/<run_id>.json`, at most 64 KiB:

```json
{"run_id": "r-0123456789ab", "status": "ok", "say": "Three podcast emails this week. One asks for a guest slot.", "reason": null, "proposal": null, "draft": null}
```

These are the result fields of the assistant contract
([cmd/runtask/testdata/assistant/README.md](../cmd/runtask/testdata/assistant/README.md))
plus `run_id`, which matches `^r-[0-9a-f]{12}$` and the file name. `status` is
`ok`, `refused` or `error`. `say` is read aloud: 1 to 500 characters on one
line, no URLs. `reason` is `null` for `ok` and a snake_case code otherwise.
The example agent always writes `null` for `proposal` and `draft`. When a
call fails it reports `status: "error"` with the tool's own error code as the
`reason` (`kei_denied` only when Kei refused). It cannot try again: after a
failed source or a Kei refusal the guard blocks every further tool command
until the next prompt. A wrong flag (exit 2) may be corrected. In the sandbox,
`run-task` checks the file against the contract. The first valid file ends the
run. A file that breaks the contract is answered with `result_<code>`. A test checks that the
skill's examples pass.
