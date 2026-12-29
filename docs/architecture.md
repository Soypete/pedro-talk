# Architecture

The [README](../README.md#architecture) has the diagram and one request followed from microphone to answer. This page has the detail: processes, connections, config, data and failures.

## Processes

There are two front ends. Run one of them. Both talk to the same worker.

| Process | Start it with | Job |
|---|---|---|
| Voice loop | `pedro-voice --config voice.json` | The simple front end. Owns the microphone, talk key and speaker |
| Bridge | `pedro-bridge --socket ... --voice-config voice.json --stt lfm ...` | The full-duplex front end. Copies the client's audio to speech to text, forwards it to Moshi if Moshi is used, and speaks Pedro's answers |
| Audio client | `client/moshi_client.py` | Owns the microphone for the bridge. It has its own Python environment in `client/` |
| Worker | `pedro-worker --config worker.json` | Calls the model, checks and runs tools, and sends due reminders |
| Speech to text | `make lfm-start` | `llama serve` with LFM3-Audio-2B |
| Text to speech | started by the front end | `llama-tts`, one short process for each phrase. Fixed phrases are made once and kept in memory |
| Model server | you start it | Any server with `/v1/chat/completions` and tool calls |
| kei-proxy | `setup/kei-proxy.sh` | Optional. Answers allow or deny for each tool call |
| Moshi server | you start it | Optional. Small talk in the bridge mode. With `routing.one_voice`, the bridge runs without it |
| Assistant sandbox | the worker, through OpenShell | Optional. Runs [Pi](../agents/assistant/README.md), which handles email and web requests. Its image needs a package that is [not public yet](../README.md#status) |
| Face | `python -m pedro_face --socket ...` | Optional window. It gets a state and a sound level, never audio or text |

**Approved changes run in the front end.** The worker stores a change as pending. After your yes, the front end reads it from the same SQLite file, checks it and asks Kei again, and runs it. `pedro-worker confirm ID --config worker.json` does the same from a terminal. A pending change expires after 120 seconds.

## Ports and sockets

| Connection | Default | Rules in the code |
|---|---|---|
| Front end to worker | Unix socket `~/.pedro-realtime/run/bridge.sock` | Requests, as text |
| Worker to front end | Unix socket `~/.pedro-realtime/run/results.sock` | Answers and reminders, as text |
| Front end to speech to text | `http://127.0.0.1:9931` with `make lfm-start` | Loopback only. The code and samples default to 8080, so set `stt.url` |
| Worker to model server | `http://127.0.0.1:8081` | Another machine needs `model.allow_remote: true` |
| Client to bridge | `127.0.0.1:8997` | The bridge listens on loopback only and refuses a browser's upgrade (a web page sends an `Origin` header). TLS when given a certificate |
| Bridge to Moshi | `wss://localhost:8998` | Loopback only |
| Worker and front end to kei-proxy | Unix socket, `kei.socket_path` | Unset in the samples. `setup/kei-proxy.sh` uses `~/.pedro-realtime/run/kei.sock` |
| Worker to OpenShell | `https://localhost:17670` | HTTPS with client certificates |
| Front end to herdr | the `herdr` command | Local, or another machine with `herdr_machine`, whose results are read over `ssh` |
| Worker to mail | IMAP on port 993 | Only with `mail.live: true`. TLS and read-only |

Pedro's own sockets are `0600` in a `0700` directory that you own, and both ends check that. Each message is one JSON line, defined in [`src/pedro_protocol/events.py`](../src/pedro_protocol/events.py).

## Config

Both files are JSON and refuse unknown keys. Neither has a field for a password or token.

| File | Has | Defined in |
|---|---|---|
| `worker.json` | Sockets, storage, model, routing, identity, Kei, calendar, mail, agents or assistant | [`src/pedro_worker/config.py`](../src/pedro_worker/config.py) |
| `voice.json` | The path of `worker.json`, speech, voice, keys, devices, timing | [`src/pedro_voice/config.py`](../src/pedro_voice/config.py) |
| `agents.json` | Other agents, what each can be asked to do, and whether it needs a yes | [`src/pedro_agents/registry.py`](../src/pedro_agents/registry.py) |

Secrets come from the environment: `KEI_RUNTIME_TOKEN` for Kei, `PEDRO_IMAP_PASSWORD` for mail and `PEDRO_AGENT_PASSWORD` for the OpenCode backend.

Which sample to start from:

| Sample | Use it for |
|---|---|
| `config.example.json` and `config.voice.example.json` | `pedro-voice` with Qwen and the placeholder agents in `agents.json`. The README uses these |
| The other `config.voice.*.example.json`, each with the worker sample that it names | `pedro-voice` without agents, with Qwen or GLM |
| `config.moshi*.example.json` | The bridge with Moshi. `-pi` adds the assistant |
| `config.one-voice*.example.json` | The bridge without Moshi. `-pi` adds the assistant |

`pedro-voice` refuses the Moshi and one-voice samples, because they turn on `routing.send_or_drop`, which is for the bridge.

Relative paths in `worker.json`, such as `fixtures/calendar.ics`, are read from the folder where you start the process. Start it in the checkout, or write full paths.

## Tools and approval

| Tool | Changes something | Asks Kei | Needs your yes |
|---|---|---|---|
| `list_calendar_events` | no | yes | no |
| `read_email_summary` | no | yes | no |
| `list_workflows` | no | yes | no |
| `set_reminder` | yes | yes, twice | yes |
| `schedule_workflow` | yes | yes, twice, and again at each run | yes |
| `cancel_workflow` | yes | yes, twice | yes |
| `delegate_task` | hands work to another agent | no | yes, unless the agent has `confirm: false` |

- **Without Kei, every tool that asks it is denied.** There is no setting to allow them without a policy check. Answers without a tool still work, and so does `delegate_task`.
- **A yes counts only with the talk key held,** after the change was read out and before the window closes, 10 seconds by default. A yes from a TV or another person in the room does nothing.
- **`delegate_task`** is offered only when `agents.registry_path` is set. It can't follow a tool result in the same request, so text in your data can't start an agent.
- **The assistant** can propose a change, which is held for your yes like any other. A draft that you ask it for is saved as a local file without a yes.

The limits and the order of the checks are in [tool-loop.md](tool-loop.md) and [delegation-checks.md](delegation-checks.md).

## Data

### Stays on your Mac

| Data | Where |
|---|---|
| Your voice | Sent only to local processes. The app saves no recordings |
| Speech that Pedro makes | A private temporary folder, deleted after each phrase |
| Reminders, schedules and pending changes | `state_db`, a `0600` SQLite file. Reminder text stays there after it was said |
| Audit log | `audit_log`. Tool names, decisions, times and digests, without your words or the tool arguments |
| Conversation log | Off by default. `debug.conversation_log: true` writes everything that was said to `transcript_log`, for 14 days |

### Can leave your Mac

| Data | Goes to | When |
|---|---|---|
| What you said, as text, and tool results | The model server | For each request. It stays on your Mac if the server does. `pedro-voice` refuses a public model address; the worker and bridge do not check that |
| Tool name, a digest of its arguments, and the configured identity | kei-proxy, on this Mac | When Kei is configured. What kei-proxy sends on is up to kei-proxy |
| Your request | The agent you approved | After your yes. The agent may run on another machine and use its own model |
| Email and web requests, with recent context for email | The assistant's sandbox | Only when an assistant is configured. The sandbox is on your Mac, but its model, Gmail and web search are not |
| A login and header requests | Your mail server | Only with `mail.live: true` |

Pedro's own email tool reads only the `From` and `Date` headers. It reports a count and sender domains, never a subject or a message.

Setup downloads programs and models from Homebrew, PyPI and Hugging Face.

## When something fails

The rule is to do nothing and say so.

| Failure | What happens |
|---|---|
| The worker is not running | "I can't take requests right now, so I did nothing." |
| The model server can't be reached or returns an error | "I couldn't get an answer, so I did nothing." No other model is tried |
| A request takes over 10 seconds or 4 model steps | Pedro says that time or steps ran out, with what was already read |
| Speech to text is down | The phrase is dropped and logged. Pedro says nothing |
| `llama-tts` is missing or broken | `pedro-voice` does not start |
| Kei is set up but down at the start | The worker does not start |
| Kei goes down later, or says no | The tool is denied: "I'm not allowed to do that, so I did nothing." |
| The model asks for an unknown tool or sends bad arguments | It may be asked again. If not fixed, nothing runs |
| No clear yes in time | "I didn't hear a yes in time, so nothing was changed." |
| The front end is closed when a reminder is due | The reminder is kept and said when a front end connects |
| The worker was off when a daily schedule was due | That run happens later the same day, or not at all |

These texts are for `pedro-voice`. The bridge words some of them differently ([pedro-face.md](pedro-face.md)).
