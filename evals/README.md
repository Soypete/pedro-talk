# Pedro's evals: get the models, run them, read the results

These tests use real models, so you run them by hand, on a Mac with Apple silicon.

**They are not in CI, on purpose.** They need about 28 GB of models, a GPU and macOS `say`, they
take minutes, and a model can answer differently each time. CI would be slow, or would fail for
reasons that are not in the change. The code of the evals has offline tests (`uv run pytest`),
which call no model. Run the evals after a change to a model, a prompt, a tool or the voice path.

**No chat log goes into git, not even from an eval.** Runs write transcripts, model text and
audio to `evals/raw/` (git-ignored, owner-only files). Only scores and summaries go to
`evals/results/`.

## The models

| | What it does here | Get it from | Size | Licence on its page |
|---|---|---|---:|---|
| LFM3-Audio-2B | speech to text, and Pedro's voice | [`LiquidAI/LFM3-Audio-2B-GGUF`](https://huggingface.co/LiquidAI/LFM3-Audio-2B-GGUF) | 1.1 GB + 0.3 GB | LFM Open License v1.0 |
| Qwen 3.8 27B | the brain: decides, and calls tools | [`unsloth/Qwen3.8-27B-GGUF`](https://huggingface.co/unsloth/Qwen3.8-27B-GGUF) | 17.7 GB | Apache 2.0 |
| Moshi (moshiko, q8) | listens and chats all the time | [`kyutai/moshiko-candle-q8`](https://huggingface.co/kyutai/moshiko-candle-q8) | 8.2 GB + 0.4 GB | CC BY 4.0 |
| macOS `say` | makes the test speech, to a file | part of macOS | - | - |

Checked on 2026-12-06 against the model pages, the running servers and this repo, except where
a line says **not verified**.

```bash
brew install llama.cpp uv jq      # llama.cpp 0.8.0 (build 11960) or newer, for LFM3-Audio
uv sync --frozen   # in the checkout
```

### LFM3-Audio

```bash
# Speech to text: port 9932 for evals. 9931 is the live Pedro's; leave it alone.
llama serve -hf LiquidAI/LFM3-Audio-2B-GGUF:Q4_K_M --temp 0 -c 8192 \
  --host 127.0.0.1 --port 9932 --alias lfm3-audio-2b
curl -s http://127.0.0.1:9932/v1/models | jq -r '.data[].id'      # up: lfm3-audio-2b
```

The first start downloads the model. Pedro's voice is `llama-tts`, from the same package. It is
not a server: it runs once per sentence and needs two files.

```bash
uvx hf download LiquidAI/LFM3-Audio-2B-GGUF \
  LFM3-Audio-2B-Q4_K_M.gguf mmproj-LFM3-Audio-2B-Q8_0.gguf       # prints their folder
```

### Qwen 3.8 27B

On this Mac, or on a GPU machine of yours. It needs clearly more free memory than the file's 17.7 GB.

```bash
llama serve -hf unsloth/Qwen3.8-27B-GGUF -hff Qwen3.8-27B-UD-Q4_K_XL.gguf --no-mmproj \
  --alias qwen3.8-27b --jinja -c 16384 --host 127.0.0.1 --port 8081
curl -s http://127.0.0.1:8081/v1/models | jq -r '.data[] | "\(.id) \(.status.value // "loaded")"'
# up: qwen3.8-27b loaded
```

This start command is **not verified**: the runs here used a llama.cpp server with several
models on another machine (`http://<gpu-host>:8000`). That server has the same file
(`Qwen3.8-27B-UD-Q4_K_XL.gguf`), with a context of 262144, 4 parallel slots and a `q8_0` KV
cache, as its own `/v1/models` says. Such a server loads a model when asked and drops
another one, so check that it lists Qwen as `loaded` before a run.

### Moshi

Built from source once, with Rust and CMake, from [Kyutai's Moshi](https://github.com/kyutai-labs/moshi)
at `e6a55d2`, with a local config on `127.0.0.1:8998` and a certificate. Then:

```bash
cd <moshi checkout>/rust
CMAKE_POLICY_VERSION_MINIMUM=3.5 cargo build --features metal --bin moshi-backend -r
./target/release/moshi-backend --config ~/.pedro-realtime/moshi/config-q8.local.json standalone
curl -sk -o /dev/null -w '%{http_code}\n' https://localhost:8998/   # up: 200
```

The first start downloads the model (19 minutes on the reference Mac). It serves one
conversation at a time, so stop a live Pedro first.

### `say`

The evals use the voices Samantha, Daniel, Karen and Rishi, and always write to a file.

```bash
say -v '?' | grep -E '^(Samantha|Daniel|Karen|Rishi) '   # four lines; else add them in System Settings
```

## The evals

Every command starts in the checkout. All of them wait while a live Pedro is running on
this Mac, except routing without `PEDRO_ROUTING=worker`.

| Eval | What it measures | Models | Time |
|---|---|---|---|
| routing | text in: the right tool, the right agent, or no tool | LFM3 | about 30 s |
| voice | the same from speech: `say`, speech to text, then the decision, typed against spoken | LFM3, and Qwen if it is the brain | about 10 min with LFM3, 20 with Qwen |
| **[end to end](e2e.md)** | the whole voice path, speech in to speech out, and the time it takes | Moshi, LFM3 and Qwen | about 10 min |
| [to Pi](to_pi/README.md) | text in: does email go to Pi, and nothing else? Pi is a fake | Qwen | not measured yet |
| [to the web](to_web/README.md) | text in: does Pi look up what is current, and nothing else? Pi is a fake | Qwen | [PASS](results/2026-12-08-to-web/SUMMARY.md) |
| gate | is this speech a request for Pedro (SEND) or not (DROP)? | LFM3 or Qwen | about 1 min |

```bash
export PEDRO_LFM3_BASE_URL=http://127.0.0.1:9932/v1

evals/run-e2e.sh                          # starts its own LFM3 on 9932, so stop yours first

PEDRO_ROUTING=worker evals/run-routing.sh --repeats 3

evals/run-voice.sh                                          # LFM3 is also the brain
PEDRO_BRAIN=qwen3.8-27b PEDRO_BRAIN_BASE_URL=http://127.0.0.1:8081/v1 \
  PEDRO_WORKER_CONFIG=config.pedrogpt.example.json evals/run-voice.sh

uv run python evals/gate/gate.py heldout lfm3 http://127.0.0.1:9932
```

`run-voice.sh` and the gate take loopback addresses only. For Qwen on another machine, forward a
port, for example `ssh -N -L 8081:localhost:8000 <gpu-host>` (**not verified**).

## Where results go, and how to read them

- `evals/results/<run>/`: the scores (`report.md`, `benchmark.md`, `run.json`). Write a short
  `SUMMARY.md` next to them, with the start and end time, and commit the folder.
  The per-case files (`benchmark.json`, `scores.json`) of the runs before 2026-12-08 were
  removed; they are in the git history.
- `evals/raw/<run>/`: everything else. It stays on your Mac.
- The gate prints its scores. Save them with `| tee evals/gate/results/<date>-<model>.txt`.

| Result | Meaning | `run-*.sh` exit code |
|---|---|---|
| **PASS** | The scores reach the mark: 90% for routing and voice; the end-to-end marks are in [e2e.md](e2e.md), the gate's marks are in [gate/README.md](gate/README.md) | 0 |
| **FAIL** | A model answered, and the scores are below the mark. Read the failures | 1 |
| did not run | A setting is wrong or a server is down | 2 |
| **INVALID** | A model call failed. That says nothing about the model, so ignore the scores and run again | 3 |

The gate stops with an error, and prints no score, when a call fails.

More: [routing and voice](routing-and-voice.md) (files, options, all results) and
[the gate](gate/README.md).
