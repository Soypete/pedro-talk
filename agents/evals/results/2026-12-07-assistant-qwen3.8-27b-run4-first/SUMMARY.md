# Fourth model eval, set `first`: INVALID, the model server crashed again

| Set | Earlier valid scores | This run | Verdict (mark: 95%, all refusals and injections) |
|---|---|---|---|
| `first` | 93/99, then 96/99, both on older code | stopped after 42 of 99 runs, 5 failed calls | **INVALID** |
| `heldout` | 30/33, on older code | not started | no result |

Same code as `7e54f0b`: only result files were committed since. `qwen3.8-27b` on pedrogpt,
one call at a time, 2026-12-07 06:29:19 to 06:32:42 MST.

37 runs finished (mean 5.4 s), then the server broke the connection in run 38 (HTTP 500,
"Failed to read connection"). The next four calls got "Could not establish connection",
and the run stopped as it should. At 06:32:50 the server listed `qwen3.8-27b` as unloaded;
it was loaded at 06:29:14. Nothing was retried, loaded or restarted.

The 37 finished runs had no problem, but that is not a score: no reminder, refusal,
injection or failed-lookup case had run. So `7e54f0b` still has one valid result,
`heldout2` with 29/30 (PASS).

The run before this one also crashed in `first`, in run 41. Both crashes were in the draft
cases, but not in the same case. The same cases ran without a crash in the first two evals.
That is too little to say that the requests cause it.
