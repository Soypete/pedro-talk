# One voice, after the fix for quick phrases

Commit `a4994a2`. Qwen stayed up, and no call failed.

| Run | Cases | Verdict |
|---|---:|---|
| `2026-12-08-e2e-chat-run2` | 19/19 | PASS. Reply to a greeting after 2.8 s (median), 0 of 10 answered that are not for Pedro |
| `2026-12-08-e2e-chat-pi-run2` | 4/4 | PASS, 3/4 before |
| `2026-12-08-e2e-one-voice-run2` | 26/28 | PASS, 27/28 before |
| `2026-12-08-e2e-one-voice-pi-run2` | 1/1 | PASS |

The two that failed in the 28:

- `schedule-cancel`, as in the earlier runs: LFM3 hears "Pencil workflow number one". The workflow was
  still cancelled after a yes.
- `reminder-no-answer`: the sentence at the end of the 10 seconds was changed on purpose, and the case
  still expected the old one. The case is corrected, and the same recording passes with it. The
  report is left as it was.

`pi-chat-guess` failed before the fix and passes now. The choice prompt has got a new example of the
same kind since then (a remark about an open request, with other words), so this is not an independent check.

Text, 3 times each: `chat`, `new`, `date` and `heldout` without a mistake. `tune` takes 6 of 111 phrases
that are not for Pedro (`t-noise-1` and `t-fragment-6`, each time), as before. Medians 158 to 178 ms.
