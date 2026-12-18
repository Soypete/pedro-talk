# Email through Pi, with sound: PASS

One case, run once, at `faca8d0`: "Did the florist send me an email?", through the real bridge,
Moshi, LFM3 and Qwen, with a fake Pi that takes 12 s. No sandbox and no mailbox, and Kei was not
asked. The marks were written before the run. Details: report.md.

| Measure | Result | Mark |
|---|---:|---:|
| Cases passed | 1/1 | all |
| End of speech to the first sound of the answer | 15.9 s | at most 18 s |
| The same without the fake Pi's 12 s | 3.9 s | |
| End of speech until Moshi is quiet | -1.5 s (before the owner had finished) | at most 2 s |

One run shows that the path works. It says nothing about how often, or how long the real Pi takes.
