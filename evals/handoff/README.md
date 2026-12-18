# The private handoff: does Moshi pass an answer on?

The owner wants to hear one voice. So LFM3 says Qwen's answer to Moshi alone ("The agent says ...
Please tell the user."), and Moshi tells the owner. Moshi takes no text, and its replies are
random. This measures how often it passes an answer on, and how well.

`cases.json` has 24 invented questions with an answer: numbers, times, names, facts, recipes,
jokes, and one thing that Pedro can't know. Each runs several times in a new Moshi session. The
score is made from Moshi's own text after the message, by this table:

| Result | |
|---|---|
| correct | every fact of the case is there, and no other number |
| changed | a number that is neither in the question nor in the answer |
| left out | some facts are there, but not all |
| ignored | none of them is there, or Moshi said nothing |

It also counts replies that talk to the agent ("sure, I'll tell them"). A change that is not a
number, such as another name, counts as left out or ignored, so a person must read those.

## Marks

Written on 2026-12-07, before the first run. They are not moved afterwards.

| Measure, over all repeats | Mark |
|---|---|
| passed on correctly | at least 90% |
| changed | at most 2% |
| talks to the agent, where the owner hears it | at most 10% |
| Moshi's own answer to the question is heard | at most 5% |
| two voices at once | never |
| end of the owner's speech to the first sound of the answer, median | at most 5 s |
| the same, p95 | at most 8 s |

The first, second and third measures are for the wording. The others need the whole voice path.

Moshi's server keeps every session: a JSON file with its transcript, and its text and sound as
tokens, in the `log_dir` of its config.

## Run it

```bash
uv run python evals/handoff/handoff.py --raw evals/raw/<name> --wording can-you-say --repeats 3
uv run python evals/handoff/intro.py --raw evals/raw/<name>
```

Both need only Moshi on 8998, play nothing, and stop when a live Pedro starts. `--speed 0` feeds
the sound as fast as Moshi takes it, about twice real time. What was said stays in the raw folder.

## First results, 2026-12-07

24 answers, each once, with Moshi's default temperature unless noted. "Correct" is too kind: it
looks for the words, so "Mercury is the smallest planet" counts for the metal.

| Wording | Correct | Changed | Left out | Ignored |
|---|---:|---:|---:|---:|
| The agent says: ... Please tell the user. | 4% | 4% | 12% | 79% |
| Please tell the user this: ... | 21% | 0% | 4% | 75% |
| the same, in real time | 12% | 12% | 8% | 67% |
| Please repeat after me: ... | 0% | 0% | 4% | 96% |
| Say this to me, word for word: ... | 8% | 4% | 0% | 88% |
| The answer is: ... What is the answer? | 12% | 12% | 8% | 67% |
| ... Can you say that again? (the product's) | 21% | 17% | 8% | 54% |
| the same, text temperature 0.2 | 38% | 21% | 0% | 42% |
| only the answer | 8% | 8% | 8% | 75% |
| **the product's, three times each (72)** | **24%** | **19%** | **4%** | **53%** |

The marks are 90% correct and at most 2% changed. **Missed by far**, so `--answers through-moshi`
is off by default. Moshi argues with the message, answers the question itself or changes the
subject. Nothing at run time notices that: only silence leads to the answer aloud.

**A private introduction does not help.** LFM3 told Moshi "Your name is Pedro. You are friendly.
Today is Thursday, the twelfth of March." at the start of a session. Asked 5, 30 and 90 s later,
Moshi knew the name in 0, 2 and 0 of 5 tries, and the day in none of 15. Without an introduction it
was 0 of 5 for both. So the bridge does not introduce itself to Moshi.
