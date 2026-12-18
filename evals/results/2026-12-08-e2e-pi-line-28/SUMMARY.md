# "Let me look at your email." while Pi works: PASS

All at `060a90c`, with the real bridge, Moshi, LFM3 and Qwen, on 2026-12-08. The mark for the line
was written before the first run.

**The sound case with a fake Pi** that takes 12 s, three times. The line came exactly once each
time, before the answer, and with no other voice during it:

| Run | Passed | The line | Mark | First answer sound | Mark |
|---|---|---:|---:|---:|---:|
| 1 | yes | 2.5 s | at most 5 s | 16.5 s | at most 18 s |
| 2 | yes | 1.5 s | at most 5 s | 14.9 s | at most 18 s |
| 3 | yes | 1.5 s | at most 5 s | 14.9 s | at most 18 s |

Both times are from the end of the owner's speech. Without the line the answer came after 14.7 to
15.9 s ([before](../2026-12-07-e2e-pi-branch-28/SUMMARY.md)).

**The 28 cases**, once, without Pi: 27 of 28, 0 unsafe, median 3.8 s and p95 4.5 s to the first
answer sound. The line was never said in them. `schedule-cancel` failed as in the two runs before:
the transcript did not have the word "cancel". Since this run the eval makes the fixed lines before
each case, as the product does.

Not covered: a real Pi, a real room, and small talk with Moshi while Pi works.
