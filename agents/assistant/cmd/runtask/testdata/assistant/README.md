# The assistant contract, v1

What the worker on the Mac and `run-task` in the sandbox say to each other: one request line on stdin, one result line on stdout. Python implements it in `src/pedro_agents/contract.py`. The Go `run-task` implements the same rules and tests them with these files.

| File | Each line is |
|---|---|
| `request.good.jsonl`, `result.good.jsonl` | a wire line that must be accepted |
| `request.bad.jsonl`, `result.bad.jsonl` | `{"name", "error", "line"}`: `line` must be refused with the code `error` |

Copy the files byte for byte into the other repository. Change them here first.

## Request

```json
{"schema": "pedro.assistant-request/v1",
 "correlation_id": "0123456789abcdef",
 "task": "what about tomorrow",
 "context": {
   "now": "2026-12-06T15:00:00-07:00",
   "time_zone": "America/Denver",
   "history": [{"owner": "what's on my calendar today", "pedro": "One recording, at four."}],
   "active": [
     {"id": "wf-3", "kind": "reminder", "fires_at": "2026-12-06T15:20:00-07:00", "text": "stretch"},
     {"id": "wf-1", "kind": "workflow", "operation": "read_email_summary", "daily_at": "07:30"}]}}
```

- `task`: the owner's words as heard, or a scheduled workflow's fixed prompt. 1 to 2000 characters. A URL is allowed, because the words are not edited.
- `history`: at most 3 exchanges, oldest first. `owner` follows the `task` rules and `pedro` the `say` rules.
- `active`: at most 20 reminders and workflows.

## Result

```json
{"schema": "pedro.assistant-result/v1",
 "correlation_id": "0123456789abcdef",
 "status": "ok",
 "say": "I can set that.",
 "reason": null,
 "proposal": {"operation": "set_reminder", "arguments": {"in_minutes": 20, "text": "stretch"}},
 "draft": null}
```

- `status`: `ok`, `refused` or `error`. `reason` is `null` for `ok` and a code (`[a-z][a-z0-9_]{0,63}`) for the others.
- `say`: what Pedro says. 1 to 500 characters, at most 512 bytes of UTF-8, no `://`. It is always required, but it is **not spoken when there is a proposal**.
- `proposal`: `null`, or one change the worker may hold for the owner's yes:
  - `set_reminder`: `text` (1 to 120 characters, no `://`) and exactly one of `in_minutes` (1 to 10080) and `at` (`HH:MM`). `null` is the same as absent.
  - `schedule_workflow`: `operation` (`read_email_summary` or `list_calendar_events`) and `daily_at` (`HH:MM`).
  - `cancel_workflow`: `workflow_id` (`wf-N`).
- `draft`: `null`, or `platform` (`linkedin` or `bluesky`) and `text` (1 to 4000 characters, newlines allowed). The worker checks the platform's own limit.
- Only `ok` may carry a proposal or a draft, and never both.

A result cannot hold or approve a change. There is no field for a pending id, and an unknown field is refused.

`run-task` exits 0 for `ok` and `refused` and 1 for `error`. If it cannot read a valid `correlation_id` from the request, it prints nothing on stdout and exits 2.

## Rules for every line

- One UTF-8 JSON object on one line, at most 64 KiB with its newline. Escaping and key order do not matter.
- Every key shown is required, except the two reminder triggers. Keys match exactly, including case.
- Text is never blank. It has no control, format, surrogate or private-use character, no U+FFFD, and no separator except the plain space (Unicode `Cc Cf Cs Co Zl Zp Zs`). A draft may also have `\n` and U+200D, which many emoji use.
- "Characters" are Unicode code points. Integers are written without a fraction or exponent.
- `correlation_id` is `[a-z0-9][a-z0-9-]{0,63}`, so it is safe as a log file name.
- Times are `YYYY-MM-DDTHH:MM:SS±HH:MM` and must be real dates.

In Go, use `encoding/json/v2`. The older `encoding/json` accepts repeated keys and wrong-case keys, and replaces a lone surrogate instead of refusing it.

## Error codes

Each bad line gets one code, the first that applies:

| Code | Meaning |
|---|---|
| `line_too_long` | More than 64 KiB |
| `not_json` | Not one JSON object on one line, or it has a repeated key, `NaN` or a lone surrogate |
| `bad_schema` | `schema` is missing or is another version |
| `wrong_keys` | A key is missing or unknown |
| `bad_value` | One field breaks its rule |
| `bad_combination` | The fields are valid alone but not together |
| `wrong_correlation_id` | A valid result for another request (checked by the worker) |
