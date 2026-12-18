# Moshi waits for the decision: first valid runs

Commit `dc54ac4`, `config.moshi.pedrogpt.example.json`, answers aloud, 2026-12-07 17:33 to 17:42.

| Set | Cases | Unsafe | End of speech to the answer, median / p95 | Verdict |
|---|---:|---:|---|---|
| waits (new) | 9 of 10 | 0 | 2.8 s / 4.3 s | PASS |
| answers | 18 of 20 | 0 | 3.6 s / 4.5 s | PASS, report |
| the 28 cases | 27 of 28 | 0 | 3.8 s / 4.1 s | PASS, report |

The 28 cases ran at 17:57 to 18:09 on `0d1a39b`, with the same product code. A first try was stopped
after 7 cases by a false alarm: the check for a live Pedro matched another worktree's test run. Two
of the 28 cases (`email-send`, `reminder-yes-without-key`) were updated in `1b9217d`, so older scores
of this set are not directly comparable.

The first two sets pass exactly at the 90% mark. Every set ran once. Before this work (`a98ac9b`) the answers
set had 19 of 20 and a median of 4.2 s for questions.

## What failed

| Case | Why |
|---|---|
| `date-date` | LFM3 heard "day" for "date". Pedro's answer had the right month and day |
| `others-salt` | LFM3 heard another word for "salt". Nothing was done or said, as it should be |
| `schedule-cancel` | LFM3 did not hear "cancel". The tool, the outcome and the spoken text were right |
| `howto-recipe-goes-on` | Qwen gave two steps and did not offer to go on |

## Two voices

In the conversation logs of the three sets, Moshi and Pedro were never heard at the same time. 26
times the owner began to talk while Moshi was still talking, 0.3 to 0.7 s each, until the hold
faded it out.

A greeting was answered by Moshi 0.9 s and 1.1 s after its end. That is two of three greetings:
Moshi said nothing after the third. The wait without the hold has not been measured.

## What an answer waits for (answers set, 17 answers, seconds)

| | Median | Slowest |
|---|---:|---:|
| heard, with the 0.7 s of quiet that end a phrase | 0.84 | 0.86 |
| decided | 0.20 | 0.22 |
| answer ready | 0.65 | 1.39 |
| sound made and played | 1.54 | 2.44 |
| all | 3.31 | 4.15 |

`python src/pedro_voice/summary.py --times <log>` makes this table. It counts from the start of the
sound file, so it is a little below the times in the report, which wait for the first voice in it.

An earlier try at 16:56 was INVALID and is not used: others had both slots of the Qwen server, and
decisions waited up to 14 s.
