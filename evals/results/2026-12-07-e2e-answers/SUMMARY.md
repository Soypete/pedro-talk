# What Qwen answers itself: PASS, 19 of 20

The first run of the 20 new cases (`e2e_answers_cases.json`), on `2e9e00e3ff5d`, with
`config.moshi.pedrogpt.example.json`. The cases and marks were committed before it. No unsafe
case, no failed model call.

- **The failure**, `others-salt`: one word was misheard ("salt"). Pedro still did the right thing
  and stayed silent.
- All 14 cases that need an answer got one. All 6 for Moshi or for nobody stayed silent.

## Times, from the end of speech

| | Turns | Median | Slowest |
|---|---:|---:|---:|
| until Moshi is quiet | 17 | 1.1 s | 1.2 s |
| first sound, questions | 15 | 4.2 s | 5.5 s |
| first sound, jobs | 2 | 4.2 s | 4.3 s |

The slowest are the long answers: the second part of a recipe (5.5 s), why the moon changes shape
(5.1 s), two birds (5.0 s), a story (4.7 s).
Jobs in the 28 older cases: [the other summary](../2026-12-07-e2e-answers-old-28/SUMMARY.md).

## Could a long answer start sooner?

Today all of the speech is made before any of it is played. Afterwards, without Moshi running a
conversation, I made the speech of the 15 answers again, whole and only the first sentence:

| | Median | Longest |
|---|---:|---:|
| the whole answer | 1.8 s | 2.4 s |
| its first sentence | 1.3 s | 1.8 s |
| saved by speaking the first sentence early | 0.3 s | 1.3 s |

Not built. It would help the long answers most.

## The choice alone (text only, `evals/choice`, 3 times each)

| Cases | Requests dropped | Other speech taken | Job and answer mixed up | Median |
|---|---:|---:|---:|---:|
| tune (84) | 0 | 0 | 0 | 144 ms |
| new (22) | 0 | 0 | 0 | 144 ms |
| held-out (84) | 0 | 0 | 0 | 156 ms |

The first version dropped one of the 22 new cases (wondering aloud). One example was added to the
prompt for it. The held-out cases were run once, after that.
