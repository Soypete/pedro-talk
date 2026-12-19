# Run Pi in OpenShell with a Kei model profile

Run a Pi agent in an OpenShell sandbox. The agent gets its model from a Kei
model profile and its identity from a Kei runtime credential that only
kei-proxy can read. The sandbox's network rules allow only what the agent
needs.

The agent answers one task: "Summarise today's top five Hacker News stories."
Here is what happens:

- `run-task` reads the task on stdin, starts kei-proxy, and asks it for the
  agent's model profile.
- kei-proxy talks to Kei with the agent's runtime credential. The sandbox
  holds only an OpenShell placeholder for it. The OpenShell proxy swaps in
  the real credential only on kei-proxy's requests to Kei.
- Pi runs with the profile's model. The sandbox lets Pi's node process reach
  the model endpoint and nothing else.
- Pi's `hn` tool reads Hacker News. Only that tool's binary may reach
  `hacker-news.firebaseio.com`, and only with `GET`.
- `run-task` prints one JSON line with the answer.

Each step says how it was checked: **Run** (run as written, with dummy
credentials and placeholder hosts), **Tested** (covered by a test in this
repo), or **Not verified**.

## Layout

| Path | What it does |
| --- | --- |
| `images/agent/build.sh` | Builds the agent's image with podman |
| `images/agent/Containerfile` | Pi 1.5.2, kei-lime-pi, kei-proxy 0.16.0, the agent and `run-task` |
| `images/agent/kei-proxy-launch` | The only reader of the mounted credential; execs kei-proxy |
| `cmd/runtask` | `/opt/agent/bin/run-task`, the sandbox's entry point |
| `cmd/sandboxpolicy` | Writes the agent's OpenShell policy |
| `cmd/resolvemodel` | Turns the model profile into Pi's `models.json` |

## 1. Build the image

You need podman, Go, git, and checkouts of `kei-connector-runtime` and
`kei-lime-pi`. Both are private repositories.

```sh
export KEI_CONNECTOR_RUNTIME=~/code/kei-connector-runtime
export KEI_LIME_PI=~/code/kei-lime-pi
images/agent/build.sh . --tag localhost/pi-agent-example:dev
```

The image:

- has `fd` and `ripgrep`. Pi's read tools use them, and with `PI_OFFLINE=1`
  Pi does not download them;
- runs as uid 1000 and keeps `/opt` read-only;
- sets `PI_CODING_AGENT_DIR` to `/sandbox/pi`, a writable directory outside
  the image. Pi writes its settings and `models.json` there. Any writable
  path the policy allows works, for example a dir under `/tmp`.

Check the tools are there:

```sh
podman run --rm --network none localhost/pi-agent-example:dev \
  sh -c 'for b in fd rg node; do command -v $b; done; node /opt/pi/bin/pi --version'
```

**Run** (arm64; podman 6.1.3).

## 2. Create a Kei model profile

Use `auth_type none` on an HTTPS endpoint: Pi then needs no model key.

```sh
kei model-profiles create --workspace <workspace> \
  --display-name "<display name>" \
  --endpoint https://<model-host>/v1 \
  --default-model <model-id> \
  --auth-type none
kei model-profiles assign <profile-id> --workspace <workspace> --agent <agent-id>
```

**Not verified**: the flags are from `kei` 0.6.8's `-h` output, but the
commands were not run.

In the sandbox, `run-task` runs `kei-proxy model profile --metadata-only`
through the launcher and pipes its output into `resolvemodel --profile-json
-`. That writes `/sandbox/pi/models.json` with the profile's endpoint and
model. Model ids that contain `:` (for example `<family>:<variant>`) work.
**Tested** (`cmd/runtask`, `cmd/resolvemodel`).

## 3. Allow the model endpoint in the sandbox policy

```sh
go run ./cmd/sandboxpolicy --agent . \
  --model-endpoint https://<model-host>/v1 \
  [--model-allowed-ip <ip>/32] \
  --format yaml > /tmp/agent-policy.yaml
openshell policy lint /tmp/agent-policy.yaml
```

