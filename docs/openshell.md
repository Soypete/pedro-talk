# OpenShell driver: the assistant's sandbox

The assistant runs in its own [OpenShell](https://pypi.org/project/openshell/) sandbox.
The worker reaches it through `pedro_agents/openshell.py` (`OpenShellDriver`), configured
by `pedro_agents/openshell_config.py`. One request goes in and one result comes out,
both in the assistant contract (`pedro_agents/contract.py`, `fixtures/assistant/README.md`).

```python
from pedro_agents.openshell import OpenShellDriver, sdk_client_factory, sdk_spec
from pedro_agents.openshell_config import load_openshell_config

cfg = load_openshell_config(path, ("assistant",))
driver = OpenShellDriver(cfg, client_factory=sdk_client_factory, spec_factory=sdk_spec)
result = driver.run("assistant", request)  # AssistantRequest -> AssistantResult
```

`run` blocks for the sandbox start plus the run deadline, so call it from a thread.

## Install

The SDK is an optional extra, pinned to `openshell==0.1.12`. Use the same version of the
gateway. This repository has not checked 0.1.12 against a live gateway:

```sh
uv sync --extra openshell
```

Without it, offline tests still run. `sdk_client_factory` and `sdk_spec` then fail with
`openshell_sdk_missing`.

## The config file

See `openshell.example.json`. Unknown keys anywhere are refused, so there is nowhere to
put a secret. The file's agents must be exactly the names passed to
`load_openshell_config`. Errors carry a fixed reason (`not_found`, `invalid`,
`agents_mismatch`, `policy_invalid`, ...) and never echo the file.

| Field | Meaning |
| --- | --- |
| `log_dir` | Where conversation logs are copied on the Mac when `debug.conversation_log` is on in the worker config. Nothing is made there otherwise. Absolute or `~/`. It is created `0700`, and an existing directory is tightened to `0700`. |
| `gateway.endpoint` | `https://host:port` only (default `https://localhost:17670`). |
| `gateway.ca_path`, `cert_path`, `key_path` | The mTLS client bundle, **by path**. They must be regular files, not symlinks, and the key must be `0600`. The SDK reads them; Pedro never copies or logs them. |
| `gateway.workspace` | OpenShell workspace (default `default`). |
| `gateway.rpc_timeout_s` | Deadline for each get/create call (default 30). |
| `agents.<name>.sandbox` | The sandbox name, for example `pedro-assistant`. |
| `agents.<name>.image` | Image reference. Pin `@sha256:` for anything but a local stub. |
| `agents.<name>.policy_path` | The sandbox policy as a **`SandboxPolicy` protobuf message in JSON** (`filesystem`, `landlock`, `process`, `network_policies`), not the CLI's authored YAML (`filesystem_policy`). Unknown fields are refused. It replaces the image defaults, so it must be complete: `{"version": 1}` alone makes the sandbox exit. It must make `/sandbox/logs` read-write. |
| `agents.<name>.start_timeout_s` | How long to wait for the sandbox to become ready (1-600, default 240). |
| `agents.<name>.run_timeout_s` | Deadline for one `run-task` (1-600, default 90). Pi's own deadline in the sandbox must be shorter. |
| `agents.<name>.gmail_connector_id` | Optional: the UUID of the Kei connector for the owner's real Gmail. Unset means the made-up mailbox in the image. Changing it needs no new sandbox. |
| `agents.<name>.search_provider` | Optional, default `false`: also attach the provider `search-<agent>`, so web search is live. See below. |
| `agents.<name>.gateway` | Optional per-agent gateway, overriding the top-level one. |

`openshell.moshi-pi.example.json` goes with `config.moshi-pi.pedrogpt.example.json`: Moshi mode
where email goes to Pi ([how](tool-loop.md)). Its agent is called `example`, because the
credential provider on the gateway is `kei-example`. Its sandbox is Pedro's own,
`pedro-pi`, and never the sandbox `example` that you made yourself: the driver refuses
that one. Keep the sandbox name at 19 characters or fewer.

Providers have no names in this file. Every sandbox gets the credential provider **`kei-<agent>`**
(`provider_for`), and that provider must exist on the gateway. The gateway injects the
credential; Pedro never sees it.

**Web search** needs two more things, and both change the sandbox's fingerprint:

- `"search_provider": true` attaches `search-<agent>` (type `brave-search`). It must exist on the
  gateway; `agents/assistant/scripts/create-search-provider.sh` makes it.
- The policy file needs the rule `tool_web_brave_search` from
  `agents/assistant/policy/openshell/example.json`. It allows `GET /res/v1/web/search` on `api.search.brave.com`
  for the web tool only. To add it to a policy file that you have:

  ```sh
  jq --slurpfile t agents/assistant/policy/openshell/example.json \
    '.network_policies.tool_web_brave_search = $t[0].network_policies.tool_web_brave_search' \
    old.policy.json > new.policy.json
  ```

The image must have the web tool too. The old sandbox is then refused with
`sandbox_config_changed`, and you delete it yourself or give the new one another name.

`driver.prepare("assistant")` does step 1 below and nothing else. In Moshi mode with email through
Pi the worker calls it **when it starts**, so starting the worker can create the sandbox. It tries
again every 30 s until that works, and logs `assistant_ready` or `assistant_not_ready`. An email
request before that is told to try again in a minute; it does not wait, and no time counts against it.
If somebody deletes the sandbox later, the next request creates it again, and that does count.

## What one run does

1. **Ready the sandbox.** The rule is *create on first use, reuse only our own, never
   delete*. A missing sandbox is created with the image, the policy, its
   providers and three labels: `pedro-managed-by=pedro-worker`, `pedro-agent=<name>` and
   `pedro-config=<fingerprint of image, policy and providers>`. An existing sandbox is
   reused only when all three labels match. Otherwise the run fails with
   `sandbox_not_owned` or `sandbox_config_changed`, and you delete that sandbox yourself
   (`openshell sandbox delete <name>`). A sandbox made by the earlier driver, which had
   no `kei-` provider, is refused this way.
2. **Exec once.** `/opt/agent/bin/run-task` runs with no login shell and no
   environment, except `KEI_GMAIL_CONNECTOR_ID` when `gmail_connector_id` is set. No other
   variable can be passed, and the log commands below get none. Stdin is exactly `contract.encode_request(request)`. Stdout is capped at
   the contract's 64 KiB line limit while it streams; stderr is counted (capped at
   64 KiB) and dropped.
