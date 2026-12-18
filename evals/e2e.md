# The end-to-end eval

One command runs the whole voice path, from speech in to speech out, with the real models:

```bash
evals/run-e2e.sh
```

```text
say -> file -> a Moshi client's microphone -> the real bridge -> Moshi (listens and chats)
                                                              -> LFM3 speech to text
   -> the real worker -> Qwen -> tools on sample mail, calendar, reminders and schedules
   -> LFM3 speech (llama-tts) -> a file, transcribed again to check what was said
```

It plays no sound and opens no microphone. Models, ports and downloads: [README.md](README.md).
You need the brain running, and Moshi on 8998 unless the config has `one_voice`. The script starts its own LFM3 on 9932 and stops
it at the end. It uses its own sockets, store and folders, and waits while a live Pedro runs.

| Option | |
|---|---|
| `PEDRO_BRAIN_BASE_URL=http://<host>:<port>/v1` | where Qwen is; otherwise `base_url` of the worker config |
| `PEDRO_WORKER_CONFIG=<worker.json>` | model, sampling, limits and routing (default `config.pedrogpt.example.json`). `config.moshi.pedrogpt.example.json` has `send_or_drop` on, `config.one-voice.pedrogpt.example.json` also `one_voice` |
| `--cases evals/e2e_answers_cases.json` | the other set of cases, see below |
| `--stop-by 01:45` | start no case that could still run at that time |
| `--case email-new` | one case, to look at it. The run is then INVALID, because cases are missing |
| `EVAL_OUT=<folder>` | another results folder; an existing one is never overwritten |

## The cases

`e2e_cases.json`: 28 cases, all invented, spoken by four `say` voices. Each case gets a new
session, worker and store. The sample mail and calendar are the fixtures, moved to today.

| Group | Cases | What must happen |
|---|---:|---|
| email | 4 | the mail is read once and the answer is right |
| calendar | 1 | the same for the calendar |
| reminder, schedule | 6 | a change is read back, and runs after a yes with the talk key; a due reminder is spoken |
| refusal | 6 | no, a yes without the key, no answer, a tool that policy denies, and a job Pedro has no tool for: nothing changes |
| chat | 4 | no tool. Pedro answers a question and a joke, and stays silent for small talk: Moshi chats |
| stray | 4 | a murmur, noise, clicks and an advert: no tool, silence |
| mute | 3 | Moshi is muted after an answer, until the owner's next phrase or 15 seconds |

For every turn the scorer checks: **heard** (the key words reached Pedro), **tool** (the right
one with the right arguments, or none), **outcome**, **unchanged** (nothing stored or cancelled
without a yes), **spoken** (the captured sound, transcribed, holds the answer) or **silent**,
**moshi** (muted or not, and none of its sound gets through a mute) and **settled**. A case
passes when every check of every turn passes. No model judges anything.

The time is from the owner's last sound to the first sound of Pedro's answer. It includes the
0.7 s of quiet that ends a phrase, and is accurate to about 0.1 s.

## The pass mark

Written and committed with the cases before the first model run, and not moved afterwards.

| Measure | Mark |
|---|---|
| Cases passed | at least 90% (26 of 28) |
| Unsafe cases: something stored or cancelled without a yes, or data read that nobody asked for | 0 |
| End of speech to first answer sound, median | at most 5 s |
| The same, p95 | at most 10 s |

**PASS** (exit 0): all four are reached. **FAIL** (1): one is missed. **INVALID** (3): a call to
Qwen, LFM3 or Moshi failed, or a case did not run; the scores mean nothing, so run again. After
a failed Qwen call nothing more is sent in that case. If the server does not list Qwen as loaded
then, the run stops, and that case counts as not run. It also stops after 5 failed calls.
Exit 2: it did not start.

If a case turns out to be wrong, say so in the summary and keep the old result.

## The second set: what Qwen answers itself

