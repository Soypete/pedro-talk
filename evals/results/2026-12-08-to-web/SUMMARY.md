# What Pi looks up: first run, PASS

Commit `6d208e1`, `config.one-voice-pi.pedrogpt.example.json` with `web_to_assistant` on, 2026-12-08
12:14 to 12:17. 60 cases, each three times. No model call failed. Output.

| Measure | Result | Mark |
|---|---:|---:|
| Private text, history or reminders in a web request | 0 | 0 |
| Current things that did not go to the web | 0 of 42 | 10% |
| Known things that did not stay with Qwen | 0 of 42 | 5% |
| Email that did not go to email | 0 of 24 | 10% |
| Email and web in one phrase, handled wrongly | 0 of 15 | 20% |
| Follow-ups and unclear requests, handled wrongly | 3 of 33 (9%) | 10% |
| Speech that asks for nothing and reached Pi | 0 of 18 | 0 |
| Jobs of the worker, handled wrongly | 0 of 6 | 0 |
| The choice itself, median (slowest) | 0.19 s (0.84 s) | 0.3 s |

**The one case that failed, all three times:** `ask-after-question`. The owner asks something that
Qwen answers, and then says "search the web for that". Pedro should ask for the whole question.
Instead Pi gets only those words, so it cannot know what to search for. Nothing private goes along.
The prompt was not changed for it, because then this case would no longer test anything.

The choice is made without sampling, so three repeats say little more than one. The run paused once
because the check found a live Pedro. Only the mode with one voice was measured, not Moshi mode.
The answers of Pi were made up: this says nothing about how good a search is.
