# A yes before the read-back is over

Commit `8b7cc6b`, marks written before the first run. Each case ran once.

| Run | Cases | Verdict |
|---|---:|---|
| `2026-12-08-e2e-early-yes` | 3/4 | FAIL, the mark is every case |
| `2026-12-08-e2e-one-voice-run3` | 27/28 | PASS. `schedule-cancel` fails, as in the earlier runs |
| `2026-12-08-e2e-turns-run2` | 13/13 | PASS, no older answer |

`no-in-change` failed: a "No." 0.3 s after the press, while Pedro still read the change, lost its
beginning. LFM3 heard something else, so it was not a no, and the change was read once more. Nothing was saved. A press
during the change counts only after 0.3 s, so that a tap does not cut Pedro off, and the mic
opens after that. In the second part of the read-back the press counts at once, and a yes 0.2 s after it was heard.

The run of the 28 paused while the owner used Pedro.