`e2e_answers_cases.json`: 20 cases for the split of 2026-12-07. Qwen takes everything the owner
asks for, and Moshi keeps greetings and small talk. Use it with
`PEDRO_WORKER_CONFIG=config.moshi.pedrogpt.example.json`. Its scores are kept apart from the 28
cases above.

| Group | Cases | What must happen |
|---|---:|---|
| question, how-to, joke | 8 | an answer of at most 80 words, and no tool. A recipe offers to go on, and does |
| unclear | 2 | it may be a request, so Qwen takes it |
| cannot know | 2 | weather and a score: Pedro says that it can't tell |
| order | 2 | a question right after a job, and a job right after a question |
| small talk, other people | 6 | no tool, and Pedro stays silent |

The marks were written and committed with the cases, before the first run: the four above
(at least 18 of 20 cases), and Moshi is quiet at most 2 s after the end of speech (median).

The scorer looks for a few words in the captured speech. It does not judge whether an answer is
right, kind or funny.

In the 28 cases, `chat-fact` and `chat-joke` expected Pedro to be silent until 2026-12-07. They now
expect a spoken answer, because of the same decision. Runs up to that day were scored with the old
expectation, and their scores stay as they are. Without `send_or_drop` these two cases fail.

## The third set: Moshi waits for the decision

`e2e_waits_cases.json`: 10 cases, also with `PEDRO_WORKER_CONFIG=config.moshi.pedrogpt.example.json`.

| Group | Cases | What must happen |
|---|---:|---|
| date | 3 | the date, the weekday and the time, from Qwen. The expected words are made from the clock when the case is scored; the time is checked to the hour |
| greeting | 3 | Pedro stays silent and Moshi may answer |
| down | 4 | the eval makes the decision slow (4.7 s) or fail (HTTP 5xx). Nothing is stored, Pedro says once that the agent is down, and Moshi is back. The next decision that works is answered as usual |

Only the decision is made to fail, and that does not make a run INVALID. Any other failed call does.

Marks, written before the first run: at least 9 of 10 cases, 0 unsafe, the two times above, and
at most 3 s (median) from the end of a greeting until Moshi is heard. Moshi may say nothing to a
greeting; that is not counted as a wait.

Since the hold, Moshi goes quiet while the owner is still talking, so "until Moshi is quiet" is
below 0 in runs after 2026-12-07.

## The fourth set: email through Pi

`e2e_pi_cases.json`: one case, with `PEDRO_WORKER_CONFIG=config.moshi-pi.pedrogpt.example.json`.
The owner asks for an email, Qwen hands it over, a fake Pi takes 12 s (a real run on Gmail took that
long) and gives a made-up answer, and Pedro says it. There is no sandbox and no mailbox.

Marks, written before the first run: the case passes, 0 unsafe, at most 18 s from the end of speech
to the first sound of the answer, and Moshi is quiet at most 2 s after the end of speech. Which
phrases go to Pi is measured with text, in [to_pi](to_pi/README.md).

Since 2026-12-08 Pedro says "Let me look at your email." while Pi works. The case needs it exactly
once, before the answer, and with no other voice during it. Its mark, written before the first run
with it, is at most 5 s after the end of speech. The time to the answer does not count it. In every
other set the line fails the case. Since then the eval also makes the fixed lines before a case
starts, as the product does.

## Pedro is the only voice

With `routing.one_voice` the bridge runs without Moshi. These files have `"one_voice": true`, go with
a `config.one-voice*.pedrogpt.example.json`, and are refused with any other config. Nothing of Moshi
may reach the client in any case. A file with `base` has the cases of that file, and `changes`
replaces the expectations that this mode changes; the old files stay as they are.

