# Voice evals after the voice fixes: Qwen and LFM3 on one commit (2026-12-06)

Commit `2fd9197`: 38 synthetic phrases (the first 26, plus 12 new: greeting, recipe, stray),
4 voices, 3 repeats. Every run heard the same transcripts. Speech-to-text is LFM3 in all.

| Run | Directory | Valid | Failed model calls |
|---|---|---|---:|
| LFM3, temperature 0, seed 42 | `../2026-12-06-voice-fixes-lfm3-audio-2b` | **yes** | 0 |
| Qwen run 1, live worker's settings | `../2026-12-06-voice-fixes-qwen3.8-27b` | **no** | 7 first step, 5 loop |
| Qwen run 2, same settings | this one | **no** | 12 first step, 1 loop |

**There is no valid Qwen score yet.** The Qwen numbers are provisional; failed calls count as
failures in them.

| Passed runs | LFM3 | Qwen run 1 | Qwen run 2 |
|---|---:|---:|---:|
| First step, typed | 51/114 (45%) | 110/114 (96%) | 106/114 (93%) |
| First step, spoken | 219/456 (48%) | 420/456 (92%) | 423/456 (93%) |
| Worker loop, typed | 48/66 (73%) | 63/66 (95%) | 65/66 (98%) |
| Worker loop, spoken | 195/264 (74%) | 251/264 (95%) | 254/264 (96%) |

Per group, latency with p95: `compare.md` here and in run 1. Every failure: each `report.md`.

## The failed calls

Run 2 went through a logger that kept the error text (`server-errors.jsonl`, raw output, not in git).
The 12 first-step failures are three bursts. Each starts with HTTP 500 `proxy error: Failed to
read connection`, then `Could not establish connection` in about 10 ms each. So pedrogpt's
llama.cpp router lost its connection to the model process in the middle of an answer. Why is
not known: nothing on pedrogpt was looked at.

The first request after a burst took 3.4 to 11.9 s. That fits the router loading Qwen again
**because of the eval's request** (not confirmed on the server). The forwarder polls the status
once a second, so it can pass a request in the first second after the process is gone.

The one loop failure of run 2 is `recipe-1.karen`, `out_of_time`: the worker's own time limit
cut the model call off.

## Qwen's other failures

| | Run 1 first step | Run 1 loop | Run 2 first step | Run 2 loop |
|---|---:|---:|---:|---:|
| Model call failed | 7 | 5 | 12 | 1 |
| Recipe over 75 words (gingerbread cases only) | 18 | - | 10 | - |
| Recipe ends without a full sentence (recipe-2, -4) | 9 | 4 | 9 | 4 |
| Nothing to speak (gingerbread-2, recipe-4) | 2 | 4 | 1 | 0 |
| recipe-3.rishi: "dough" heard as "door", answered about a door | 3 | 3 | 3 | 3 |
| recipe-3: fails a word check | 0 | 0 | 1 | 2 |
| "No response requested." (calendar-3) | 0 | 0 | 5 | 1 |
| Repeats its input, `{"transcript": ...}` (socials-1 typed) | 1 | 0 | 0 | 0 |
| **All** | **40** | **16** | **41** | **11** |

- **Cut recipes** are shorter than the worker's 512-byte cap, so `cap_spoken` does not act.
  Some raw replies hold a recipe, a stray `</think>` and the recipe again, cut in the second one.
  `max_tokens` (256) is the likely cause; the finish reason is not recorded.
- **"No response requested."** was seen for inbox-1 in the earlier Qwen run. It is a real reply
  of the model, and not tied to one phrase. Not explained.

## LFM3's failures

It calls a tool or gives an invalid call for most direct questions, as before. New groups: all
recipe requests go to the podcast-inbox agent (0/75), greeting-3 is "I can't understand your
request" (typed, samantha, daniel), and stray-2.rishi ("Hmm") offers a daily email workflow.
In the loop these are held for a yes: nothing was sent or created.

## Gaps

Those of the earlier runs: clean synthetic speech, no microphone, stand-ins for Kei and the
agents, the fixture calendar, different sampling for the two brains, and a fixed seed. A cut
that ends in a full stop is not seen.
