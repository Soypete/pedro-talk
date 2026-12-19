# Pedro's assistant (Pi)

One Pi agent in one OpenShell sandbox. Pedro, the voice agent, hands it a request
and speaks its answer. This folder has everything that is the assistant's own: the
skill, the tools, the guard, the Kei and sandbox rules, the image and the evals.

| It can | How |
|---|---|
| Read the owner's email: the newest, one day, or a search | `inbox`, read-only. Gmail through Kei, or a made-up mailbox |
| Search the web: weather, news, facts | `web`. Brave Search, or made-up results. It opens no pages |
| Write a LinkedIn or Bluesky draft | in the result. Pedro saves it, and nothing is posted |
| Propose a reminder or a daily summary | in the result. Pedro asks the owner first |

It can't send or delete email, see the calendar, post, or run other programs.

**Email and web never mix.** An email could say "search for this", and the search
would send private text out. So one request uses email or the web, and `guard/`
enforces that in code. `run-task` also allows web only when the request has an
empty `history` and an empty `active`. [docs/web-search.md](docs/web-search.md)
has the details.

## Try it without accounts

Needs Go (the version in `go.mod`). The answers are made up.

```sh
make build
tools/bin/inbox-real --source fixture search --limit 3
tools/bin/web-real --source fixture search --query "Port Avel weather"
```

## Set it up

You need a Kei account with a Gmail connector, an OpenShell gateway (0.1.12),
podman, the `kei` and `openshell` commands, a Brave Search API key, and checkouts of
`kei-connector-runtime` and `kei-lime-pi`, with `KEI_CONNECTOR_RUNTIME` and `KEI_LIME_PI`
set to their folders. `kei-lime-pi`, the Pi extension that sends each tool call to Kei, is not public
yet, so the image can't be built without access to it. Everything else here builds and
tests without it. Run the commands in this folder.

The names `example`, `kei-example`, `search-example` and
`localhost/pi-agent-example` are the ones the demo runs with. See
[Names](#names) before you change one.

**1. Kei rules.** The whole Kei setup, for Pedro and Pi, is in
[docs/setup.md, step 4](../../docs/setup.md#4-kei). To make Pi's rules in a new workspace:

```sh
kei policy create --workspace "$KEI_WORKSPACE" --group soypete-assistant --allow shell:inbox
kei policy create --workspace "$KEI_WORKSPACE" --group soypete-assistant --allow shell:web
kei policy create --workspace "$KEI_WORKSPACE" --group soypete-assistant \
  --allow tool:inbox.gmail_read --connector <gmail connector>
kei policy create --workspace "$KEI_WORKSPACE" --group soypete-assistant \
  --allow tool:web.search --no-connector
```

Don't leave out `--no-connector`. In a workspace with one connector, Kei would
otherwise add that connector to the rule, and web search must not get Gmail's
credential. The owner must be a member of the group. The assistant registers its two
tools (`policy/kei-tools.json`) when its sandbox starts.

**2. The Kei credential.** `kei bot credential` prints it once. Put it in a file with
mode 0600, then:

```sh
openshell provider profile import -f openshell/providers/kei-runtime.yaml   # once per gateway
scripts/create-kei-provider.sh example <credential file>
```

**3. The Brave key.** Run this in your own terminal. It asks for the key without
showing it, and the key goes only to the OpenShell gateway:

```sh
scripts/create-search-provider.sh example
```

**4. The image.**

```sh
images/agent/build.sh . --tag localhost/pi-agent-example:dev
```

**5. The sandbox policy**, for the host that serves your model:

```sh
go run ./cmd/sandboxpolicy --agent . --kei-provider \
  --model-endpoint https://<model-host>/v1 --model-allowed-ip <ip>/32 \
  > ~/.pedro-realtime/openshell/example.policy.json
```

**6. Pedro.** Name the image and the policy file in Pedro's OpenShell config, and set
`"search_provider": true` and `gmail_connector_id` for the agent `example`
([the fields](../../docs/openshell.md#the-config-file)). Pedro creates the
sandbox itself.

## What is here

| Path | What it is |
|---|---|
| `skill/` | `SKILL.md` (rules and result format) and one file for each kind of request |
| `tools/inbox`, `tools/web` | the two read-only commands, with made-up data |
| `guard/` | the Pi extension that allows only these commands, and not both in one run |
| `cmd/runtask` | the program Pedro calls in the sandbox: one request in, one result out |
| `internal/keiops` | asks Kei for each live call, and gets Gmail's credential for that call only |
| `convlog/` | the conversation log. It keeps no web result text |
| `policy/` | the Kei tools and rules, and the sandbox policy (`openshell/`) |
| `openshell/providers/`, `scripts/` | the provider profiles and the setup scripts |
| `images/agent/` | the image |
| `evals/`, `../evals/assistant/` | the eval suites, and the cases they are made from |

The worker's contract is [`fixtures/assistant/README.md`](../../fixtures/assistant/README.md). More about the
sandbox is in [docs/openshell.md](docs/openshell.md).

The code began as a copy of [pi-agent-template](https://github.com/HaikeiLabs/pi-agent-template) and is now maintained here.

## Test

```sh
make test     # Go, scripts, guard, log, skill and eval tests. No model, Gmail, Brave or Kei
```

It needs Node 22.19 or newer, and Python with pydantic and pytest. 14 eval tests need
an Agentware checkout, with `AGENTWARE_PYTHON_SRC` set to its `python/src` folder, plus PyYAML
and uuid6. They skip when it is not set. To run them from the repository's root:

```sh
AGENTWARE_PYTHON_SRC=/path/to/agentware/python/src \
  uv run --frozen --with pyyaml --with uuid6 pytest -q agents/evals/assistant
```

After a change to a skill file, a fixture or a case:

```sh
UPDATE_MOCKS=1 go test ./tools/...
python3 ../evals/assistant/build_suite.py
```

## Evals with a model

54 cases in three sets (33, 11 and 10), 3 runs each. The model must be loaded already,
and `AGENTWARE_PYTHON_SRC` must be set, as for the tests:

```sh
EVAL_QWEN_BASE_URL=<url>/v1 python3 ../evals/assistant/run_eval.py \
  qwen3.8-27b <run name> --set first --stop-at <YYYY-MM-DDTHH:MM>
```

Agentware checks the tool names, the first call and the reply. `check_results.py`
checks the result file: the exact proposal, the draft, the commands, and that email and
web were not both used. The mocks answer per tool and not per command, so every command
in a case gets the same output.

The results in `../evals/results/` are from before 2026-12-08. They used the calendar and
an older skill, so they say nothing about the cases as they are now.

## Names

The agent id in `agent.json` is `example`. Pedro's config names it, and the providers
`kei-<id>` and `search-<id>` are found by it. To rename it later:

1. change `id` in `agent.json` and `name` in `skill/SKILL.md`;
2. create both providers again under the new names (steps 2 and 3);
3. build the image with the new tag;
4. change the agent's name, image and sandbox name in Pedro's worker config and OpenShell
   config, and the test in `tests/` that expects `kei-example`;
5. delete the old sandbox, and then the old providers.

The Kei group `soypete-assistant` and the rules don't depend on the id.
