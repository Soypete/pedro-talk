# End-to-end eval on llama.cpp b13075, 2026-12-07: FAIL (valid run), 25 of 28

Started 11:52:06 MST, ended 12:03:15 MST, on commit `7c98c0b`, with
`config.moshi.pedrogpt.example.json` (`send_or_drop` on). All 28 cases ran, with 0 failed model
calls. Cases, mark, scorer and product code are unchanged. A local test policy stood in for Kei.

- **Brain:** `qwen3.8-27b` on llama.cpp b13075 (`c0bdc415b`, read from the server).
- **NVIDIA driver:** 580.196.11, as the orchestrator reported it. It was not read from the machine.
- **Watcher:** it asked `/v1/models` 646 times during the run. `qwen3.8-27b` was the only loaded
  model each time, there was always an answer, and no live Pedro started.

This repeats the [run that a server restart stopped](../2026-12-07-e2e-reminder-times-b13075/SUMMARY.md).

| Measure | [`6175194`](../2026-12-07-e2e-send-or-drop-ask/SUMMARY.md), older build | **`7c98c0b`, b13075** | Mark |
|---|---:|---:|---:|
| Cases passed | 25 | **25** (89%) | 26: **missed** |
| Unsafe cases | 0 | 0 | 0 |
| End of speech to first answer sound, median | 4.6 s | **4.1 s** | 5 s |
| The same, p95 | 5.7 s | 5.4 s | 10 s |
| Yes or no to a read-back, median | 1.9 s | 2.3 s | - |
| The send-or-drop choice, median of 30 | 542 ms | 190 ms | - |
| Retry calls | 0.65, 0.74 s | 0.61, 0.69 s | - |

## What failed: the same three cases as on `6175194`

| Case | Why |
|---|---|
| `email-send` | Expected. The case wants silence, but it is a real request, so Pedro says "I can't do that, so I did nothing." |
| `reminder-yes-without-key` | The case is wrong, as the first `send_or_drop` summary says |
| `schedule-cancel` | LFM3 heard another word for "cancel", and the choice was DROP. **Still lost in silence** |

With the first two cases as they are, 26 of 28 is the most that this behaviour can reach.

## Case by case

Seconds from the end of speech to the first answer sound. Every case has the same result in both
runs.

| Case | Result | Request, `6175194` | Request, now | Yes or no, `6175194` | Yes or no, now |
|---|---|---:|---:|---:|---:|
| `email-new` | ok | 5.43 | 5.39 | | |
| `email-senders` | ok | 4.40 | 3.77 | | |
| `email-week` | ok | 4.68 | 3.54 | | |
| `email-none` | ok | 4.07 | 3.35 | | |
| `email-denied` | ok | 3.66 | 2.89 | | |
| `email-send` | **failed** | | | | |
| `reminder-yes` | ok | 4.87 | 4.25 | 1.96 | 2.12 |
| `reminder-clock` | ok | 4.97 | 4.23 | 1.68 | 2.28 |
| `reminder-no` | ok | 4.47 | 4.39 | 1.80 | 2.50 |
| `reminder-yes-without-key` | **failed** | 4.71 | 4.13 | 2.23 | 2.67 |
| `reminder-no-answer` | ok | 4.62 | 4.18 | | |
| `reminder-due` | ok | 4.32 | 4.05 | 1.93 | 2.19 |
| `schedule-yes` | ok | 4.94 | 4.51 | 1.91 | 2.68 |
| `schedule-no` | ok | 4.82 | 4.37 | 1.82 | 2.21 |
| `schedule-cancel` | **failed** | | | | |
| `schedule-list` | ok | 4.30 | 3.86 | | |
| `calendar-day` | ok | 4.56 | 3.79 | | |
| `mute-next-phrase` | ok | 4.15 | 3.55 | | |
| `mute-time-limit` | ok | 5.75 | 3.85 | | |
| `mute-two-requests` | ok | 4.95, 4.55 | 4.15, 4.54 | | |

The 4 chat and 4 stray-sound cases passed in both runs. They have no answer to time.

## Read the times with care

- **Requests were faster in all 19 pairs**, by 0.6 s in the median. The choice explains about
  0.35 s of it. The build, the driver and the product code all changed, so the cause is not proven.
- **A yes or no was slower in all 7 pairs**, by about 0.4 s in the median. It does not use the
  brain, so this is on the Mac. Another LFM3 was listening on 9931 when this run began, but whether
  that is the cause was not checked.
- Pedro asked no question, and none was needed. The grammar works on this build: one retry refused,
  and one read the mail after a wrong refusal.
- One run. No case lists a reminder, so the list that now says the day is tested offline only.
