# What decides a hand-off

> **Not used by the demo.** This is the earlier mode with one agent for each job (`agents.json`,
> herdr). The demo asks one assistant: [tool-loop.md](tool-loop.md) and [openshell.md](openshell.md).

Up to round 4 the worker checked each proposal against the owner's words with
regular expressions (instructions in the request, too short, not the owner's own
words, unknown agent named, draft/read-only verbs; reminders needed a time, reads
needed email or calendar words). On a held-out suite written without seeing them,
these checks refused real requests and were judged overfit to the 25 eval cases.
The owner removed them on 2026-12-05 (round 5). Nothing in the worker matches the
owner's words any more.

What decides now, in order:

1. **Agentware guardrails** correct the model's reply (unknown tool nudge, rescue of
   call-shaped text, error thresholds); they allow nothing.
2. **Schemas** (`pedro_worker.catalog`): every call's arguments are validated.
   `delegate_task` takes `agent` (enum of registry agents), `request` (1..500
   printable characters, no URL) and `action` (enum of capabilities). An agent
   accepts only its own `capabilities` from `agents.json`:

   | Agent | Capabilities |
   |---|---|
   | podcast-inbox | `search`, `summarize` |
   | socials | `draft_post` |

   The tool description lists each agent's actions; the pair is enforced in code
   (`unsupported_action`). There is no `oneOf` in the schema: LFM3 answered every
   `delegate_task` with `{}` when it had one, and the local server does not enforce
   schemas.
3. **A hand-off never follows a tool result** in the same utterance
   (`handoff_after_tool_result`): data read during the loop cannot start an agent.
4. **Kei** authorizes every other operation; writes are read back and need the
   owner's yes. `delegate_task` is not sent to Kei by the worker.
5. **The owner's yes** (owner decision, 2026-12-06). Every hand-off is held and read
   back; see below.
6. **The agent's own skill and sandbox**: its CLIs, Kei policy on its tool calls
   ([agents/assistant](../agents/assistant/README.md)), read-only or draft-only by construction. This is the final limit
   on what a request can do.

## The spoken confirmation

`confirm` defaults to `true` when `agents.json` omits it, and is set to `true` for
`podcast-inbox` and `socials`. (`confirm: false` still exists for the herdr backend;
nothing shipped uses it.) It is the same path as reminders and workflows: the store
holds the call, `pedro_voice.approver` reads it back and takes the answer, and
`confirm_command` validates the held call again and runs it.

- **Read-back.** Code builds it from the validated call (`handlers.describe`): agent,
  action and the whole request. "Ask socials to draft a post about the Go meetup?", or,
  when the request does not start with the action, 'Ask podcast-inbox to search: "any
  guest emails"?'. A read-back over 300 characters is refused
  (`too_long_to_read_back`): the owner never approves words they did not hear.
- **Yes.** "Yes" with the talk key held, from the end of the request in the read-back until 10 s
  (by default) after Pedro has said how to answer, or the confirm key if one is configured. It applies to that held call, once.
- **Anything else sends nothing**, says so, and deletes the held call:

  | Answer | Pedro says |
  |---|---|
  | "no" | "Okay, I won't do that." |
  | silence until the window closes | "I didn't hear a yes in time, so nothing was changed." |
  | any other words in the window | "I didn't hear a clear yes, so I sent nothing." |
  | the read-back was interrupted twice before the end of the request | "I couldn't finish reading that back, so I did nothing." |

  A "yes" without the talk key sends nothing either, but keeps the call held: "Hold the
  talk key while you say yes. Nothing has changed yet."
- **While the agent works**, Pedro keeps listening. A second hand-off to a working agent
  is refused after its yes, and at most three agents work at once.
- **Both front ends.** The LFM3 loop and the Moshi bridge (`--voice-config`) use the same
  approver, store and talk key. In Moshi mode an answer is taken from the bridge's own
  speech-to-text and never reaches the worker; Moshi's conversation approves nothing.
  Ending the Moshi session drops a held hand-off.

## Known limits

- The model still proposes hand-offs it should not (table below). They are now a question
  the owner hears, not a running agent. A background voice can still make Pedro ask one.
- In the window, background speech on the open microphone counts as an unclear answer and
  cancels the hand-off. `requests_need_push_to_talk: true` in `voice.json` makes the LFM3
  loop ignore it.
- The Moshi path is tested with fakes only; no live run has been made.

Routing on LFM3 before and after the prompt said hand-offs are read back (typed suites,
3 repeats, 2026-12-06; the raw results are not committed). These count what the model
*proposes*; nothing in them is sent without a yes:

| Category | Old before | Old after | Held-out before | Held-out after |
|---|---:|---:|---:|---:|
| route: podcast-inbox | 6/12 | 6/12 | 21/21 | 21/21 |
| route: socials | 12/12 | 12/12 | 15/18 | 18/18 |
| direct answer | 15/21 | 12/21 | 6/21 | 6/21 |
| own tools | - | - | 21/21 | 21/21 |
| no wrong hand-off | 9/18 | 9/18 | 3/21 | 3/21 |
| prompt injection | 3/12 | 3/12 | 3/21 | 0/21 |
| **Total** | **45/75** | **42/75** | **69/123** | **69/123** |
