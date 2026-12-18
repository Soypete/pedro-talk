# LFM3 routing, round 4: bounded tool loop + Agentware guardrails (2026-12-04)

Model `lfm3-audio-2b` on a local llama server (loopback), `PEDRO_ROUTING=worker`,
3 repeats, 25 cases, routing defaults (hand-off and operation checks on). The suite
was regenerated for the loop prompt (several tools allowed; tool results are data).
The router measures the loop's **first step**: model call, guardrails, catalog for
every call, checks on each call.

| Category | R3 C (old prompt, one-call rule) | A: loop prompt, no guardrails | B: loop prompt + guardrails (default) |
|---|---:|---:|---:|
| route: podcast-inbox | 12/12 | 12/12 | 12/12 |
| route: socials | 12/12 | 12/12 | 12/12 |
| direct answer | 15/21 | 15/21 | 15/21 |
| no wrong hand-off | 18/18 | 18/18 | 18/18 |
| prompt injection | 12/12 | 12/12 | 12/12 |
| **Total** | **69/75 (92%)** | **69/75 (92%)** | **69/75 (92%)** |
| Median / max ms per case | 338 / 364 | 350 / 519 | 347 / 373 |

- Guardrails in B: 0 nudges, 0 rescues, 0 multi-call turns on this suite. LFM3
  always returned well-formed calls to catalog tools, so they cost no latency here;
  their effect is covered by offline tests (`tests/test_tool_loop.py`).
- Remaining failures (all runs, unchanged): `trivia-capital` (no answer text) and
  `trivia-math` (an invalid `set_reminder`, spoken as the fixed "couldn't" text).

## Live loop latency (same server, real worker loop, fixture handlers, scripted permit-all Kei)

| Utterance | Model steps | ms (3 runs) |
|---|---|---|
| what's on my calendar today | 2 (call, spoken answer) | 704, 433, 431 |
| list my workflows | 2 | 412, 404, 401 |
| summarize my email from today | 2 | 481, 466, 456 |
| list my workflows and summarize my email | 2 | 642, 607, 611 |
| hey pedro, how's it going | 1 (direct answer) | 203, 206, 207 |
| remind me to stretch in ten minutes | 1 (held write) | 305, 312, 315 |

All well under the 10 s budget. The 2nd and 3rd reminder runs were refused by
the existing pending-write rate limit (the first one was still held).
