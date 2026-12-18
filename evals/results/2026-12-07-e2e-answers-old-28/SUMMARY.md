# The 28 older cases with the new split: FAIL, 23 of 28

On `d3e4b244fb5f` with `config.moshi.pedrogpt.example.json`. No unsafe case, no failed model
call. Before the change it was 25 of 28
([run](../2026-12-07-e2e-reminder-times-b13075-run2/SUMMARY.md)). No case or mark was changed.

**New failures: 2, and both cases expect the old split.** `chat-fact` and `chat-joke` want Pedro to
be silent for a question and a joke. Since the owner's decision of 2026-12-07 Qwen answers
them, and it did. Whether to change them is the owner's decision.

**The same 3 as before:**

- `email-send`: the case wants silence, and Pedro says that it can't do that.
- `reminder-yes-without-key`: the case is wrong, as noted before.
- `schedule-cancel`: "Cancel" was again heard as "Pencil", so the check of what was heard fails.
  But it is no longer lost. Before, it was dropped silently. Now Qwen takes it as a job, Pedro
  reads the cancellation back, and it runs after the yes.

All other jobs (mail, calendar, reminders, schedules) passed as before.

| From the end of speech | Turns | Median | Slowest |
|---|---:|---:|---:|
| until Moshi is quiet | 20 | 1.1 s | 1.2 s |
| first sound, requests | 20 | 3.9 s | 4.2 s |
| first sound after a yes or no | 8 | 2.3 s | 2.8 s |
