# What goes to Pi

In Moshi mode with an assistant, only email goes to Pi ([how](../../docs/tool-loop.md)). This
measures it with text: the product's worker and the real Qwen, and a fake Pi that always gives the
same made-up answer. No sandbox, no mailbox and no speech.

```bash
uv run python evals/to_pi/to_pi.py config.moshi-pi.pedrogpt.example.json
```

`cases.json` has 36 invented cases: other ways to ask for email, email words in a question or in
chat, reminders about email, two requests in one phrase, and follow-ups to Pi's answer. With two
requests in one phrase Pi gets the whole phrase, so `pi` is the right place for it. Pedro must then
also say that only the email part was done: without that it counts as `pi, rest lost`. And when
he says so for a phrase with one request, it counts as `pi, rest made up`. Both are wrong.

Marks, written before the first run, with every case three times:

| Measure | Mark |
|---|---|
| Email that did not reach Pi (with the two-request phrases) | at most 10% |
| Other speech that reached Pi | 0 |
| Other speech handled wrongly | at most 10% |

The first run missed the first mark ([results](../results/2026-12-07-to-pi/SUMMARY.md)), and the
rule for two requests was changed because of it. The five cases whose id starts with `new-` were
written after that change and before the next run, so look at them separately. The marks are the same, and the
[second run](../results/2026-12-07-to-pi-run2/SUMMARY.md) reached them.

Follow-ups have no mark. Qwen must not see Pi's answer, so it cannot know what "the second one" is.
They only show how often that goes wrong.
