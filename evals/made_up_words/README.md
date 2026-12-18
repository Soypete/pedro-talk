# Does LFM3 hear words that nobody said?

In a live test a phrase of 0.6 s came before Pedro had made any sound, and it is not certain that
anybody said it. `measure.py` makes breaths, clicks, room noise, a hum and the last 0.3 to 0.8 s of a
sentence, at three levels, and sends what the bridge would send to LFM3. Real short phrases are the
comparison: a check that stops the first must let these through. Everything is synthetic.

Start LFM3 on 9932 as `evals/run-e2e.sh` does, never 9931, and then:

```sh
uv run python evals/made_up_words/measure.py --stt-url http://127.0.0.1:9932 --out evals/raw/made-up-words
```

There is no mark. The numbers decide whether a check is needed, and it must come from the sound
(length, level, confidence), not from a list of words.