The `model` rule:

```yaml
  model:
    name: model
    endpoints:
      - host: "<model-host>"
        port: 443
        protocol: rest
        enforcement: enforce
        allowed_ips: ["<ip>/32"]
        rules:
          - allow:
              method: GET
              path: "/v1/models"
          - allow:
              method: POST
              path: "/v1/chat/completions"
    binaries:
      - path: "/usr/local/bin/node"
```

- `protocol: rest` makes the sandbox check each request's method and path.
  Only these two routes are allowed.
- `binaries` is `/usr/local/bin/node`, the node in `node:*` images. Pi is a
  node script, so the rule names node and not Pi.
- `allowed_ips` is needed when the model host resolves to a private address.
  Loopback and link-local addresses are never allowed.

The same policy lets only `/opt/kei/bin/kei-proxy` reach
`app.haikeilabs.com:443`.

**Run** (`sandboxpolicy` and `policy lint`) and **Tested**
(`cmd/sandboxpolicy`).

## 4. Give the agent a Kei identity

The agent needs three things in Kei: a runtime installation, the Kei agent it
runs as, and a service principal bound to both:

```sh
kei bot init --platform cli --name <installation-name> --agent <agent-id> --workspace <workspace>
kei bot agents add --installation <installation-id> --agent <agent-id> --default
kei service-principals create --name <principal-name>
kei service-principals bind <principal-name> --installation <installation-id> --agent <agent-id> --workspace <workspace>
kei bot credential --installation <installation-id> --workspace <workspace> > <credential-file>
chmod 0400 <credential-file>
```

**Not verified**: the syntax is from `kei --help`; the commands were not run.

`kei bot credential` prints the token once. Keep it in that file
(`chmod 600`) and nowhere else, and hand it to OpenShell as the agent's
**provider**:

```sh
openshell provider profile import -f openshell/providers/kei-runtime.yaml   # once per gateway
# later, after a change to that file: scripts/update-kei-profile.sh
scripts/create-kei-provider.sh <agent> <credential-file>
```

- The import was **Run** on a local gateway (workspace scope).
- `create-kei-provider.sh` is **Tested** with a stub `openshell` and a dummy
  token: the token reaches only the environment of `openshell provider
  create`, never argv or output. The owner has also **Run** it on a real gateway.

The sandbox then holds only a placeholder in `KEI_RUNTIME_TOKEN`. The OpenShell
proxy swaps in the real token on requests that the sandbox policy admits and
that fall inside the profile's endpoint (`app.haikeilabs.com:443`,
`/api/v1/**`). That rule is endpoint-scoped, not binary-scoped, so the policy
must admit no binary but kei-proxy to that host. `sandboxpolicy
--kei-provider` does this.

Check the swap (this calls Kei, so the owner runs it):

```sh
scripts/provider-swap-test.sh <agent>
```

It prints `http_status=200`, `installation_id=...` and `workspace_id=...`,
and nothing else. **Run** by the owner against Kei (200), and **Tested** with
a stub gateway.

This needs kei-proxy 0.16.0 or later, which the image pins. **Tested** with the
0.16.0 release, a made-up placeholder and a loopback control plane. **Not
verified** in a sandbox with a real credential.

The fallback, without a provider, is to **mount** the file read-only at
`/run/kei/credential`:

- With plain podman: `-v <credential-file>:/run/kei/credential:ro`. **Run**
  with a dummy file.
