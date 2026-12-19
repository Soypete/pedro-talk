# pedro-talk

pedro-talk is a local voice agent for a Mac. You talk, and it answers out loud. It can read a calendar file, tell you how many recent emails you have and where they came from, set reminders, and schedule a daily calendar or email summary. Before it changes anything, it reads the change back and waits for you to say yes. It can also hand work to other agents. Speech runs on your Mac, and the language model runs on a server that you choose.

## Quick start

### Offline quick start

Try it without a microphone, model or account. You need any Mac, git and [uv](https://docs.astral.sh/uv/getting-started/installation/). uv uses Python 3.12, and downloads it if you don't have it. The demo loads no model, so a 16 GB Mac is enough. An Intel Mac [needs Rust](#models) to install it.

```sh
git clone https://github.com/Soypete/pedro-talk.git
cd pedro-talk
uv sync --frozen
uv run --frozen python examples/fixture_demo.py
```

The demo runs the real bridge and worker. Speech, the model and the policy check are scripted, and the calendar and mailbox are made up. It prints one result for each of five requests. This is shortened, and your ids will differ:

```text
AgentResult lines on the result socket:
  seq=1 executed           list_calendar_events 'You have 2 events today: 09:30 Standup, 14:00 Dentist.'
  seq=2 needs_confirmation schedule_workflow    'I can set up a workflow that reads your email summary every day at 15:00. To confirm, run: pedro-worker confirm p-1b6673ef'
  seq=3 denied             read_email_summary   "I'm not allowed to do that, so I did nothing."
  seq=4 invalid_proposal   -                    "I couldn't turn that into a safe request, so I did nothing."
  seq=5 invalid_proposal   -                    "I couldn't turn that into a safe request, so I did nothing."

$ pedro-worker confirm p-1b6673ef
  Saved as wf-1: your email summary every day at 15:00. (exit 0)
```

In order: a read runs, a change waits for a yes, the policy denies email, an unknown tool is refused, and so is a request that claims to be an admin.

To run the tests, which also need no model or microphone: `uv run --frozen pytest -q`. They take about three minutes.

### Talk to it

This is the shortest path to live voice. You need:

| | |
|---|---|
| Mac | Apple silicon, with a microphone. Sit at it: SSH gives no microphone or talk key |
| Programs | [Homebrew](https://brew.sh) and uv. `make lfm` installs llama.cpp |
| Speech model | LFM3-Audio-2B, a 1.6 GB download. It listens and speaks |
| Language model | Qwen 3.8 27B, a 17.7 GB file. It runs on this Mac only with 32 GB or more. Otherwise use [another machine](#models) |

**1. Install and start speech.** Run this in the checkout. `make lfm` ends with a test that prints `LFM3 works.` Skip its hint to run `make config`, which is for the full setup.

```sh
make lfm
make lfm-start
```

**2. Start the language model** in a second terminal, or on [another machine](#models). Any OpenAI-compatible server with tool calls can work, but this is the model that the app was tuned with. This exact command [has not been verified](evals/README.md#qwen-38-27b).

```sh
llama serve -hf unsloth/Qwen3.8-27B-GGUF -hff Qwen3.8-27B-UD-Q4_K_XL.gguf --no-mmproj \
  --alias qwen3.8-27b --jinja -c 16384 --host 127.0.0.1 --port 8081
```

**3. Make your config files** from the samples, outside the checkout. `--check` validates them without touching audio.

```sh
P="$HOME/.pedro-realtime"
cp config.example.json "$P/worker.json"
sed -e 's#config.example.json#worker.json#' \
    -e 's#:8080#:9931#' \
    -e "s#/ABSOLUTE/PATH/TO#$P/models/lfm3-audio-2b-02355c1a#" \
    config.voice.example.json > "$P/voice.json"
uv run --frozen --extra live pedro-voice --config "$P/voice.json" --check
```

If you already had LFM3 in your Hugging Face cache, `make lfm` uses it there. Then put that folder in `voice.json` instead.

**4. Let macOS hear you.** `make key-test` checks the talk key. Allow your terminal app under Input Monitoring, then quit and reopen it. Allow the microphone when macOS asks.

**5. Start the worker and the voice,** each in its own terminal, in the checkout:

```sh
uv run --frozen --extra live pedro-worker --config ~/.pedro-realtime/worker.json
```

```sh
uv run --frozen --extra live pedro-voice --config ~/.pedro-realtime/voice.json
```

**6. Talk.** When `pedro-voice` prints `ready`, hold the right Option key, say **"What is the capital of France?"** and let go. Pedro should answer out loud in a sentence or two. If it says that it ran out of time, the model took over 10 seconds, so ask again.

Now ask "What's on my calendar today?". Pedro should say "I'm not allowed to do that, so I did nothing." That is expected: the calendar, email, reminder and schedule tools run only when a policy allows them. The app has one policy check, [Kei](docs/setup.md#4-kei). Conversation works without it. The sample config also lists two [placeholder agents](#status). If Pedro offers to ask one of them, say no.

### Full setup, with Pi

This adds Kei and [Pi, the assistant](#pi-the-assistant). [docs/setup.md](docs/setup.md) has every step, and what is done by hand. `make pi` needs `kei-lime-pi`, which is [not public yet](#status), so most people can't finish this part today.

```sh
make check      # what is missing; changes nothing
make lfm        # Pedro's ears and voice
make config     # microphone, speaker, addresses
make pi         # Pi's image and sandboxes
make key-test   # allow Input Monitoring
make mic-test   # allow the microphone
```

Then, every time, with headphones on:

```sh
make demo         # made-up mailbox, real web search
make demo-gmail   # your real Gmail, read only; asks first
```

Hold the space bar while you talk. Ctrl-C stops Pedro. `make` alone lists everything.

## Models

Live voice needs two models. Pedro was tuned and tested with these:

| Job | Model | Size | Where it can run |
|---|---|---|---|
| Ears and voice: speech to text, and Pedro's speech | [LFM3-Audio-2B](https://huggingface.co/LiquidAI/LFM3-Audio-2B-GGUF) from Liquid AI, with llama.cpp | 1.6 GB | On the Mac; `make lfm` installs it. Tested on Apple silicon. llama.cpp also runs on Intel Macs, but LFM3 has not been tried there and may be too slow to talk with |
| The brain: decides, and calls tools | [Qwen 3.8 27B](https://huggingface.co/unsloth/Qwen3.8-27B-GGUF), on an OpenAI-compatible server with tool calls (llama.cpp or vLLM) | 17.7 GB | On the Mac only with clearly more free memory than that, so Apple silicon with 32 GB or more (not tried here). Otherwise on another machine |

**On an Intel Mac** (for example a 2019 MacBook Pro), the offline quick start and the tests load no model, so they should work, but nobody has tried them. `uv sync` must build two packages (`sphn` and `cryptography`) from source there, which needs [Rust](https://rustup.rs) and may need OpenSSL. Live voice has not been tried on Intel: Qwen 27B is too big to run there, and LFM3 would run on the CPU, which may be too slow to talk with.

**A remote model** is the way for a 16 GB Mac or an Intel Mac. Run Qwen on a machine with enough memory (a Linux PC with a GPU, or a Mac with 32 GB or more), for example with llama.cpp. Then give it an HTTPS name with [Tailscale](https://tailscale.com), with both machines in one tailnet:

```sh
# on the model machine
llama serve -hf unsloth/Qwen3.8-27B-GGUF -hff Qwen3.8-27B-UD-Q4_K_XL.gguf --no-mmproj \
  --alias qwen3.8-27b --jinja -c 16384 --host 127.0.0.1 --port 8000
tailscale serve --bg 8000      # prints its address: https://NAME.TAILNET.ts.net
```

This command has not been tried as written; the runs here used a llama.cpp server with the same model file. For the [short path](#talk-to-it), put the address in `model.base_url` in `worker.json` and set `model.allow_remote` to `true`. For the [full setup](#full-setup-with-pi), `make config` asks for it. Pedro and Pi can both use `https://NAME.TAILNET.ts.net`, and Pi needs HTTPS, because it runs in a sandbox. If the machine's tailnet address changes, enter the new one the same way.

There is no setting for an API key yet, so hosted model APIs that need one don't work.

[docs/setup.md](docs/setup.md#2-the-model-server) has more, and [evals/README.md](evals/README.md#the-models) lists every model with its license.

## Architecture

```mermaid
flowchart TB
    you(["You: microphone, talk key, speaker"])

    subgraph front["Front end: run one"]
        voice["pedro-voice<br/>push-to-talk loop"]
        client["Audio client<br/>client/moshi_client.py"]
        bridge["pedro-bridge<br/>full-duplex audio"]
    end

    subgraph speech["Speech, on this Mac"]
        stt["llama serve + LFM3<br/>speech to text"]
        tts["llama-tts + LFM3<br/>text to speech"]
        moshi["Moshi server<br/>optional small talk"]
    end

    worker["pedro-worker<br/>tool loop, checks, scheduler"]
    model["Model server<br/>OpenAI-compatible"]
    tools["Built-in tools<br/>calendar, email, reminders, schedules"]
    kei["kei-proxy<br/>optional policy check"]
    agents["Other agents<br/>through herdr"]
    sandbox["Pi, the assistant, optional<br/>in an OpenShell sandbox"]

    you <--> voice
    you <--> client
    client <-->|WebSocket| bridge
    bridge <-->|WebSocket| moshi
    voice -->|HTTP| stt
    voice -->|runs| tts
    bridge -->|HTTP| stt
    bridge -->|runs| tts
    voice <-->|"text, Unix sockets"| worker
    bridge <-->|"text, Unix sockets"| worker
    worker <-->|HTTP| model
    worker -->|Unix socket| kei
    worker -->|"if allowed"| tools
    voice -->|"after your yes"| agents
    bridge -->|"after your yes"| agents
    worker <-->|gateway| sandbox
```

| Part | What it does | Code |
|---|---|---|
| Voice loop | Microphone, talk key, speech in and out, and your yes or no | [`src/pedro_voice`](src/pedro_voice) |
| Bridge and client | The other front end: full-duplex audio, with or without Moshi | [`src/pedro_bridge`](src/pedro_bridge), [`client`](client) |
| Worker | Asks the model, checks every tool call, runs tools and due reminders | [`src/pedro_worker`](src/pedro_worker) |
| Agents | The registry, and the clients for herdr, OpenCode and OpenShell | [`src/pedro_agents`](src/pedro_agents) |
| Pi | The optional assistant: its skill, tools, guard and image | [`agents/assistant`](agents/assistant/README.md) |
| Protocol | The messages and private sockets between the processes | [`src/pedro_protocol`](src/pedro_protocol) |
| Face | An optional window that shows when Pedro talks | [`src/pedro_face`](src/pedro_face) |

### One request, from microphone to answer

You say "Remind me to stretch in five minutes", with `pedro-voice` running and Kei allowing reminders:

1. `pedro-voice` records while you hold the talk key. LFM3 turns the sound into text on your Mac.
2. The text goes to `pedro-worker` over a private Unix socket. Audio never does.
3. The worker sends the text and the list of tools to the model. The model proposes `set_reminder`.
4. The worker checks the tool name and arguments, then asks Kei. A no from either ends the request here.
5. A reminder is a change, so the worker stores it as pending. Pedro reads it back.
6. You hold the talk key and say yes. The change is checked again, Kei is asked again, and the reminder is saved.
7. Pedro says it is saved. When it is due, the worker sends it and Pedro says it.

A question with no tool stops after step 3, and Pedro speaks the model's answer. A read, such as the calendar, needs no yes.

More detail: [docs/architecture.md](docs/architecture.md) has the ports, the config, what data leaves your Mac and what happens on a failure.

## Pi, the assistant

[agents/assistant](agents/assistant/README.md) is Pi: one agent in an OpenShell sandbox that reads email (read only) or searches the web for Pedro, never both in one request. Its tools, guard and tests run without accounts. They need Go, Node and uv:

```sh
cd agents/assistant && make build && make test
```

## Make it yours

`worker.json` and `voice.json` are the files from step 3.

| Change | Where |
|---|---|
| Model | `model.base_url` and `model.model` in `worker.json`. For a server on another machine, also set `model.allow_remote` to `true`. The prompt is in [`src/pedro_worker/model.py`](src/pedro_worker/model.py) |
| Voice | `tts.voice` in `voice.json`: `male` or `female`. For another speech engine, replace `LlamaTts` in [`src/pedro_voice/speech.py`](src/pedro_voice/speech.py) |
| Talk key and devices | `keys.push_to_talk`, `input_device` and `output_device` in `voice.json` |
| Calendar and email | `calendar_ics` (an `.ics` file) and `mail` (read-only IMAP) in `worker.json`. The samples use made-up data |
| Tools | Add the name and arguments in [`src/pedro_worker/catalog.py`](src/pedro_worker/catalog.py) and the action and its read-back in [`src/pedro_worker/handlers.py`](src/pedro_worker/handlers.py). List a tool that changes something in `WRITE_OPERATIONS`, so that it waits for a yes. Then allow it in Kei |
| Other agents | [`agents.json`](agents.json) has two placeholders. Put in your own. `agents.registry_path` in `worker.json` says which file to use. See [what decides a hand-off](docs/delegation-checks.md) |

## More docs

- [Setup](docs/setup.md): the full live setup, with Kei and Gmail
- [Tool loop](docs/tool-loop.md): how the worker runs tools, and its limits
- [Hand-offs](docs/delegation-checks.md): what is checked before another agent gets work
- [Sandboxes](docs/openshell.md): how a request reaches the assistant
- [Face and full duplex](docs/pedro-face.md): the face window, the bridge and Moshi
- [Evals](evals/README.md): how to run them, and the results

## Status

- **Live voice** was tested by the maintainer on a MacBook. The automated tests and the demo use scripted speech and do not cover it. Nobody has followed the live steps on a clean Mac yet.
- **Not public yet:** `kei-lime-pi`, a Haikei Labs package that Pi's image needs. Without it, `make pi` can't build the image, and `make demo` does not run.
- **Not included:** the OpenCode agent image. Its tests that were left out are in [REMOVED_TESTS.md](REMOVED_TESTS.md).
- **Not tested standalone:** some setup scripts come from the tutorial that this was extracted from, and have not been verified here.
- **Kei is optional.** Public kei-proxy 0.20.0 was downloaded without credentials, but has not been tested with this app.
- **The sample agents are placeholders.** They can't do work until you configure your own.

## Project

[MIT license](LICENSE). The vendored Moshi client has its own [MIT notice](client/moshi/LICENSE). See also [contributing](CONTRIBUTING.md), [contributors](CONTRIBUTORS.md), [code of conduct](CODE_OF_CONDUCT.md), [security](SECURITY.md), [agent rules](AGENTS.md) and the [changelog](CHANGELOG.md).