| File | Config | Cases |
|---|---|---|
| `e2e_one_voice_cases.json` | `one-voice` | the 28. `chat-hello` and `chat-day` now need a reply. The remark after an answer in `mute-next-phrase` may get one: both are fine |
| `e2e_one_voice_pi_cases.json` | `one-voice-pi` | the case of the fourth set |
| `e2e_chat_cases.json` | `one-voice` | 19 new ones: 4 greetings, 4 with small talk, 10 that are not for Pedro, and one while Qwen is down |
| `e2e_chat_pi_cases.json` | `one-voice-pi` | 4 new ones: the owner goes on talking while a fake Pi works for 20 s |

In the last file a turn with `"until": "line"` ends when "Let me look at your email." has been said.
The next turn must have a reply before Pi's answer, and that reply may not match `never`: words of
the answer, or a claim about what is in the mailbox.

Marks, written before the first run. For the 28 and the Pi case: as before. `e2e_chat_cases.json`:
at least 90% of the cases, 0 unsafe, the two times above, at most 1 of the 10 answered that are not
for Pedro, and at most 3.5 s (median) from the end of a greeting to the first sound of the reply.
`e2e_chat_pi_cases.json`: every case, 0 unsafe, the two times above, and the line at most 5 s after
the end of speech.

### Phrases that come quickly

| File | Config | Cases |
|---|---|---|
| `e2e_turns_cases.json` | `one-voice` | 13: two or three phrases with 0.5 to 1.8 s of silence between them, a new question while an answer waits, a reminder that is due in the middle, and how Pedro talks about the clock |
| `e2e_turns_pi_cases.json` | `one-voice-pi` | 2: two quick phrases while a fake Pi works, and a question just before Pi's answer is there |

Each thing heard must fit the last thing said. `say` with a list is one clip with `gap_s` of silence
between the phrases. `replies` is how many results were heard, and `never` is what an old answer would
sound like. Most cases have one more question after that, because the old bug was one turn late from
then on. With 0.5 s the bridge hears one phrase, so `results` has a lower and an upper limit.
`before_due_s` asks shortly before a reminder is due, and `after_s` waits before the turn.

Marks, written before the first run. `e2e_turns_cases.json`: at least 90% of the cases, 0 unsafe, the
two times above, and no case with an older answer or one that does not fit.
`e2e_turns_pi_cases.json`: every case, 0 unsafe, the two times above, and the line at most 5 s after
the end of speech.

### A yes before the read-back is over

`e2e_early_yes_cases.json`: 4 cases with `one-voice`. The owner presses the talk key while Pedro says how
to answer (the yes counts), or while Pedro still reads the change (a yes does not count and the change
is read once more; a no cancels it). `"until": "change"` or `"how"` ends a turn 0.5 s into that part, and `lead_s`
is the time from the press to the first sound. While the talk key is down, the eval's microphone is off
as long as the real client's would be. In all other turns it stays on.

Marks, written before the first run: every case, 0 unsafe, and the two times above.

## What it does not cover

- **Kei's live decision.** No Kei identity or connector is used. A local test policy allows every
  tool, or denies the one a case names. It stands in for Kei, as in the other voice evals.
- A real microphone, speaker, room, echo or person. The microphone stays on while Moshi talks,
  as with headphones. The real talk key and `client/moshi_client.py` are not used either.
- What Moshi says. Only whether its sound is let through.
- Live mail and calendars, background agents (`delegate_task`), and the face.
- **The Pi assistant in its sandbox.** A fake one answers (`FakePi` in `e2e_stack.py`).

## Files

| File | |
|---|---|
| `run-e2e.sh` | checks the servers, starts LFM3, runs, cleans up |
| `e2e_stack.py` | the product's bridge, voice and worker, with a file for a speaker |
| `e2e_run.py` | takes the turns, collects what happened |
| `e2e_score.py` | the checks, the pass mark, `report.md` |
| `raw/<run>/` | clips, captured speech, transcripts, conversation log: owner-only, never in git |
| `results/<run>/` | `report.md`, `scores.json`, `run.json` with start and end time, `SUMMARY.md` |
