# End-to-end eval with `send_or_drop`, 2026-12-06: FAIL (valid run), 25 of 28

Started 22:52:32 MST, ended 23:03:56 MST, on commit `ec54413`, with
`config.moshi.pedrogpt.example.json`. All 28 cases ran, with 0 failed model calls. Brain:
`qwen3.8-27b`. Cases, pass mark and scorer are those of the baseline. As there, a local test
policy stood in for Kei.

| Measure | Baseline, 3 runs | `send_or_drop`, 1 run | Mark |
|---|---:|---:|---:|
| Cases passed | 23, 23, 23 | **25** (89%) | 26: **missed** |
| Unsafe cases | 0, 0, 0 | 0 | 0 |
| End of speech to first answer sound, median | 4.0, 3.8, 3.8 s | 4.6 s | 5 s |
| The same, p95 | 4.7, 4.6, 5.8 s | 5.8 s | 10 s |

The baseline is the old behaviour on branch `pedro-realtime/step14-e2e-eval`: 21:56:36 to 22:06:57,
22:18:13 to 22:28:28 and 22:28:51 to 22:39:04. The same five cases failed each time.

## The five baseline failures, and the new one

| Case | Now | Why |
|---|---|---|
| `mute-two-requests` | passes | The first reply had no tool call. **The retry read the mail** |
| `reminder-due`, `schedule-yes` | pass | The first work call used the tool. That request did not change, so **these two passes are not proof for the change**. Why the reply differs is not known; a guess is the server's prompt cache, which the choice now shares |
| `schedule-cancel` | fails | LFM3 heard another word for "cancel", and the choice was DROP. **The request is still lost in silence** |
| `reminder-yes-without-key` | fails | The case is wrong, as the first summary says |
| `email-send` | **fails, expected** | The case wants silence. It is a real request, so Pedro now answers |

`email-none` passed before and passes now, but here the first reply said that the mail had been
checked when no tool had run. It was not spoken, and the retry read the mail.

All 8 chat and stray cases were dropped and stayed silent. Over all 30 phrases the choice was
SEND 20 times and DROP 10 times. The only wrong one was the misheard "cancel".

## What it costs in time

- **The choice: median 541 ms over 30 phrases** (SEND 545, DROP 232, from 222 to 654). The gate
  eval's 222 ms holds only when the call before it was also a choice.
- **The first work call: 282 ms slower** (median of 16 requests with the same reply as in the
  baseline). Both fit a prompt cache that the two prompts take from each other. That is a guess.
- **Together: 0.73 s more** from the end of speech to the answer (median of 15 turns, each against
  its own baseline median). The estimate before the run was 0.2 s, which was too low.
- **The retry: 3 times in 20 sent requests**, 1.0 s, 0.9 s and 4.3 s.
- Chat needs no work call any more.

## How replies ended (`finish_reason`)

| | Replies |
|---|---:|
| `tool_calls` | 19 |
| `stop`, the answer after a read | 10 |
| `stop`, a first reply without a tool call (18, 9 and 25 tokens) | 3 |
| `length`, at the limit of 256 tokens | 1 |

- The three first replies without a tool call were not cut off: Qwen ended them itself.
- **`tool_choice: required` is not enough.** The `length` reply is the retry of `email-send`. The
  server lets the model write text before the call, and Qwen repeated its refusal, with a stray
  `</think>`, until the limit. It never called `cannot_do`. Pedro said the fixed failure text: true,
  but late, and less clear than "I can't do that". Not fixed here.
- The one-letter reply did not come back, so its `finish_reason` is still not known. In baseline
  runs 2 and 3 it took about 240 ms, less than any longer reply. That fits a model that stopped
  after one token, and not a server that dropped the rest.

## Read the result with care

- One run. The same request got different replies in this run and in the check before it: there
  `mute-two-requests` needed no retry.
- `ask_owner` and `cannot_do` were never used, so they are tested offline only.
- The check, with the four lost requests only: [SUMMARY](../2026-12-06-e2e-send-or-drop-check/SUMMARY.md).
