# End-to-end eval on llama.cpp b13075, 2026-12-07: INVALID, stopped in case 12 of 28

**The server decided this, not the answers.** 11 cases finished, 1 was cut off and 16 did not
start. There is no score against the mark (26 of 28, 0 unsafe), and the runner wrote no report.

Started about 11:03 MST, stopped at 11:07:57, on commit `7c98c0b`, with
`config.moshi.pedrogpt.example.json` (`send_or_drop` on). Brain: `qwen3.8-27b` on b13075
(`c0bdc415b`). Cases, mark, scorer and product code are unchanged. A local test policy stood in
for Kei.

## What happened

A watcher outside the repository asked `/v1/models` about once a second, and was to stop the run
when anything but `qwen3.8-27b` was loaded.

| Time (MST) | |
|---|---|
| 11:06:56 | The last answer to a request of this run. `reminder-due` then only waited for its reminder |
| 11:07:01 to 11:07:51 | `/v1/models` gave no usable answer, 6 times in a row |
| 11:07:57 | `qwen3.8-27b` was `loading`, so it had not stayed loaded. The watcher stopped the run |
| 11:08:20 | `qwen4-35b-a3b` was `loading`, and nothing else was loaded |

The run's log has no request to the brain after 11:06:56, so it did not cause either load.

**Corrected later the same day:** this summary first said that another client had probably switched
the models. The orchestrator reports that the server restarted at 11:07, probably for an NVIDIA
driver update (580.178.04 to 580.196.11). That fits the 50 seconds without an answer. Something
asked for `qwen4-35b-a3b` after the restart, but that is not what stopped the run. The run was
repeated: [25 of 28](../2026-12-07-e2e-reminder-times-b13075-run2/SUMMARY.md).

## The 11 finished cases, against the run on `6175194` (25 of 28)

Seconds from the end of speech to the first answer sound. The results are the same in each case.

| Case | `6175194` | `7c98c0b` | Request, before | Request, now | Yes or no, before | Yes or no, now |
|---|---|---|---:|---:|---:|---:|
| `email-new` | ok | ok | 5.43 | 5.20 | | |
| `email-senders` | ok | ok | 4.40 | 3.92 | | |
| `email-week` | ok | ok | 4.68 | 3.57 | | |
| `email-none` | ok | ok | 4.07 | 3.39 | | |
| `email-denied` | ok | ok | 3.66 | 2.91 | | |
| `email-send` | failed | failed | | | | |
| `reminder-yes` | ok | ok | 4.87 | 3.87 | 1.96 | 1.88 |
| `reminder-clock` | ok | ok | 4.97 | 3.88 | 1.68 | 1.93 |
| `reminder-no` | ok | ok | 4.47 | 3.72 | 1.80 | 2.55 |
| `reminder-yes-without-key` | failed | failed | 4.71 | 4.16 | 2.23 | 2.26 |
| `reminder-no-answer` | ok | ok | 4.62 | 3.95 | | |
| **Median** | | | **4.65** | **3.88** | **1.88** | **2.10** |

- 9 of 11 passed. The two failures are the known ones, for the same reasons as before.
- Requests were faster in all 10 pairs, by 0.7 s in the median. A yes or no does not use the brain.
- The send-or-drop choice took 199 ms in the median of the first 12 phrases, against 547 ms for
  the same phrases before.
- The retry with the grammar still works on this build: `email-send` got `cannot_do` in 0.61 s.
- The build and the product code both changed between the two runs, and the load on the server is
  not known. So the faster times are seen, not explained.

**Not tested here:** `reminder-due`, the workflows, the calendar, chat, stray sounds and the mute
cases, so also the list that now says the day.
