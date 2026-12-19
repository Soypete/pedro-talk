# OpenShell sandbox policy

`cmd/sandboxpolicy` writes an agent's OpenShell sandbox policy from its
`agent.json`, its `policy/kei-tools.json` and the model endpoint of its Kei
model profile. One sandbox per agent, so one policy per agent.

```sh
go run ./cmd/sandboxpolicy --agent . \
  --model-endpoint https://<model-host>/v1 [--model-allowed-ip <ip>/32] \
  [--format json|yaml] > policy/openshell/<agent>.json
```

- `json` (default) is protobuf JSON for the gateway API (`SandboxPolicy`:
  `filesystem`, enum names). The driver puts it in `SandboxSpec.policy`.
- `yaml` is the file `openshell sandbox create --policy` and
  `openshell policy lint` take (`filesystem_policy`).

`example.json` and `example.yaml` are the output for this agent
with a placeholder endpoint (`https://models.example.test/v1`,
`100.64.0.10/32`). A test fails if they are stale; regenerate them with:

```sh
for f in json yaml; do
  go run ./cmd/sandboxpolicy --agent . --model-endpoint https://models.example.test/v1 \
    --model-allowed-ip 100.64.0.10/32 --format $f > policy/openshell/example.$f
done
```

What the policy allows (everything else is denied):

| Rule | Binary (only) | Destination |
| --- | --- | --- |
| `kei_control_plane` | `/opt/kei/bin/kei-proxy` | `app.haikeilabs.com:443` (`--control-plane`) |
| `model` | `/usr/local/bin/node` (Pi) | the model host: `GET <base>/models`, `POST <base>/chat/completions` |
| `tool_<id>_<service>` | `/opt/agent/tools/bin/<id>-real` | the connector's API (`gmail`: `GET /gmail/v1/users/me/messages[/*]` on `gmail.googleapis.com`; `brave_search`: `GET /res/v1/web/search` on `api.search.brave.com`) |

A tool with no Kei connector tool in `kei-tools.json` gets no rule. A service
the generator has no endpoints for is refused (`unknown_service`): add it to
`services` in `cmd/sandboxpolicy` first.

OpenShell matches a rule's binary and also any of its parent processes. So
`run-task` (the parent of kei-proxy and Pi) is in no rule, kei-proxy and Pi
are siblings, and no shell or interpreter other than node is listed. The tools
Pi runs are node's descendants, so they can also reach the model endpoint (and
only that endpoint, with those two routes).

Filesystem: `/opt/agent`, `/opt/kei`, `/opt/kei-lime-pi`, `/opt/pi`, the
credential mount `/run/kei` and system paths are read-only; only `/sandbox`,
`/tmp` and `/dev/null` are writable. Landlock is `hard_requirement`. The
workload runs as UID/GID 1000.
