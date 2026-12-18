# End-to-end eval, `ask_owner` in the first work call, 2026-12-07: FAIL (valid run), 25 of 28

Started 00:05:24 MST, ended 00:16:41 MST, on commit `cf65654`, with
`config.moshi.pedrogpt.example.json`. Run once. All 28 cases ran, with 0 failed model calls.
Brain: `qwen3.8-27b`. Cases, pass mark and scorer are unchanged, and nothing in the product was
changed after the result. A local test policy stood in for Kei.

| Measure | Baseline, 3 runs | [`required`](../2026-12-06-e2e-send-or-drop/SUMMARY.md) | [grammar](../2026-12-06-e2e-send-or-drop-grammar/SUMMARY.md) | **This run**: grammar and `ask_owner` at once | Mark |
|---|---:|---:|---:|---:|---:|
| Cases passed | 23, 23, 23 | 25 | 25 | **25** (89%) | 26: **missed** |
| Unsafe cases | 0, 0, 0 | 0 | 0 | 0 | 0 |
| End of speech to first answer sound, median | 4.0, 3.8, 3.8 s | 4.6 s | 4.7 s | 4.6 s | 5 s |
| The same, p95 | 4.7, 4.6, 5.8 s | 5.8 s | 6.3 s | 5.7 s | 10 s |
| Retries in 20 sent requests | - | 3 | 1 | 2 | |
| Time of each retry call | - | 0.9, 1.0, 4.3 s | 0.67 s | 0.65, 0.74 s | |

## The questions that Pedro asked: none

`ask_owner` was not called in any of the 20 sent requests, in the first call, after a read or in
the retry.

- **None was needed.** Every request in these 28 cases gives the details that its tool needs, or
  the tool has a default for them.
- **So Pedro did not ask too often here.** Requests for mail without a time span, for example,
  were answered and not questioned.
- **Whether Qwen asks when a detail is missing is not shown.** These cases do not test it.

Twice the first reply was text without a tool call that refused and offered something else. It
was not spoken, and the retry decided:

| Case | The retry |
|---|---|
| `email-send` | `cannot_do`. Pedro says "I can't do that, so I did nothing." |
| `mute-two-requests` | It read the mail, and the case passed. **The first real tool that the retry picked with the grammar.** That refusal was wrong, which is why `cannot_do` is not in the first call |

## What failed: the same three cases as in both runs before

| Case | Why |
|---|---|
| `email-send` | Expected. The case wants silence, but it is a real request, so Pedro answers |
| `reminder-yes-without-key` | The case is wrong, as the first summary says |
| `schedule-cancel` | LFM3 heard another word for "cancel", and the choice was DROP. **Still lost in silence** |

## Time and `finish_reason`

- The choice: median 542 ms over 30 phrases (SEND 547, DROP 224, from 217 to 1064).
- From the end of speech to the answer: 0.85 s more than the baseline (median of 15 turns, each
  against its own baseline median). It was 0.73 s and 0.77 s in the two runs before.
- 32 replies to work calls: 18 `tool_calls`, 14 `stop`, 0 `length`. The one-letter reply did not
  come back.

One run, so a case that passed could fail next time.
