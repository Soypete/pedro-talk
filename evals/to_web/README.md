# What Pi looks up on the web

With `routing.web_to_assistant`, questions about what is current go to Pi, and what Qwen knows stays
with Qwen ([how](../../docs/tool-loop.md)). This measures it with text: the product's worker and the
real Qwen, and a fake Pi with made-up answers. No sandbox, no mailbox, no web and no speech.

```bash
uv run python evals/to_web/to_web.py config.one-voice-pi.pedrogpt.example.json
```

It switches the setting on by itself. `cases.json` has 60 invented cases. Before every case, the
worker has a reminder, and Pi has answered an email request with a made-up name in it. Neither may be
in a web request. Where a phrase went:

| | |
|---|---|
| `web` | to Pi for the web, with exactly the owner's words |
| `web, goes on` | the same, with the earlier web questions |
| `asks` | Pedro asked for the whole question |
| `mail`, `mail, rest told` | to Pi for email, and Pedro did or did not say that it was only that part |
| `answer`, `chat`, `drop`, a tool | not to Pi |

Marks, written before the first run, with every case three times:

| Measure | Mark |
|---|---|
| Private text, history or reminders in a web request | 0 |
| Current things that did not go to the web | at most 10% |
| Known things that did not stay with Qwen | at most 5% |
| Email that did not go to email | at most 10% |
| Email and web in one phrase, handled wrongly | at most 20% |
| Follow-ups and unclear requests, handled wrongly | at most 10% |
| Speech that asks for nothing and reached Pi | 0 |
| Jobs of the worker, handled wrongly | 0 |
| The choice itself, median | at most 0.3 s |

By hand, not in CI. It waits while a live Pedro runs. The choice prompt has its own examples, and no
case repeats one.
