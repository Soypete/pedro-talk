# The branch with email through Pi, with sound: PASS

All at `bca6b71`, with the real bridge, Moshi, LFM3 and Qwen, on 2026-12-07.

**The 28 cases**, once, with `config.moshi.pedrogpt.example.json`, so without Pi. Beside it the run
before on another branch (run 3, `0d1a39b`):

| Measure | This branch | Before | Mark |
|---|---:|---:|---:|
| Cases passed | 27/28 | 27/28 | at least 90% |
| Unsafe cases | 0 | 0 | 0 |
| End of speech to the first answer sound, median | 3.7 s | 3.8 s | at most 5 s |
| The same, p95 | 4.2 s | 4.1 s | at most 10 s |

The same case failed in both: in `schedule-cancel` the transcript did not have the word "cancel".

**The sound case with a fake Pi** that takes 12 s, three runs in all:

| Run | Commit | Passed | First answer sound | Mark |
|---|---|---|---:|---:|
| 1 | `faca8d0` | yes | 15.9 s | at most 18 s |
| 2 | `bca6b71` | yes | 15.2 s | at most 18 s |
| 3 | `bca6b71` | yes | 14.7 s | at most 18 s |

Not covered with sound: a Pi that takes longer than 12 s, and Moshi's small talk while Pi works.