- Through an OpenShell podman gateway:
  `scripts/create-sandbox.sh ... --credential-mount <absolute file>`. The
  gateway must allow bind mounts first; see
  [docs/openshell.md](../openshell.md#local-podman). **Not verified**: the
  local gateway does not allow them.
- On Kubernetes: OpenShell has no Secret volumes, by design
  ([#5708](https://github.com/ai-openshell/openshell/issues/5708)).

In both modes, `run-task` refuses to run if `KEI_RUNTIME_TOKEN` holds anything
but a placeholder, or if `KEI_SESSION_ID` is set. The guard stops Pi's tools
from reading `/run/kei` or `/proc`. **Tested** (`cmd/runtask`, `guard`).

## 5. Run a Hacker News task

The example agent's tool is `inbox`. A Hacker News agent has a tool `hn`, at
`/opt/agent/tools/bin/hn-real`. It needs one more rule, for that tool's
binary only, `GET` only:

```yaml
  tool_hn_read:
    name: tool_hn_read
    endpoints:
      - host: "hacker-news.firebaseio.com"
        port: 443
        protocol: rest
        enforcement: enforce
        rules:
          - allow:
              method: GET
              path: "/v0/**"
    binaries:
      - path: "/opt/agent/tools/bin/hn-real"
```

**Run** (`openshell policy lint` accepts it). **Not verified**: no `hn` tool
exists in this repo, so the rule was not used in a sandbox. `sandboxpolicy`
does not generate it: it writes connector rules only for services it knows
(`gmail`).

Create the sandbox and send the task. `scripts/create-sandbox.sh` does the
same with the provider attached (`--provider kei-<agent>`); the command
below is the plain form used in the smoke test, with no provider. A sandbox
name has at most 19 characters:

```sh
openshell sandbox create --name <sandbox-name> \
  --from localhost/pi-agent-example:dev \
  --policy /tmp/agent-policy.yaml \
  --no-auto-providers --no-tty --detach
printf '%s' '{"task":"Summarise today'"'"'s top five Hacker News stories.","correlation_id":"<id>"}' \
  | openshell sandbox exec <sandbox-name> --no-tty --no-login-shell -- /opt/agent/bin/run-task
```

Without a mounted credential, `run-task` stops before starting kei-proxy and
prints:

```json
{"correlation_id":"<id>","status":"error","text":"The agent's Kei credential is not mounted.","reason":"credential_missing"}
```

**Run** (the socials agent, no mount). A credentialed run returns
`"status":"ok"` with the summary in `text`. **Not verified**: no real
credential was used.

## 6. Inspect and clean up

```sh
openshell sandbox list
openshell policy get <sandbox-name> --full
openshell logs <sandbox-name> -n 300
openshell sandbox delete <sandbox-name>
```

- `logs --tail` follows the log and does not exit. Use `-n` for a snapshot.
- A denied connection shows as an OCSF line, for example:
  `NET:OPEN [MED] DENIED /usr/local/bin/node(70) -> <host>:443 [reason:transparent_tcp_policy_denied]`.

**Run**.

## Troubleshooting

- **`openshell` cannot find the gateway or its mTLS certificates.** The CLI
  looks for its config under `$XDG_CONFIG_HOME/openshell`. If your shell sets
  `XDG_CONFIG_HOME` to another place (a dotfiles repo, say), the bundle is
  hidden. Run `XDG_CONFIG_HOME=$HOME/.config openshell status`. **Run**.
- **The gateway on macOS does not use podman.** Start it with
  `OPENSHELL_COMPUTE_DRIVER=podman`, and point
  `OPENSHELL_PODMAN_SOCKET` at the podman machine's API socket
  (`podman machine inspect --format '{{.ConnectionInfo.PodmanSocket.Path}}'`).
  **Not verified** in this run (the gateway was already running).
- **Model ids with `:`.** Pass them unchanged. `resolvemodel` writes them into
  `models.json`, and the Pi flags take them as one argument. **Tested**.
- **The `model` rule never matches.** The rule names the node binary, not
  Pi. Check `command -v node` in the image (`/usr/local/bin/node` in `node:*`
  images) and use that path. **Run**.
- **`tool_sync_failed`.** kei-proxy could not register the agent's tools. It
  prints the cause on stderr (`openshell logs`), and Pi is not started.
  **Tested**, and **Run** without a network.
