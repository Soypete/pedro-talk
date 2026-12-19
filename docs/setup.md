# Set up and run Pedro

Follow the steps in order. `make check` shows what is still missing at any time and changes nothing. Every `make` target can be run twice. Run them in the checkout.

**Pi's image needs `kei-lime-pi`,** a Haikei Labs package that is not public yet. Without it, `make pi` can't build the image and `make demo` does not run. The [offline fixture](../README.md#offline-quick-start) and the assistant's own tests run without it.

**Where it runs.** On Macs with Apple silicon. Linux and Windows are not supported. The talk key uses macOS's Input Monitoring and window list, the microphone and key checks ask macOS for its permissions, and the scripts use Homebrew and macOS's own tools. Audio (PortAudio) and the face window (Tk) exist on other systems too, but we have tried them only on macOS.

**What has been tried.** On one Mac that already had the programs, `make check`, `make lfm` (with a full download) and `make lfm-start` ran for real. No one has followed this page on an empty Mac or with an empty Kei account yet. The Kei commands and their options were checked against the help of `kei` 0.10.3.

## What you need

| | |
|---|---|
| A Mac with Apple silicon | about 20 GB of free disk. Sit at it: a terminal over SSH gets no microphone and no talk key |
| A model server | see [The model server](#2-the-model-server) |
| A Kei account | as an owner or admin of the organization |
| A Brave Search API key | for web search |
| Gmail | only for `make demo-gmail`. Without it, Pedro uses a made-up mailbox |
| `kei-lime-pi` | not public yet. Without it you cannot build Pi's image, and `make demo` does not run |

## 1. Programs

By hand:

```bash
# Homebrew first: https://brew.sh
brew install uv go podman
podman machine init && podman machine start
curl -fsSL https://haikeilabs.com/install.sh | sh -s -- -d "$HOME/.local/bin"   # kei and kei-proxy
brew install nvidia/openshell/openshell && brew services start openshell
XDG_CONFIG_HOME=~/.config openshell gateway add https://localhost:17670 --local --name openshell
```

`~/.local/bin` must be in your `PATH`. You need `kei` 0.8.0 and `kei-proxy` 0.17.0, or newer. OpenShell must be exactly 0.1.12, because the Python package is pinned to it. Then run:

```bash
make check
```

It prints one line for each thing: `ok`, `FIX` with the command that fixes it, or `look`. The models, settings, credential and sandboxes are still `FIX` now.

## 2. The model server

Pedro and Pi each need an OpenAI-compatible server (`/v1/chat/completions` with tool calls) that has the model `qwen3.8-27b`. It can be the same server for both, at an address you enter in step 5. llama.cpp and vLLM are such servers. Another model may work, but Pedro was tuned and tested with this one.

| | Pedro | Pi |
|---|---|---|
| Runs | on the Mac | in a sandbox on the Mac |
| Address | `http://HOST:PORT` or `https://HOST`, without `/v1` | `https://HOST/v1`, port 443, with a certificate that a fresh Linux trusts |
| `localhost` | works | does not work: in the sandbox, that is the sandbox |
| API key | not supported | not supported in the sandbox |

- **A server on another machine.** Both must reach it. Pi needs HTTPS and the server's IPv4 address, because its sandbox allows only that one. Tailscale is one way: `tailscale serve` on the model machine gives it an HTTPS name in your tailnet. A reverse proxy with a real certificate is another.
- **A model on this Mac.** It needs clearly more free memory than the file's 17.7 GB. [evals/README.md](../evals/README.md) has a start command, which is not verified. Pedro then uses `http://127.0.0.1:8081`. Pi still needs an HTTPS name that leads to this Mac and is not `localhost`. We have not tried that.
- **A second model for Pi** is optional. `make pi-model` switches between the two. The scripts call them `qwen` and `glm`.

## 3. LFM3, Pedro's ears and voice

```bash
make lfm
```

It installs llama.cpp, downloads three files (1.6 GB) and checks their checksums. Then LFM3 says a sentence into a file and listens to it. It ends with `LFM3 works.`

Pedro was tested with llama.cpp 0.8.0 (build 11960). Homebrew now installs 1.1.0, which we have **not** tested. If the test fails, don't go on with that version.

## 4. Kei

By hand. Kei decides what Pedro and Pi may do. If you already run Pedro on another machine, read [that section](#you-already-run-it-on-another-machine) instead.

Make two agents in the Kei console (Agents, New agent), one for Pedro and one for Pi, and note their ids. `kei` has no command for this. Then:

```bash
kei login
export WS="YOUR WORKSPACE"
```

**Pedro** acts as himself, through a service principal. These are his group and rules:

```bash
kei service-principals create --name sp-pedro-voice
kei groups create --name agents-pedro-voice --workspace "$WS"
kei groups members add agents-pedro-voice --service-principal sp-pedro-voice --workspace "$WS"
for tool in set_reminder schedule_workflow cancel_workflow list_workflows list_calendar_events read_email_summary; do
  kei policy create --workspace "$WS" --group agents-pedro-voice --allow "tool:$tool" --no-connector
done
```

His installation on this Mac, and its credential:

```bash
kei bot init --platform cli --name "pedro-voice (THIS MAC)" --agent PEDRO_AGENT_ID --workspace "$WS"   # prints the installation id
kei service-principals bind sp-pedro-voice --installation PEDRO_INSTALLATION_ID --agent PEDRO_AGENT_ID --workspace "$WS"
mkdir -p ~/.pedro-realtime/kei/agents && chmod 700 ~/.pedro-realtime ~/.pedro-realtime/kei ~/.pedro-realtime/kei/agents
(umask 077; kei bot credential --installation PEDRO_INSTALLATION_ID --workspace "$WS" > ~/.pedro-realtime/kei/agents/pedro-voice.credential)
```

**Pi** acts as you. Its group has you as a member. The group's name is in Pi's image (`agent.json`), so keep it:

```bash
kei groups create --name soypete-assistant --workspace "$WS"
kei groups members add soypete-assistant YOUR_KEI_USER --workspace "$WS"
```

Make its rules with the commands in [the assistant's README, step 1](../agents/assistant/README.md#set-it-up). Leave out the one for `tool:inbox.gmail_read` if you don't use Gmail. Then its installation and credential:

```bash
kei bot init --platform cli --name "assistant (THIS MAC)" --agent PI_AGENT_ID --workspace "$WS"
(umask 077; kei bot credential --installation PI_INSTALLATION_ID --workspace "$WS" > ~/pi.credential)
```

Kei prints a credential once. `kei bot credential --rotate` makes a new one and stops the old one at once.

**Pi's model** comes from a model profile in Kei, with the address from step 2:

```bash
kei model-profiles create --workspace "$WS" --agent PI_AGENT_ID --display-name "qwen" \
  --endpoint https://HOST/v1 --default-model qwen3.8-27b --auth-type none
kei model-profiles set-agent-default "qwen" --workspace "$WS" --agent PI_AGENT_ID
```

For a second model, run the first command again with its name and address.

**Gmail** (only for `make demo-gmail`). Kei keeps your Google login; a credential store is not needed for this. Then:

```bash
kei connectors create --provider gmail --account-model per_user --name gmail --allow-group autogroup:admin \
  --capabilities gmail.messages.list,gmail.messages.get --workspace "$WS"
kei connectors connect gmail --workspace "$WS"                 # prints a Google link: open it and approve
kei bot connections enable --installation PI_INSTALLATION_ID   # Pi may use your connected accounts
```

Run `kei connectors connect` in a normal terminal. It prints a Google link and waits, printing `Status: reconnect_required`, until you open the link in your browser and approve. Then it prints `Status: connected`.

Run `kei bot connections enable` in a normal terminal too, and again after each rotation of Pi's credential.

When the Google login expires, Pi says it can't read your email, and Kei's reason is `credential_reconnect_required`. Run `kei connectors connect` again.

## 5. Settings

```bash
make config
```

It asks for the model servers, the Kei names and ids, the microphone and the speaker, and saves them in `~/.pedro-realtime/setup.json`. [settings.example.json](../setup/settings.example.json) shows all of them. None is a secret.

## 6. Pi

Pi's image is built from [agents/assistant](../agents/assistant/README.md) and two checkouts in `~/code/haikei`: [kei-connector-runtime](https://github.com/HaikeiLabs/kei-connector-runtime) (for kei-proxy 0.16.1) and `kei-lime-pi` (not public yet). If yours are elsewhere, set `KEI_CONNECTOR_RUNTIME` and `KEI_LIME_PI` to their folders. Its kei-proxy must be 0.16.1 or newer: 0.16.0 can't read Gmail (it looks up your Google login under the wrong name and says `credential_not_connected`).

```bash
make pi
```

The first run builds the image, prints the commands for two providers and stops. Run those commands yourself. They give OpenShell Pi's Kei credential and the Brave key. You already have `~/pi.credential` from step 4, so skip the printed `kei bot credential` line. Then run `make pi` again, and it makes the sandboxes.

## 7. Run it

```bash
make key-test     # allow Input Monitoring for your terminal app, then quit and reopen it
make mic-test     # allow the microphone
make check        # should end with: Everything is here.
make demo
```

Put on headphones. Hold the space bar while you talk.

| Say | What should happen |
|---|---|
| "Hi Pedro, how are you?" | He answers at once |
| "What's the weather in Denver?" | "Let me look that up." Then the answer, when Pi has searched |
| "Check my email." | "Let me look at your email." Then a short summary |
| "Remind me to stretch in five minutes." | He reads it back. **Hold the space bar and say yes.** Without the key, a yes does not count |

`make demo-gmail` does the same with your real Gmail, read only. `make audio` chooses another microphone or speaker and tests for echo.

## When something stops working

- **"Our agent is down."** Pedro's model didn't answer in time; often it is busy. Ask again.
- **`make check` says the OpenShell gateway does not answer.** Start it: `brew services start openshell`. Check that the Podman machine runs: `podman machine list`.
- **Pi's model does not answer after a network change** (for example, another tailnet): the model server's name or IP changed. Run `make config` and enter the new address; it looks up the IP again. Then `make pi` says `sandbox_config_changed`: delete the two sandboxes it names and run `make pi` again.

## You already run it on another machine

**Give each machine its own two installations and credentials. Don't copy a credential.** Then you can turn off one machine without the other, and the audit log shows which one made a call.

The agents, groups, rules, model profiles and the Gmail connector stay the same. In step 4, do only these:

1. `kei login`. Then `kei bot list` shows your installations, and `kei bot agents list --installation ID` shows the agent id of each. Use the same two agents.
2. For Pedro: `kei bot init`, `kei service-principals bind` and `kei bot credential`.
3. For Pi: `kei bot init`, `kei bot credential` and, for Gmail, `kei bot connections enable`.

In step 5, you can copy `setup.json` from the other machine first and choose only the microphone and speaker.

Both machines can run at once:

- **Pi's model is shared.** It belongs to the Kei agent, so `make pi-model` changes it for both.
- **Reminders and schedules are not shared.** Only the machine where you made one says it. A daily email summary that you set on both is read twice.
- **A shared model server** answers both, so one may wait for the other.

To retire a machine, run `kei bot delete INSTALLATION_ID --yes` for its two installations.
