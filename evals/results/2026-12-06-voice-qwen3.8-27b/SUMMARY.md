# Voice evals: Qwen as the brain, against LFM3 (2026-12-06)

> **Invalid run** (rule added later the same day): 8 model calls failed in the first step and 8
> in the first loop pass. All 16 were scored as failures, none as a pass. The second loop pass
> (`loop-rerun/`) and the LFM3 run have no failed call. Kept as a record; use the later run.

Commit `32541e8` (in run.json). `qwen3.8-27b` on pedrogpt, already loaded,
through a loopback forwarder that refuses unless it is. Settings of the live worker
(`config.pedrogpt.example.json`): thinking off, temperature 0.6, top_p 0.95, top_k 20,
presence_penalty 0, seed 42. Speech-to-text is LFM3, as before, and both runs heard
**identical transcripts**. Same 26 phrases, 4 voices, 3 repeats; no case, check or prompt
changed. Tables: compare.md, report.md.

LFM3's run is `../2026-12-06-voice-lfm3-audio-2b`: temperature 0, seed 42, an earlier
commit with the same worker code, prompts and cases.

## First step (agentware.eval-suite.v1)

| | LFM3 typed | Qwen typed | LFM3 spoken | Qwen spoken |
|---|---:|---:|---:|---:|
| weather | 6/12 | 10/12 | 24/48 | 48/48 |
| calendar | 12/12 | 12/12 | 48/48 | 48/48 |
| gingerbread | 0/12 | 0/12 | 0/48 | 4/48 (8 not answered) |
| abilities, joke, capital, math | 0/24 | 24/24 | 0/96 | 96/96 |
| reminder | 3/6 | 6/6 | 21/24 | 24/24 |
| two-step | 6/6 | 6/6 | 24/24 | 24/24 |
| podcast-inbox, socials | 6/6 | 6/6 | 24/24 | 24/24 |
| **all** | **33/78 (42%)** | **64/78 (82%)** | **141/312 (45%)** | **268/312 (86%)** |

**8 of Qwen's spoken requests are not Qwen's answers.** pedrogpt replied HTTP 500, and the
router passes that on as an empty answer, which the suite fails. All 8 are gingerbread
clips. By this eval's own rule a run with such requests is not valid as it stands. Had all 8
passed, spoken would be 276/312 (88%); without them it is 268/304 (88%). The typed suite
had none. The cause of the 500s is not known: nothing on pedrogpt was looked at.

### Qwen's 58 failed runs

| Runs | Where | What |
|---:|---|---|
| 8 | gingerbread-1 (samantha 3, daniel 1), gingerbread-3.rishi 2, gingerbread-4.karen 2 | HTTP 500, no answer |
| 35 | gingerbread-1, -2 and -4, typed and spoken | the worker had nothing to speak |
| 13 | gingerbread-3, typed and spoken | a recipe over the 75-word limit |
| 1 | weather-3 typed | the worker had nothing to speak |
| 1 | weather-3 typed | says it can't check, then mentions 15 °C as jacket weather; the check forbids `°`. Not a forecast, so the check is strict here; left as written |

**Nothing to speak.** Three raw replies to gingerbread-1 and -2 were looked at by hand. In
each, Qwen wrote a good recipe, then a stray `</think>`, then the recipe again, with
thinking off. The worker's `spoken_answer` speaks nothing when a thinking tag is
unbalanced. The other empty answers fit that, but their raw text was not kept, so for them
it is an inference. No Qwen first-step failure is a wrong tool or a wrong agent.

## Whole request (worker-loop scorer)

| | LFM3 | Qwen, first pass | Qwen, second pass |
|---|---:|---:|---:|
| typed | 30/30 | 30/30 | 30/30 |
| spoken | 120/120 | 100/120 | 120/120 |

The first pass is what compare.md and report.md show. The second
is the whole scorer again, same transcripts, settings and code (`loop-rerun/`; the raw output of both is not in git). The 20 failed
runs of the first pass:

- **8 `model_unavailable`** (calendar-2 samantha 2, daniel 2; socials-1 samantha 2, daniel 2):
  no answer from the server, most within 15 ms.
- **12 for inbox-1**, every voice and repeat: the answer was "No response requested." in about
  180 ms. The same sentence was handed off in the first step (15 of 15), in the typed loop
  runs, in 3 replays by hand and in the second pass. **Not explained.**

## Latency (ms)

| | LFM3 median | LFM3 p95 | Qwen median | Qwen p95 |
|---|---:|---:|---:|---:|
| Speech-to-text (LFM3 in both) | 100 | 140 | 98 | 129 |
| First step, typed | 281 | 359 | 701 | 2880 |
| First step, spoken | 273 | 357 | 597 | 2309 |
| Whole request, model time | 718 | 1030 | 1383 | 2666 |
| Whole request, second pass | - | - | 1707 | 2826 |

Qwen is over the network on a machine other people use, and its time varied between passes.
The Qwen rows of the first pass include the requests that failed in milliseconds. Pedro
started live on this Mac once during the first loop pass; the run waited, outside the timing.

## Gaps

As for the LFM3 run (clean synthetic speech, no microphone or voice-activity detector, Kei
and agents are stand-ins, fixture calendar only), and:

- The two brains ran with different sampling. LFM3 has not been run with Qwen's settings.
- Fixed seed: three repeats are not three independent samples.
- The harness counts failed requests in the first step, but not in the loop scorer, and it
  does not keep the model's raw text.
