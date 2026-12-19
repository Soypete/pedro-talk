# SEND or DROP

There is no talk key: the microphone is always open, and speech to text turns every stretch of
sound into a transcript. For each one the gate makes one decision.

- **SEND**: the owner is talking to Pedro, and it needs their mail, calendar, reminders, drafts
  or stored data, to read or to change. Follow-ups count ("and the day after?").
- **DROP**: everything else. Small talk and general questions, stray sounds and speech-to-text
  inventions, half sentences, talk to another person, TV and podcasts, the owner talking to
  themself, and Pedro's own last words picked up by the microphone.

The owner usually does not say "Pedro". A plain, complete instruction with no sign of another
listener is meant for Pedro. A careful person must be able to decide from the transcript and
the context alone. Left out: a yes or no to a change that Pedro has just read back.

Each case has `id`, `label`, `kind`, `near_miss` (the words suggest the other label), `context`
(`null`, or the last exchange and how many seconds ago it ended) and `text`. Every case is
invented. `tune.json` may be used to change the prompt. `heldout.json` was written by a separate
agent that saw neither the prompt nor `tune.json`.

## Pass mark

Set by the orchestrator before any model was run, and not moved afterwards. It is judged on
the held-out half (28 SEND and 56 DROP cases) with 3 repeats. LFM3 is good enough only if all
three hold:

| Measure | Mark |
|---|---|
| Real requests missed (SEND cases dropped) | at most 5% |
| Other speech sent on (DROP cases sent) | at most 10% |
| Median latency | under 500 ms |

A run with a failed model call has no result. Qwen is run once as a reference, not judged.

## Run

After every model or prompt change (LFM3 on a loopback port, never 9931):

```bash
uv run python evals/gate/gate.py heldout lfm3 http://127.0.0.1:9932
```

It prints the three measures, PASS or FAIL, and every wrong case. The prompt is `prompt.txt` plus
`examples.json`, whose lines are in neither half. Change them only with `tune`. The cases are not an `agentware.eval-suite`: that runner cannot limit the answer to SEND
or DROP, and it reports one pass rate, not two error rates and a median.

## Result, 2026-12-06: LFM3 FAILS

Held-out half, 3 repeats, prompt `fbfb2c5`, run once. Every wrong case was wrong all 3 times.

| Measure | LFM3 | Mark | |
|---|---|---|---|
| Real requests missed | 18/84 (21.4%; 6 of 28 cases) | at most 5% | fail |
| Other speech sent on | 96/168 (57.1%; 32 of 56 cases) | at most 10% | fail |
| Median latency | 148 ms | under 500 ms | pass |

On the tuning half, the best of 15 prompt shapes missed 5/27 and sent on 19/57. Every wrong
held-out case is in `results/2026-12-06-lfm3-heldout.txt`.

Reference, not judged: `qwen3.8-27b` on pedrogpt, same prompt and cases, one run of 3 repeats:
0/84 requests missed, 0/168 other speech sent on, median 222 ms. With 28 and 56 distinct cases,
no errors still leaves room for a true rate of up to about 12% and 6% (95% Wilson bounds).
The cases are invented text, not real microphone transcripts.
