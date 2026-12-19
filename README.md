# pedro-talk

A local voice app and an offline fixture, extracted from the maintainer's agent tutorials, a private repository.

## Offline quick start

On an Apple silicon Mac, install Python 3.12 and [uv](https://docs.astral.sh/uv/getting-started/installation/), then run in the checkout:

```sh
uv sync --frozen
uv run --frozen python examples/fixture_demo.py
uv run --frozen pytest -q
```

The locked packages are downloaded from public PyPI. The fixture uses synthetic calendar and mailbox data with scripted speech, model and policy components. It needs no private repository, account, microphone, model server or container. It exercises the bridge and worker locally, but does not demonstrate live audio or a real model. The tests use local sockets and may require permission to bind them.

Live voice has been tested by the maintainer on a MacBook; the automated tests and the offline demo use scripted speech and do not cover it. Live voice needs the optional `live` Python dependencies, a microphone, speech models and a compatible local model server. The sample agent registry is a placeholder and cannot dispatch real agents without configuration. Kei authorization is optional. Public kei-proxy 0.20.0 was downloaded without credentials, but has not been tested with this app.

## Live setup

[docs/setup.md](docs/setup.md) sets up live voice on a Mac, step by step. [evals/README.md](evals/README.md) runs the evals and shows their results.

## How it works

- [The bounded tool loop](docs/tool-loop.md): how the worker runs tools for one request, and its limits.
- [What decides a hand-off](docs/delegation-checks.md): the checks between a request and another agent.
- [OpenShell sandboxes](docs/openshell.md): how a request reaches the assistant's sandbox.
- [Pedro's face](docs/pedro-face.md): the face window, and running Pedro by hand.

## Not included yet

The Pi assistant project, its sandbox image and its image build are not included. The fixture does not start them. The excluded image tests are listed in [REMOVED_TESTS.md](REMOVED_TESTS.md). Setup scripts inherited from the tutorial include integration-oriented commands that have not been verified for this standalone release.

## Project

License: [MIT](LICENSE). The vendored Moshi client retains its own [MIT notice](client/moshi/LICENSE). See [contributing](CONTRIBUTING.md), [contributors](CONTRIBUTORS.md), [code of conduct](CODE_OF_CONDUCT.md), [security](SECURITY.md), [agent rules](AGENTS.md), and [changelog](CHANGELOG.md).
