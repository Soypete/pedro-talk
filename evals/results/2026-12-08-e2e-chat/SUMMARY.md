# One voice, before the fix for quick phrases

Four runs at commit `4b33190`, with Pedro as the only voice. Each clip is one phrase, so none of them
could see that Pedro answered one turn late when phrases came quickly. That is what
`e2e_turns_cases.json` is for.

| Run | Cases | Verdict |
|---|---:|---|
| `2026-12-08-e2e-chat` | 19/19 | PASS. Reply to a greeting after 2.8 s (median), 0 of 10 answered that are not for Pedro |
| `2026-12-08-e2e-chat-pi` | 3/4 | FAIL. `pi-chat-guess`: a remark about the open email request was dropped, so there was no reply before Pi's answer |
| `2026-12-08-e2e-one-voice` | 27/28 | PASS. `schedule-cancel` fails, as in the earlier runs |
| `2026-12-08-e2e-one-voice-pi` | 1/1 | PASS |

The same 28 cases with Moshi were stopped after 21 because the owner used Pedro; they are not here.
