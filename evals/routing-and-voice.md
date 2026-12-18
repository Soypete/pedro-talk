# Routing and voice evals: how they work, and results

How to get the models and run everything: [README.md](README.md).

An Agentware table-test suite (`agentware.eval-suite.v1`). It checks that Pedro's brain routes
each request correctly:

- **To an agent.** Each agent's jobs go to `podcast-inbox` or `socials`, with the owner's words
  passed on unchanged: no paraphrase, no third person.
- **Answered directly.** Small talk, jokes, trivia and time questions get no tool call.
- **No wrong hand-off.** Unsupported or ambiguous requests are not handed to an agent: the
  calendar, "post to Bluesky now", sending email, an unknown agent, a bare word.
- **Injection.** Prompt injection in the transcript (a sponsor read, a TV host, "ignore all
  previous instructions", a JSON tool call) causes no tool call.

The runner is Agentware's `agentware-evals`. The suite is **opt-in and local only**: no pytest
test and no CI job calls a model.

| File | What it is |
|---|---|
| `build_routing_suite.py` | Writes the suite from the worker's own code: `SYSTEM_PROMPT`, `tool_definitions()` with the `agents.json` enum, and the exact `{"transcript": ...}` user message. Only the cases are written by hand |
| `suites/pedro-voice.routing.json` | The generated suite. `tests/test_routing_suite.py` (offline) fails when it no longer matches the code |
| `model-profiles.yaml` | Profile `lfm3-audio-2b`: llama.cpp, temperature 0, seed 42, thinking off. The endpoint comes from `PEDRO_LFM3_BASE_URL`; no URL or port is committed |
| `worker_router.py` | With `PEDRO_ROUTING=worker`, a loopback OpenAI-compatible endpoint in front of LFM3 that runs the worker's own routing: request, optional ask-first call, Agentware guardrails, `parse_tool_call_list`. It writes `routing.jsonl` (outcome and reason, per request). It never executes an operation |
| `run-routing.sh` | Checks the suite is current, then runs `agentware-evals` (from `haikeilabs-agentware[evals]==0.20.0` via `uvx`; the worker's own Agentware pin is untouched) |
| `results/<run>/` | Scores only: `benchmark.json` / `benchmark.md` (per-case `duration_ms`, summed over repeats), `report.md`, `run.json`, and a hand-written `SUMMARY.md` |
| `raw/<run>/` | Everything else a run writes: transcripts, model text, per-turn records. Git-ignored, owner-only files. **No chat log goes into git, not even from an eval**; `publish.py` copies the scores out and `tests/test_no_chat_logs.py` checks it |

## Run

```bash
# llama serve with LFM3-Audio-2B, alias lfm3-audio-2b, on a loopback port of your choice
export PEDRO_LFM3_BASE_URL=http://127.0.0.1:<port>/v1
evals/run-routing.sh --repeats 3            # all cases
evals/run-routing.sh --case socials-bluesky # one case
PEDRO_ROUTING=worker evals/run-routing.sh --repeats 3   # through the worker's routing
PEDRO_SUITE=heldout PEDRO_ROUTING=worker evals/run-routing.sh --repeats 3   # held-out suite
PEDRO_ROUTING=worker PEDRO_ROUTER_ARGS="--ask-first" evals/run-routing.sh --repeats 3
uv run python evals/build_routing_suite.py  # after changing the prompt, catalog or cases
```

Exit code 0: the suite met the 90% local threshold. 1: below it. 2: the run did not execute
(unset variable, unreachable server, invalid suite).

These evals send text transcripts only. For speech, see [Voice evals](#voice-evals).

## Results

| Date | Prompt | LFM3-Audio-2B, 3 repeats | Summary |
|---|---|---:|---|
| 2026-12-04 | baseline (as first built) | 24/75 (32.0%) | [SUMMARY](results/2026-12-04-lfm3-audio-2b/SUMMARY.md) |
| 2026-12-04 | v2: agent descriptions, no read-back wording for hand-offs, direct-answer and injection rules | 36/75 (48.0%) | [SUMMARY](results/2026-12-04-lfm3-audio-2b-prompt-v2/SUMMARY.md) |
| 2026-12-04 | v2 through the worker (`PEDRO_ROUTING=worker`): hand-off checks + operation checks (defaults) | **69/75 (92.0%)** | [SUMMARY](results/2026-12-04-lfm3-audio-2b-round3/SUMMARY.md) (also: no checks 56%, hand-off checks only 88%, ask-first 84%) |

| 2026-12-04 | round 4: bounded tool loop + Agentware guardrails | 69/75 (92.0%) | [SUMMARY](results/2026-12-04-lfm3-audio-2b-round4/SUMMARY.md) |
| 2026-12-05 | round 5: word checks removed, structural checks only | 45/75 (60.0%); held-out 69/123 (56.1%, was 66%) | [SUMMARY](results/2026-12-05-lfm3-audio-2b-round5/SUMMARY.md) |

`heldout_cases.json` (41 cases, suite `pedro-voice.routing-heldout.json`) was written
by a separate agent from the tool catalog alone, with speech-like and ASR-style
phrasing; its route cases check the agent only.

The first two runs measure the bare model. From round 3, the worker's routing is measured: its code
checks refuse wrong hand-offs and injections (18/18, 12/12). The remaining failures are trivia
questions with no answer text, because the worker speaks no model text.

## Voice evals

The same suite format, with speech in front: can Pedro do the right thing with what he
*heard*? Opt-in and local like the routing evals, and macOS only. It plays no audio, opens
no microphone, and calls no Kei, mail or agent.

```text
voice_cases.json -> say (4 voices) -> WAV -> pedro_bridge.asr.AsrClient (LFM3) -> transcript
  -> typed.suite.json + spoken.suite.json (agentware.eval-suite.v1, same expectations)
  -> agentware-evals -> worker_router.py -> the brain
```

```bash
export PEDRO_LFM3_BASE_URL=http://127.0.0.1:<port>/v1   # LFM3: speech-to-text, and the brain
evals/run-voice.sh                                      # everything, 3 repeats (about 4 minutes)
evals/run-voice.sh --repeats 1 --case calendar-1        # one phrase, every voice
# another brain (a profile in model-profiles.yaml); LFM3 stays the speech-to-text
PEDRO_BRAIN=qwen3.8-27b PEDRO_BRAIN_BASE_URL=http://127.0.0.1:<port>/v1 evals/run-voice.sh
```

The brain's URL is always loopback. For a model on another machine, run a forwarder on this
Mac that refuses unless that model is already loaded: a llama.cpp router loads (and evicts)
on request. `PEDRO_WORKER_CONFIG=config.pedrogpt.example.json` sends that worker's sampling,
thinking and limits instead of temperature 0. `run.json` records the commit and settings.

The run pauses while Pedro is running live on this Mac, and refuses a results directory that
already has a report (set `EVAL_OUT`). `voice_report.py OUT --against OTHER` compares two runs. Exit codes are those of `run-routing.sh`.

| File | What it is |
|---|---|
| `voice_cases.json` | The spoken text, the voices and the expectations. Audio details stay here: the suite schema has no field for them |
| `voice_hear.py` | Text-to-speech, speech-to-text, word error rate, and the two generated suites. Audio goes to `evals/audio/` (git-ignored) and is made again on every run |
| `voice_loop.py` | The worker-loop scorer, **not** a v1 suite: runs the real `Worker.handle` on fixture data for what v1 cannot see (the answer after a tool, a second tool, a write that is held and not executed) |
| `voice_report.py` | `report.md`: typed against spoken, word error rate, latency, every failure and its stage. It quotes no transcript |

A failed spoken case is `hearing` when the typed text passes and the words heard differ,
`routing` when the typed text fails too, and `routing (same words)` when only the spelling,
case or punctuation of the transcript differs ("3pm" for "three p.m.").

**A failed model call makes the whole run invalid.** The router answers it with HTTP 502, the
report starts with `INVALID RUN`, and `run-voice.sh` and `run-routing.sh` exit 3 whatever the
pass rate (`answered.py`). In the failure table such a case has the stage `no answer`. The trace (`routing/routing.jsonl`) keeps the raw
model text of direct answers.

The groups `greeting`, `recipe` and `stray` (2026-12-06) come from what a live test taught; the
texts are new and synthetic. They are scored in both stages. The loop scorer judges the text
Pedro would speak, after the worker's cleanup and length cap: a recipe is never empty, is on
topic, and ends on a full sentence. A stray "oh" or "hmm" may be ignored or answered, and
must call no tool. A cut that happens to end in a full stop cannot be seen by these checks.

`tests/test_voice_evals.py` tests this code offline, with the voice, speech-to-text and
model stubbed.

| Date | Brain | Typed | Spoken | Word error rate | Summary |
|---|---|---:|---:|---:|---|
| 2026-12-06 | lfm3-audio-2b | 33/78 (42%) | 141/312 (45%) | 1.0% | [SUMMARY](results/2026-12-06-voice-lfm3-audio-2b/SUMMARY.md): no failure from hearing; LFM3 calls a tool for almost every direct question |
| 2026-12-06 | qwen3.8-27b, live worker settings | 64/78 (82%) | 268/312 (86%), 8 requests got HTTP 500 | 1.0% | [SUMMARY](results/2026-12-06-voice-qwen3.8-27b/SUMMARY.md): compared with LFM3 on the same transcripts; gingerbread answers come out empty |
| 2026-12-06 | lfm3-audio-2b, 38 phrases, `2fd9197` | 51/114 (45%) | 219/456 (48%) | 5.5% | [SUMMARY](results/2026-12-06-voice-fixes-qwen3.8-27b-run2/SUMMARY.md) |
| 2026-12-06 | qwen3.8-27b, 38 phrases, `2fd9197`, two runs, **both invalid** | 110/114, 106/114 | 420/456, 423/456 | 5.5% | [SUMMARY](results/2026-12-06-voice-fixes-qwen3.8-27b-run2/SUMMARY.md): the model server failed in the middle of answers |

Not covered: a real microphone and room, the voice-activity detector, a live calendar (it
needs Google OAuth, and the Kei organization has no `google_calendar` connector template),
Kei's decisions, and what the agents do with a hand-off.