3. **Check the answer.** `contract.decode_result` checks it against the request's
   correlation id. The exit code must match the status: 0 for `ok` and `refused`, 1 for
   `error`. Exit 2 means `run-task` refused the request. All three statuses are
   returned; the worker decides what an `error` result means for the owner.
4. **Remove the logs.** After every run that reached the sandbox, including timeouts, bad
   output and killed runs, the driver runs `rm -rf /sandbox/logs` without reading it. It does the
   same when the worker makes the sandbox ready at its start, for what an earlier worker left
   behind. If it fails there is a warning, and the next run tries again. The current image writes
   a log for every run; a newer one writes none unless `run-task` gets `--conversation-log`.

   With `debug.conversation_log` on (`keep_logs=True`) the driver passes that flag and copies
   the logs out first:
   - The driver lists `/sandbox/logs/*.jsonl` (`find`). It copies only names that are a
     contract correlation id plus `.jsonl`.
   - It reads each file with `cat` (at most 32 MiB) and writes it to `log_dir/<id>.jsonl`
     with mode `0600`. The file is written to a temporary file first and linked into
     place. An earlier copy is never overwritten; a name clash gets `<id>.N.jsonl`.
   - Then it runs `rm -f` on the sandbox copy.
   - At most 20 logs are copied per run. A copy that fails leaves the file in the sandbox
     for the next run. A log problem never changes the run's result.

One `run-task` per run: an exec whose outcome is unknown (deadline, broken stream) fails
and is never retried, because the assistant may already have acted. A second run for an
agent that is still running fails with `agent_busy`.

The driver does not redact logs (the logging extension in the sandbox does) and does not
delete them later (the worker keeps them 14 days).

## Failures

`run` raises `SandboxFailure` (`SandboxUnavailable`, `SandboxTimeout` or
`SandboxProtocolError`) with a fixed `reason`. No message carries sandbox output or
gateway text.

| Reason | Meaning |
| --- | --- |
| `not_json`, `bad_schema`, `wrong_keys`, `bad_value`, `bad_combination`, `wrong_correlation_id`, `line_too_long` | The result line broke the contract |
| `exit_status_mismatch`, `request_rejected`, `nonzero_exit` | Exit code and status disagree; exit 2; any other exit code |
| `output_too_large`, `stream_event_invalid`, `exec_outcome_unknown` | Stderr flood; odd stream; no exit code or a broken stream |
| `run_timeout`, `sandbox_not_ready`, `gateway_timeout` | Deadlines |
| `gateway_unavailable`, `gateway_client_failed` | The gateway is down, or mTLS failed |
| `sandbox_create_failed`, `sandbox_error`, `sandbox_identity_changed`, `policy_invalid`, `spec_invalid` | Creating or starting the sandbox failed |
| `sandbox_not_owned`, `sandbox_config_changed` | A sandbox of that name exists that Pedro may not use |
| `unknown_agent`, `agent_busy`, `openshell_sdk_missing`, `request_line_too_long` | Caller or setup problems (the last: the request itself is over 64 KiB) |

## Tests

`tests/test_openshell.py` runs offline against a fake gateway. It runs every line in
`fixtures/assistant/result.*.jsonl` through the driver, copies or removes logs after each kind of
failure, and loads `openshell.example.json`.

### Live smoke (opt-in)

```sh
podman build -t localhost/pedro-openshell-stub:test tests/fixtures/openshell-stub
PEDRO_OPENSHELL_LIVE=1 uv run --extra openshell pytest -q tests/test_openshell_live.py
```

This needs a credential provider named `kei-stub` on the gateway. The stub's `run-task`
answers a fixed contract result with your correlation id and writes
`/sandbox/logs/<id>.jsonl`. It uses no model, no network and no credentials. Its
`policy.json` is a complete policy that lets uid 1000 read `/opt/agent` and write
`/sandbox/logs`. The first run creates sandbox `pedro-live-stub`, and later runs reuse
it. Overrides: `PEDRO_OPENSHELL_ENDPOINT`, `PEDRO_OPENSHELL_MTLS` (directory of the
bundle) and `PEDRO_OPENSHELL_STUB_IMAGE`.

The `openshell` CLI reads its gateways from `$XDG_CONFIG_HOME/openshell`. If
`XDG_CONFIG_HOME` points elsewhere, prefix CLI calls with
`XDG_CONFIG_HOME=$HOME/.config`. `openshell policy get <sandbox> --full -o json` prints
the effective policy in the authored shape. Renaming `filesystem_policy` to `filesystem`
gave the stub's policy file. Other sections were not checked against the protobuf
names, so verify them with `sdk_spec`, which refuses unknown fields.
