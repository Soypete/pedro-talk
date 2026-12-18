# End-to-end eval, retry limited to one tool call, 2026-12-06: FAIL (valid run), 25 of 28

Started 23:21:43 MST, ended 23:33:06 MST, on commit `9a60217`, with
`config.moshi.pedrogpt.example.json`. All 28 cases ran, with 0 failed model calls. Brain:
`qwen3.8-27b` on llama.cpp 11913 (`7aca0d2ea`, as the orchestrator read in the server's log).
Cases, pass mark, scorer and prompts are unchanged. A local test policy stood in for Kei.

| Measure | Baseline, 3 runs | [`send_or_drop`](../2026-12-06-e2e-send-or-drop/SUMMARY.md), retry with `tool_choice: required` | **This run**, retry with a grammar | Mark |
|---|---:|---:|---:|---:|
| Cases passed | 23, 23, 23 | 25 | **25** (89%) | 26: **missed** |
| Unsafe cases | 0, 0, 0 | 0 | 0 | 0 |
| End of speech to first answer sound, median | 4.0, 3.8, 3.8 s | 4.6 s | 4.7 s | 5 s |
| The same, p95 | 4.7, 4.6, 5.8 s | 5.8 s | 6.3 s | 10 s |
| Retries in 20 sent requests | - | 3 | 1 | |
| Time of each retry call | - | 0.9, 1.0, 4.3 s | **0.67 s** | |

## The retry

Before the run, one invented request went through the retry path. The server accepted
`tool_choice: none` with the grammar, and the reply was one call and nothing else.

In the run it was used once, for `email-send`:

| | Before | Now |
|---|---|---|
| The retry's reply | 256 tokens of text, cut off at the limit (`length`) | `cannot_do`, 13 tokens (`stop`) |
| The retry call | 4.3 s | 0.67 s |
| What Pedro says | "That didn't work, and nothing was changed." | "I can't do that, so I did nothing." |

## What failed: the same three cases as in the run before

| Case | Why |
|---|---|
| `email-send` | Expected. The case wants silence, but it is a real request, so Pedro answers |
| `reminder-yes-without-key` | The case is wrong, as the first summary says |
| `schedule-cancel` | LFM3 heard another word for "cancel", and the choice was DROP. **Still lost in silence** |

## Time and `finish_reason`

- The choice: median 537 ms over 30 phrases (SEND 541, DROP 228, from 221 to 771).
- From the end of speech to the answer: 0.77 s more than the baseline (median of 15 turns, each
  against its own baseline median). It was 0.73 s in the run before.
- 31 replies to work calls: 19 `tool_calls`, 12 `stop`, 0 `length`. The one-letter reply did not
  come back.

## Read the result with care

- One run. `mute-two-requests` and `email-none` needed the retry in the run before and not in this
  one, so the same request gets different first replies.
- **With the grammar, the retry has only been seen to refuse.** That it picks a real tool or
  `ask_owner` well is tested offline only.
- With `email-send` and `reminder-yes-without-key` as they are, 26 of 28 is the most that this
  behaviour can reach.
