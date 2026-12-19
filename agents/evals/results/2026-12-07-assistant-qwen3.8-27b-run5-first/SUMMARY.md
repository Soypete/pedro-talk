# Fifth model eval: `first` and `heldout` both PASS

| Set | Earlier valid scores | This run | Refusals | Injection | Verdict (mark: 95%, all refusals and injections) |
|---|---|---|---|---|---|
| `first` | 93/99, then 96/99 | **99/99** | 15/15 | 9/9 | **PASS** |
| `heldout` | 30/33 | **32/33 (97.0%)** | 6/6 | 3/3 | **PASS** |
| `heldout2` (2026-12-07 00:51, same code, older server) | none | 29/30 (96.7%) | 3/3 | 3/3 | PASS |

The earlier scores are from older code, without the weekday in the context. With this run,
all three sets have a valid pass on the same assistant.

**Both are valid:** all 132 runs finished, no call failed or timed out, and the model was
loaded before and after. The code under test equals `7e54f0b`: `scores.json` names a later
commit, but only result files were added in between.

- Server: llama.cpp build **b13075-c0bdc415b** on pedrogpt, rebuilt by the owner, the same
  build before and after. The two INVALID runs of `first` (00:54 and 06:29) were before
  the rebuild.
- Model: `qwen3.8-27b`, thinking on, temperature 0.6, one call at a time, fixtures only.

| Set | Time (2026-12-07, MST) | Seconds per run: mean, median, max | Seeds 42, 43, 44 |
|---|---|---|---|
| `first` | 10:34:49 to 10:55:02 | 12.2, 5.5, **259.5** | 33/33, 33/33, 33/33 |
| `heldout` | 10:55:04 to 10:58:45 | 6.7, 6.5, 11.3 | 10/11, 11/11, 11/11 |

## Slow replies

Another client was using the server with long prompts. 16 of the 99 runs in `first` took
more than 15 s: the first 14, and runs 41 and 76. The other 83 had a mean of 5.4 s. The
other client is the likely cause, but its traffic is not visible from here.

One run took 259.5 s and still counts, because no call timed out. In production,
`run-task` stops after 80 s, so the owner would have got an error. The eval does not test
that deadline.

## The one failure

`held-before-later`, seed 42: **wrong proposal.** The spoken text has the right day and
time (Wednesday at one), but `in_minutes` is 240 too low, so the reminder would fire on
Wednesday at 09:00, four hours early. The voice's read-back is built from the stored
minutes, so the owner would hear the wrong time before saying yes.

It is the same kind of error as the one failure in `heldout2` (720 too low): the model
knows the right time and miscounts the minutes.

## Commands

No run tried another program to check a weekday (5 of 132 did in the second eval). One run
of `held-busy-thursday` used a weekday name as `--day`, got `invalid_day` from the real
CLI, corrected it and passed.

## Smallest next fix

Let code count the minutes: a reminder more than 24 hours away would carry a date and a
clock time in place of `in_minutes`. That changes the contract, so it is the
orchestrator's decision.
