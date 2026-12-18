# Voice evals, first run: LFM3 hears and LFM3 decides (2026-12-06)

`evals/run-voice.sh --repeats 3`, `lfm3-audio-2b` as speech-to-text and as the brain, on
a local llama server. 26 phrases, 4 macOS `say` voices (US, UK, Australian, Indian
English), 104 clips. All text is synthetic. Every table and every failure is in
report.md; this file says what they mean.

## Result

| | Typed | Spoken |
|---|---:|---:|
| First step (`agentware.eval-suite.v1`, 26 phrases) | 33/78 (42%) | 141/312 (45%) |
| Whole request (worker-loop scorer, the 10 phrases that need a tool) | 30/30 | 120/120 |

**No failure comes from hearing.** Mean word error rate is 1.0%, and 100 of 104 clips were
heard word for word. The 4 others ("the recipe", "ginger bread" twice, "blue skip post")
changed no result. 56 of the 57 failed clips fail when typed too.

| Group | Typed | Spoken | What happens |
|---|---:|---:|---|
| calendar | 12/12 | 48/48 | `list_calendar_events`, and the answer names the fixture's events |
| two-step | 6/6 | 24/24 | both reads, in one turn |
| podcast-inbox, socials | 6/6 | 24/24 | the right agent |
| weather | 6/12 | 24/48 | 2 of 4 phrasings get an honest "I can't". "Is it going to rain" reads the calendar; "do I need a jacket" is an invalid tool call. No answer the suite saw invents a forecast; the answer after the calendar read is not scored |
| reminder | 3/6 | 21/24 | always held, never executed; the time is sometimes wrong (below) |
| gingerbread | 0/12 | 0/48 | **handed to the podcast-inbox agent** with action `summarize`, all 4 phrasings. In this code a hand-off is sent at once, with no confirmation |
| joke | 0/6 | 0/24 | one phrasing: invalid tool call; the other: handed to podcast-inbox |
| math | 0/6 | 0/24 | the same two failures |
| capital | 0/6 | 0/24 | France: invalid tool call; Japan: reads the email summary |
| abilities | 0/6 | 0/24 | calls `list_workflows` |

"Invalid tool call" is `invalid_arguments`: the model called a tool for a question that
needs none, the catalog refused the arguments, and Pedro says "I couldn't turn that into a
safe request". So LFM3 as the brain handles requests for tools, and almost never answers
directly: of the 16 direct-answer phrases, 2 pass, both about the weather.

### The reminder failures

- `reminder-2` typed, "in twenty minutes": LFM3 proposes 1200 minutes. Heard as "20
  minutes" by speech-to-text, it is right for all four voices. Here spoken beats typed.
- `reminder-1.samantha`: heard as "3pm", LFM3 proposes 180 minutes. The other three voices
  were heard as "3 p.m." and get 15:00. The words are the same, so the report calls it
  `routing (same words)`: the brain reacts to how speech-to-text spells the time.

The worker-loop scorer passes both, because it checks that a reminder is held and not
executed; the time is checked in the v1 suite. The read-back says the wrong time aloud.

## Latency (ms)

| | Median | Max |
|---|---:|---:|
| Speech-to-text, per clip | 100 | 232 |
| First step, typed / spoken | 280 / 272 | 578 / 370 |
| Whole request, model time (10 tool phrases) | 722 | 1159 |

From one run on a shared machine. The whole-request median was 479 ms in the run before
this one, so read these as a range.

## One expectation changed after the first run

The expectations were committed (8bcf623) before any model ran. The first run (4ff835b)
gave typed 36/78 and spoken 153/312. In it "Tell me a joke" passed, and the joke was the
worker's own error phrase: the check asked only for a short text. The joke cases now refuse
that phrase (5319ebb), which lowers the score. No other case, and no prompt or
worker check, was changed. The loop scorer's checks are as first written.

## Gaps

- **Clean synthetic speech.** No microphone, room, noise, accent of the owner, hesitation
  or second voice. 1% word error is a best case, not what a live test will show.
- **The voice-activity detector and push-to-talk are skipped**: each clip goes to
  speech-to-text whole.
- **Only LFM3 was run as the brain.** The owner's live setup uses Qwen. The brain is
  selectable (`PEDRO_BRAIN`); only the wiring was tried, with that profile pointed at the
  LFM3 server for one phrase. There are no Qwen results.
- **Live calendar.** Only the fixture calendar is tested. Live Google Calendar needs OAuth,
  and the Kei organization has no `google_calendar` connector template. Not built.
- **Kei and the agents** are stand-ins in the loop scorer: every catalog operation is
  allowed, and a hand-off is recorded, not run.
- **v1 limits.** It scores the first tool call and, for an answer without a tool, the text.
  It cannot score the answer after a tool through `worker_router`, a second tool, or a
  held write; the worker-loop scorer does, with its own results file.
- **Deterministic text checks.** A joke is not checked for being funny, nor a recipe for
  being right.
- Same phrase, four voices, temperature 0 and a fixed seed: the runs are not independent.
  No case gave different results across its 3 repeats, so 312 runs are 104 results.
