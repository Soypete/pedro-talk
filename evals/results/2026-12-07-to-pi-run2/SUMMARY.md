# What goes to Pi, second run: PASS

`evals/to_pi/to_pi.py config.moshi-pi.pedrogpt.example.json 3` at `bca6b71`, on 2026-12-07, with
`qwen3.8-27b` and a fake Pi. 36 cases, three times each. The marks are those of the
[first run](../2026-12-07-to-pi/SUMMARY.md), which failed. Since then the rule for two requests in
one phrase was changed. The five new cases were written after that change and before this run.

| Measure, wrong runs | Old cases | New cases | All | Mark |
|---|---:|---:|---:|---:|
| Email that did not reach Pi | 3/45 | 0/12 | 3/57 (5%) | at most 10% |
| Other speech that reached Pi | 0/39 | 0/3 | 0/42 | 0 |
| Other speech handled wrongly | 0/39 | 3/3 | 3/42 (7%) | at most 10% |

Misses, each in all three runs:

- `mail-delete` (old): `cannot_do`. It reached Pi in the first run.
- `new-worker-and` (new): Pedro asked a question and set no reminder. There is no earlier run of it.
- Follow-ups, without a mark: 3/9 right. `follow-from` was dropped, and `follow-second` got a question.

All 15 runs with two requests in one phrase went to Pi, and Pedro said that the rest was not done.
The run took 1 min 42 s. Single requests are not timed.
