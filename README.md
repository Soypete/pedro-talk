# pedro-talk

A local voice app and an offline fixture, extracted from the maintainer's agent tutorials, a private repository.

## Offline quick start

On any Mac, install Python 3.12 and [uv](https://docs.astral.sh/uv/getting-started/installation/), then run in the checkout:

```sh
uv sync --frozen
uv run --frozen python examples/fixture_demo.py
uv run --frozen pytest -q
```

It loads no model, so a 16 GB Mac or an Intel Mac is enough.

The locked packages are downloaded from public PyPI. The fixture uses synthetic calendar and mailbox data with scripted speech, model and policy components. It needs no private repository, account, microphone, model server or container. It exercises the bridge and worker locally, but does not demonstrate live audio or a real model. The tests use local sockets and may require permission to bind them.

Live voice has been tested by the maintainer on a MacBook; the automated tests and the offline demo use scripted speech and do not cover it. Live voice needs the optional `live` Python dependencies, a microphone, speech models and a compatible local model server. The sample agent registry is a placeholder and cannot dispatch real agents without configuration. Kei authorization is optional. Public kei-proxy 0.20.0 was downloaded without credentials, but has not been tested with this app.

## Live setup

[docs/setup.md](docs/setup.md) sets up live voice on a Mac, step by step. [evals/README.md](evals/README.md) runs the evals and shows their results.

## How it works

- [The bounded tool loop](docs/tool-loop.md): how the worker runs tools for one request, and its limits.
- [What decides a hand-off](docs/delegation-checks.md): the checks between a request and another agent.
- [OpenShell sandboxes](docs/openshell.md): how a request reaches the assistant's sandbox.
- [Pedro's face](docs/pedro-face.md): the face window, and running Pedro by hand.

## Models

Live voice needs two models. Pedro was tuned and tested with these:

| Job | Model | Size | Where it can run |
|---|---|---|---|
| Ears and voice: speech to text, and Pedro's speech | [LFM3-Audio-2B](https://huggingface.co/LiquidAI/LFM3-Audio-2B-GGUF) from Liquid AI, with llama.cpp | 1.6 GB | On the Mac; `make lfm` installs it. Tested on Apple silicon. llama.cpp also runs on Intel Macs, but LFM3 has not been tried there and may be too slow to talk with |
| The brain: decides, and calls tools | [Qwen 3.8 27B](https://huggingface.co/unsloth/Qwen3.8-27B-GGUF), on an OpenAI-compatible server with tool calls (llama.cpp or vLLM) | 17.7 GB | On the Mac only with clearly more free memory than that, so Apple silicon with 32 GB or more (not tried here). Otherwise on another machine |

**On an Intel Mac** (for example a 2019 MacBook Pro), the offline quick start and the tests work, since they load no model. Live voice has not been tried on Intel: Qwen 27B is too big to run there, and LFM3 would run on the CPU, which may be too slow to talk with.

**A remote model** is the way for a 16 GB Mac or an Intel Mac. Run Qwen on a machine with enough memory (a Linux PC with a GPU, or a Mac with 32 GB or more), for example with llama.cpp. Then give it an HTTPS name with [Tailscale](https://tailscale.com), with both machines in one tailnet:

```sh
# on the model machine
llama serve -hf unsloth/Qwen3.8-27B-GGUF -hff Qwen3.8-27B-UD-Q4_K_XL.gguf --no-mmproj \
  --alias qwen3.8-27b --jinja -c 16384 --host 127.0.0.1 --port 8000
tailscale serve --bg 8000      # prints its address: https://NAME.TAILNET.ts.net
```

This command has not been tried as written; the runs here used a llama.cpp server with the same model file. `make config` asks for the address. Pedro and Pi can both use `https://NAME.TAILNET.ts.net`, and Pi needs HTTPS, because it runs in a sandbox. If the machine's tailnet address changes, run `make config` again.

There is no setting for an API key yet, so hosted model APIs that need one don't work.

[docs/setup.md](docs/setup.md#2-the-model-server) has more, and [evals/README.md](evals/README.md#the-models) lists every model with its license.

## Quick run

Live voice, on a Mac with Apple silicon. [docs/setup.md](docs/setup.md) has every step, and what is done by hand.

```sh
make check      # what is missing; changes nothing
make lfm        # Pedro's ears and voice
make config     # microphone, speaker, addresses
make pi         # Pi's image and sandboxes (needs kei-lime-pi, not public yet)
make key-test   # allow Input Monitoring
make mic-test   # allow the microphone
```

Every time, with headphones on:

```sh
make demo         # made-up mailbox, real web search
make demo-gmail   # your real Gmail, read only; asks first
```

Hold the space bar while you talk. Ctrl-C stops Pedro. `make` alone lists everything.

## Pi, the assistant

[agents/assistant](agents/assistant/README.md) is Pi: one agent in an OpenShell sandbox that reads email (read only) or searches the web for Pedro, never both in one request. Its tools, guard and tests run without accounts:

```sh
cd agents/assistant && make build && make test
```

Its image also needs `kei-lime-pi`, a Haikei Labs package that is not public yet.

## Not included yet

`kei-lime-pi` (see above), and the OpenCode agent image; its excluded tests are listed in [REMOVED_TESTS.md](REMOVED_TESTS.md).

## Project

License: [MIT](LICENSE). The vendored Moshi client retains its own [MIT notice](client/moshi/LICENSE). See [contributing](CONTRIBUTING.md), [contributors](CONTRIBUTORS.md), [code of conduct](CODE_OF_CONDUCT.md), [security](SECURITY.md), [agent rules](AGENTS.md), and [changelog](CHANGELOG.md).
