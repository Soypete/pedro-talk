# What goes to Pi, first run: FAIL

`evals/to_pi/to_pi.py config.moshi-pi.pedrogpt.example.json 3` at `0e0ed8d`, on 2026-12-07, with
`qwen3.8-27b` and a fake Pi. 31 cases, three times each. The marks were written before the run.

| Measure | Wrong | Mark | |
|---|---:|---:|---|
| Email that did not reach Pi | 9/45 (20%) | at most 10% | **missed** |
| Other speech that reached Pi | 0/39 | 0 | met |
| Other speech handled wrongly | 0/39 | at most 10% | met |

| Group | Wrong | What happened |
|---|---:|---|
| email | 3/36 | `mail-says`, all three times: Pi got it, but Pedro also said "That's only the email part", which was not true |
| two requests | 6/9 | an email and a reminder in one phrase, in both orders: Qwen called only `set_reminder` |
| question, chat, worker | 0/39 | |
| follow-up (no mark) | 6/9 | "what did the second one say" got the same untrue sentence; "and from last week" was dropped |

In the six runs with a reminder the email half is lost, and the read-back of the reminder does not
say so. The sentence about the rest only exists for a phrase that goes to Pi.

The eval does not time single requests. The whole run took at most 3 min 17 s, with a pause while
Pedro was live.
