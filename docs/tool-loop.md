# The bounded tool loop

An earlier version allowed one tool call per utterance: a model turn with two
calls was refused as `more_than_one_call`. That stopped requests that need more
than one step ("list my workflows and summarize my email", or a read whose result
decides the answer). The worker now runs a bounded loop in `Worker.handle`.

## Limits (owner decision)

| Limit | Default | Setting |
|---|---|---|
| Model steps per utterance | 4 | `routing.max_steps` (1 to 8) |
| Wall time per utterance | 10 s | `routing.reply_budget_s` |
| Calls per model turn | 4 | `catalog.MAX_CALLS_PER_TURN` |

At a limit Pedro stops and says "I ran out of steps for that." or "I ran out of
time for that.", then "So far:" and the worker-written results of the reads that
already ran. The model call is cancelled when the time budget runs out.

## One step

1. Ask the model: step 1 is the normal request (with the optional ask-first
   call); later steps send the history after the user message.
2. Reasoning goes through the reasoning adapter. The audit keeps only its length
   and digest; the text goes only to the conversation log, when
   `debug.conversation_log` is on. It is never spoken.
3. Agentware guardrails check the reply (below). A nudge spends a step.
4. No tool call: at step 1 this is the direct-answer branch (`no_tool_call`); at
   a later step the model's text is the final, spoken answer, bounded first:
   thinking blocks removed, control characters dropped, call-shaped text never
   spoken, capped like every result (512 bytes, ending on the last full sentence
   that fits, or in "..." when there is none). Without speakable text, the worker-written
   read results are spoken.
   A closing think tag with no opening one (qwen3.8-27b with thinking off) makes
   everything before it reasoning (Agentware 0.20's `implicit_open`). A second
   stray close, or an opening tag that never closes, leaves nothing to speak; a
   tool call in such a reply is refused (`malformed_reasoning`). A tool call written inside reasoning is not a
   call. With nothing at all to say, the result is `no_action` with no text and
   the LFM3 voice says "I didn't find anything to do for that." (The Moshi
   bridge says nothing for any `no_action`: Moshi handles chat.)
5. Every call is validated against the closed catalog. One invalid call refuses
   the whole turn before anything in it runs.
6. Each call, in order: the rate limit, then:
   - `delegate_task`: refused if a tool result came before it in this utterance;
     otherwise the hand-off is marked checked in the `StepEnforcer`, held
     for the owner's yes (`delegation-checks.md`), and the loop **ends**;
   - otherwise Kei authorizes it through the Agentware `PolicyEvaluator`. A
     denial stops the loop: no later call of the utterance runs;
   - a write is **held** with its read-back, and the loop pauses. The owner's yes
     runs it through the Confirmer, where the `StepEnforcer` requires the
     read-back and the confirmation;
   - a read runs, and its result goes back to the model as a tool message:
     `{"operation", "result" (at most 2000 characters), "untrusted": true}`.

The caller identity and session are built from config for every call, so a tool
result cannot change who the owner is or what policy applies. A result that
tells the model to hand something off is refused structurally: no hand-off
follows a tool result (`handoff_after_tool_result`). The checks that matched the
owner's words were removed in round 5 ([`delegation-checks.md`](delegation-checks.md)).

Resuming the model loop after a confirmed write is not implemented: the
confirmation can come from another process (`pedro-worker confirm`), and keeping
untrusted results around until then would store them. The confirmed write
finishes the utterance.

## Send it or drop it (Moshi mode)

`"routing": {"send_or_drop": true}` in the worker config, off by default;
`config.moshi.pedrogpt.example.json` has it on. Moshi makes small talk by itself, so without the
switch an answer without a tool call is never spoken, and a real request can end in silence.
With it, the model takes everything that the owner asks for, and Moshi keeps greetings, small
talk and reactions. Other people, stray sounds and half sentences get no answer from Pedro.

1. **The choice.** One small call to the same model answers JOB, ANSWER or DROP
   ([`evals/choice`](../evals/choice/README.md) measures it). When it is unclear whether
   something is a request, the model should take it.
   - DROP: no work call, no tool, silence (`dropped`).
   - No clear choice, an error or a timeout: nothing runs, also not later
     (`model_unavailable`). Pedro says once that the agent is down
     ([pedro-face.md](pedro-face.md)).
   - ANSWER: a question, how-to, a recipe, advice, a joke, a story. See below.
   - JOB: the loop above, and always a spoken answer.

   For JOB and ANSWER the worker tells the bridge at once (`RequestTaken` on the result socket),
   and Moshi goes quiet before the work starts ([pedro-face.md](pedro-face.md)).

   The work calls of a job have one more tool, `ask_owner`, and one more sentence in the
   system prompt: never make up a detail that a tool needs and the owner did not give. When the
   model asks, no other call of that reply runs, and Pedro says "I haven't done that yet." and
   the question. This needs no extra model call. It depends on the model: code cannot tell a
   made-up detail from a given one, and the read-back is still what protects a change.
2. **No tool call, and nothing has run.** The reply is not spoken, whatever it says. The model is
   asked once more, and a `grammar` limits that reply to one tool call, with no text before it.
   Beside `ask_owner` it can now pick `cannot_do`, which does nothing either. It is offered only
   here, because a first refusal is sometimes wrong.
   - a real tool: the loop goes on as usual, with Kei, the read-back and the yes;
   - `ask_owner`: the question, as above (`question`);
   - `cannot_do`: "I can't do that, so I did nothing.";
   - a call that is not valid: "I couldn't turn that into a safe request, so I did nothing.";
   - no call, or a server that ignores or rejects the limit: "That didn't work, and nothing was
     changed." There is no third call. A rejection is logged and counts as a failed model call.

   llama.cpp allows no `grammar` beside active tools, so the retry sends `tool_choice: none`. The
   tools are still in the prompt, and the call comes back as JSON text. The worker checks it like
   any other call, and refuses one that was copied from the transcript.

A guardrail nudge counts as the one retry. Every call is inside `reply_budget_s`.

**The choice has its own limit** (`src/pedro_worker/decider.py`), because Moshi is held silent
until it is made: `routing.decision_s`, 2 s. Recorded choices took 0.14 s, and 0.21 s at most.
One retry after an HTTP 5xx fits in the same limit. After a failure the limit is
`routing.decision_down_s`, 0.5 s without a retry, until a choice works again. One late call may
go on, only to notice that the model is back; its request is never run.

**An answer** (`src/pedro_worker/answers.py`) is one call without tools, so it reads nothing and
changes nothing, and it needs no yes. A tool call in the reply is ignored. The prompt asks for a
few short spoken sentences. A recipe comes in parts that end on a full step, and Pedro offers to
go on. The model is told that it can't see the weather, the news, the mail or anything else that
is happening now, and that it must say so. That depends on the model: code can't check a fact.
If the reply is empty, Pedro says "Sorry, I lost my train of thought. Could you ask me again?". If
the call fails or is late, the agent is down, as above.

So that "yes, go on" works, the worker remembers its last 6 answers, in memory only, for 10
minutes and for this Moshi session. The choice sees the last one, unless a job came after it.
Mail, calendar and other tool results are never in there.

Measured once, end to end (2026-12-06): 25 of 28 cases, 23 without it, and about 0.7 s more per
request ([summary](../evals/results/2026-12-06-e2e-send-or-drop/SUMMARY.md)). That run used
`tool_choice: required` for the retry. With the grammar it is 25 of 28 again, and a refusal that
took 4.3 s takes 0.67 s ([summary](../evals/results/2026-12-06-e2e-send-or-drop-grammar/SUMMARY.md)).
With `ask_owner` in the first work call it is 25 of 28 too, and Pedro asked nothing. None of those
cases lacks a detail, so they do not show whether Qwen asks when one is missing
([summary](../evals/results/2026-12-07-e2e-send-or-drop-ask/SUMMARY.md)).

Those runs had another split: general questions and jokes were Moshi's.

**Limits.** A request that was misheard can be dropped, and is then still lost. The worker does
not remember jobs, so the owner answers a question about one by saying the whole request again;
a bare "yes" or "the first one" will probably be dropped. After a read has run, the model's own text is still the answer. The LFM3 voice refuses the switch
(nobody else would answer chat).

<a id="one-voice"></a>**With `one_voice` too, there is no Moshi** (off by default,
[pedro-face.md](pedro-face.md#one-voice-without-moshi)). The choice then has a fourth word, CHAT, and
its own prompt, examples and grammar; those of the Moshi mode are unchanged. CHAT is small talk with
Pedro: the answer call above, with a note that asks for one or two short sentences. DROP now only
means that a phrase is not for Pedro. When the model is not sure, it should drop, except for a
whole question or instruction. While the assistant works on an email, the prompt for CHAT and
ANSWER also says that none of it has been seen. That depends on the model; code only makes sure
that the email's text is never in the prompt.

**With `assistant` too, email goes to Pi.** Everything above stays the same, but a job has
`ask_assistant` in place of `read_email_summary`. It takes no words: the worker sends the owner's
own to the assistant in its sandbox, the whole phrase, and no other call beside it runs. When the
phrase asks for something else too (`rest`, or another call beside it), Pedro says after the answer
that this was only the email part. If Pi proposes a change for such a phrase, it is not held, and
Pedro asks for one thing at a time. Pi's answer is checked and spoken, or its proposed change is authorized and held. The model
never sees the answer, so a follow-up about it can be missed. When Pi has begun, the worker sends `RequestHandedOver`
on the result socket, and Pedro says "Let me look at your email." ([pedro-face.md](pedro-face.md)).
The worker goes on with other phrases while Pi works, and a second email request hears "I'm still on the last one." A scheduled
email summary goes to Pi as well; the scheduled calendar stays in the worker.

**With `routing.web_to_assistant` too, Pi also searches the web** (default: off). The choice then
has two more words. `WEB` is something that must be looked up now, such as the weather, news, prices
or opening hours. `MORE` is the same, but the phrase only makes sense after an earlier question
("and tomorrow?"). What the model knows stays `ANSWER`, because that is faster. The sandbox needs
[the search provider](openshell.md), or its web tool answers with made-up results.

- **Nothing private goes along.** A web request is built by `Assistant.web_request`, which takes no
  history and no reminders. The sandbox allows the web only then, and one run uses the web or email,
  never both. Pi gets the owner's words. With `MORE` it also gets the owner's earlier web questions
  (`Talk.web_before`), never anything else.
- **When it is not certain, Pedro asks** for the whole question: there was no web question in the
  last 10 minutes, or an email, a job or another question came after it.
- **Email and the web in one phrase** is a job: Pi does the email part only, and Pedro says so.
- **The web is untrusted.** The answer has the same checks as Pi's other answers, and of a link only
  the site's name is spoken. A web request cannot propose a change or save a draft. Its answer is
  not remembered: neither the model nor a later email request sees it.
- Pedro says "Let me look that up." when Pi has begun, and chat goes on meanwhile. One Pi does both,
  so a second request for email or the web hears "I'm still on the last one."

What remains: the owner's own words go to the search provider, also when they repeat something
from an email. [The eval](../evals/to_web/README.md) measures the choice.

## What is stored

With `debug.conversation_log` off, the default, no conversation text is in any log:

| Where | What it has |
|---|---|
| `audit_log` | operations, decisions, reasons, times, and digests of arguments and reasoning |
| What the worker, the bridge and the voice print | states, error types and where they happened, never an error's own text |
| The terminal of the client | the You, Pedro and Moshi lines: shown, not saved |
| The assistant's sandbox | nothing: its log is removed unread after every run and at the worker's start |

Some text is stored because Pedro needs it to work. The store (`state_db`, `0600`) has reminders,
a change that waits for your yes, and a scheduled answer until you have heard it. A change or an
answer is overwritten when it is deleted; a reminder stays after it was said. A draft you asked
for is a file in `drafts_dir`. Speech is made in a temporary `0700` folder, which is removed at once.

A digest is not secret. The one of the arguments is a plain SHA-256, so somebody who has the audit
log can try likely reminders until one matches.

## The conversation log, for debugging

`"debug": {"conversation_log": true}` in the worker config turns it on, and `transcript_log` says
where it goes (the file is `0600`, its directory `0700`). It is the only switch, for the worker, the
front end and the assistant's sandbox. It also allows whole tracebacks and `--debug-reasoning`.
JSON Lines, all records of an utterance sharing its
`correlation_id`, in order:

| `kind` | Fields |
|---|---|
| `utterance` | `text` (what was heard), `speaker` (`owner`), `session_id`, `seq` |
| `send_or_drop` | `choice` (`JOB`, `ANSWER`, `DROP`, `FAILED`), `ms` |
| `model` | `step`, `reasoning`, `content`, `tool_calls` (raw model reply), `finish_reason`, `completion_tokens` |
| `tool_args` | `step`, `call_index`, `operation`, `args` (validated) |
| `tool_call` | `step`, `call_index`, `operation`, `outcome`, `reason`, `decision` |
| `tool_result` | `step`, `operation`, `result` (a read's worker-written text) |
| `assistant_request` | `request`: what Pi is sent |
| `assistant_result`, `assistant_failed` | `result` or `reason`, `started`, `ms`, `late` (it came after the deadline and was not used) |
| `assistant_ready`, `assistant_not_ready` | at the worker's start: `started`, `ms`, and the `reason` when it is not |
| `answer` | `outcome`, `reason` (`direct_answer`, `final_answer`, `out_of_steps`, ...), `text` (spoken), `written_by`: the model, `pi`, or `fixed` for the worker's own sentences |

The front end writes to the same file, under a lock: `pedro-voice`, and in Moshi mode the bridge
(with `--voice-config`). Each spoken line has a `speaker`, and `started` and `ended` times in
Moshi mode:

| `kind` | Fields |
|---|---|
| `voice_heard` | `speaker` (`owner`: anyone at the mic), `text`, `stt_ms`, `session_id`, `seq`. The worker's `utterance` with the same `session_id` and `seq` has the `correlation_id` |
| `voice_moshi` | `speaker` (`moshi`), `text` as its server sends it, `heard`: `heard`, `held` or `muted`. No `correlation_id`. The times are right to a few tenths of a second, and "heard" means that the sound was sent to the client |
| `voice_spoken` | `speaker` (`pedro`), `voice` (`lfm3`), `written_by` (`worker`: see its `answer`; `fixed`; `reminder`), `text`, `played` (false: cut short or not played), `tts_ms`, `play_ms`. Started and ended are the sound itself |
| `voice_private` | `speaker` (`pedro to moshi`), `text`, `heard` (`private`: the owner did not hear it), `outcome` (Moshi began to speak, did not, or the owner spoke) |
| `voice_result`, `voice_approval`, `voice_notification` | what arrived from the worker, and each step of a read-back |

The times of one email request, in order: `voice_heard` `ended` (the end of speech),
`send_or_drop` and then `model` (the decision, and that it is Pi's), `assistant_result` `started`
and its own `ts` (Pi started and ended; the sandbox's start and the copy of its logs are in it),
and `voice_spoken` `started` (the first sound of the answer).

To read it as a conversation, with a mark where two voices overlapped:
`python src/pedro_voice/summary.py <log>`. That file uses only the standard library.

It holds private content (what was said, email summaries): keep it on the
owner's machine and out of commits.

## Audit

One entry per tool call (`step`, `call_index`, decision, outcome) and one per
utterance (`step` and `call_index` empty), linked by `correlation_id`. The
existing fields are unchanged; neither entry holds arguments, results or
reasoning text.

## Agentware guardrails

From `haikeilabs.agentware.middleware.guardrails` 0.20.0 (`pedro_worker/guardrails.py`):

- `ResponseValidator.validate_tool_calls`: a call to a tool outside the catalog
  gets Agentware's `unknown_tool_nudge`, and the loop asks again.
- `ResponseValidator.validate_text_response`: only when the reply text looks like
  a tool call. A rescued call goes through the same catalog and checks. Plain
  text is an answer and is never retried. Call-shaped text copied from the
  transcript (an injected call read back) is not rescued.
- `ErrorTracker`: nudges per session and tool, without arguments; at 3 in 5
  minutes (`routing.max_model_errors`, `routing.error_window_minutes`) no more
  nudges, and the catalog refuses the reply. The tracker prunes only past its
  threshold, so the worker forgets a key whose newest error left the window.
- `StepEnforcer`: writes need `read_back` and `owner_confirmed`; `delegate_task`
  needs `handoff_checked`.

## Why not `run_inference()`

Agentware's `middleware/inference.py` `run_inference()` was read and does not
fit, so the loop is written in the worker:

- it never executes a tool: it returns the first valid reply, so it is not a
  tool loop;
- its backend call `client.complete(messages, tools=...)` sends no sampling;
- with a validator, every plain-text reply is retried until
  `RetriesExhaustedError`, but a text answer is valid for Pedro;
- its error tracker records a validation failure under tool `""` and resets on every success, so per-tool
  thresholds never build up.

## Measured (LFM3, `lfm3-audio-2b`, local, 2026-12-04)

Routing suite (step 1, `PEDRO_ROUTING=worker`): 69/75 (92%) with and without
guardrails, the same as before the loop. A live loop on the same server:
two-step reads (call, then a spoken answer) take 400 to 700 ms, a direct answer
about 200 ms. See `evals/results/2026-12-04-lfm3-audio-2b-round4/SUMMARY.md`.
