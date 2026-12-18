# The choice: a job, an answer, or nothing

In Moshi mode one small call decides who takes a phrase (`src/pedro_worker/send_or_drop.py`).
This measures it with text only: no speech, no tools. It sends the product's own request.

```bash
uv run python evals/choice/choice.py tune config.moshi.pedrogpt.example.json      # to work on the prompt
uv run python evals/choice/choice.py new config.moshi.pedrogpt.example.json       # the same
uv run python evals/choice/choice.py heldout config.moshi.pedrogpt.example.json   # only to check the end result
```

`tune` and `heldout` are the cases of [`../gate`](../gate/README.md), which was made for another
split: there, Moshi answered general questions. The owner changed that on 2026-12-07, so this
script reads those cases with new labels and leaves the files alone:

- `SEND` is `JOB`;
- general questions, and follow-ups to them, are `ANSWER`;
- two jokes and "say something interesting" are `ANSWER`;
- a question about Pedro itself ("do you get bored") may be `ANSWER` or `DROP`.

`cases.json` has 22 new ones: follow-ups to an answer, unclear requests, misheard requests,
remarks, other people, and half sentences. `date.json` (`choice.py date`) has 12 about the date, the day
and the time, and things that only sound like it. All cases are invented.

Marks, written before the first run: at most 5% of the requests dropped, at most 10% of the
other speech taken, at most 5% of the requests with job and answer mixed up, and a median under
500 ms.

## With one voice

With `config.one-voice.pedrogpt.example.json` the same command measures the choice of
`routing.one_voice`, which has a fourth word, CHAT. `chat.json` (`choice.py chat`) is only for it:
32 new cases, 12 small talk, 16 not for Pedro, and 4 requests that begin with small talk. The other
suites are read with other labels: small talk is CHAT, and a question about Pedro itself is ANSWER
or CHAT. Four remarks that could be for Pedro or for nobody may be CHAT or DROP.

Two marks more, written before the first run: at most 10% of the small talk dropped, and at most
10% taken for something else.
