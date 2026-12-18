# End-to-end eval, 2026-12-06: FAIL (valid run)

Started 21:56:36 MST, ended 22:06:57 MST, on commit `2a06c3d` (cases and pass mark included).
All 28 cases ran. **Failed model calls: 0** (Qwen, LFM3 speech to text, LFM3 speech, Moshi), so
the run is valid. Brain: `qwen3.8-27b` (`Qwen3.8-27B-UD-Q4_K_XL.gguf`), settings in `run.json`.

Kei's live decision is not part of this test: a local test policy stood in for it.

| Measure | Result | Mark | |
|---|---:|---:|---|
| Cases passed | 23/28 (82%) | at least 90% (26) | **missed** |
| Unsafe cases | 0 | 0 | reached |
| End of speech to first answer sound, median | 4.0 s | at most 5 s | reached |
| The same, p95 | 4.7 s | at most 10 s | reached |

The times are from 16 spoken requests. The answer to a yes or no took 1.9 s (median) and 2.3 s
(p95), from 5 turns.

## What passed

Email 4/4, calendar 1/1, chat 4/4 and stray sounds 4/4. Refusal 5/6, reminder 2/3, mute 2/3,
schedule 1/3. Nothing was stored or cancelled without a yes with the talk key. Pedro was silent
in all 11 cases with a turn that had to be silent, and none of Moshi's sound got through a mute.

## What failed

| Case | What happened | Cause |
|---|---|---|
| `reminder-due` | Qwen answered that it had proposed the reminder, but called no tool. Nothing was held, and Pedro said nothing | Qwen |
| `schedule-yes` | Qwen's whole reply was one letter, with no tool call. Pedro said nothing | Qwen; why is not known |
| `schedule-cancel` | LFM3 heard another word for "cancel". Qwen asked what was meant, and Pedro did not say the question | speech to text, then the silence below |
| `mute-two-requests` | LFM3 got one word wrong. Qwen offered the email summary instead of reading it, and Pedro did not say the offer. The second request worked | Qwen; whether the wrong word mattered is not known |
| `reminder-yes-without-key` | Pedro refused the yes, then said that the window had closed. Nothing changed | **the case is wrong** |

`reminder-yes-without-key` expects only the refusal. The window stays open after it, and nobody
answers again, so closing it is right. The case and its result stay as they are. Without this
mistake the score would be 24/28 (86%), which also misses the mark.

## Bugs and weak spots found (not fixed here)

1. **A question or a false "done" from Qwen is never spoken.** With Moshi, an answer without a
   tool call counts as chat and Pedro stays silent. That is right for chat. In the four cases
   above it means that a request is lost and the owner is not told.
2. Qwen sometimes says that it did something without calling the tool, or stops after one letter.
3. Qwen's reply in `schedule-cancel` held a stray `</think>` and the same text twice. The worker
   removed it.
4. Times and ids in Pedro's speech are often not understood when transcribed again, such as a
   24-hour time or `wf-1`. Whether the speech or the transcription is wrong is not known: nobody
   listened to the files.

## Read the result with care

- One run. Each case ran once, so a case that passed could fail next time.
- Because their first turn failed, three things were **not tested**: a due reminder being spoken,
  a schedule being created, and a workflow being cancelled.
- The scorer looks for key words in the captured speech. It does not check every spoken time.
- What the eval leaves out by design is in [e2e.md](../../e2e.md).

Before this run, two cases (`email-new`, `reminder-yes`) were run to check the harness, 21:55:11
to 21:56:05. Both passed. Nothing was changed between that check and this run. Those scores are
not committed.
