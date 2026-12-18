# Web search

`web search --query "<words>" [--limit 1-5]` prints the title, site, date and a
short snippet of each result. The tool fetches no page, takes no URL, follows no
redirect and calls one host with `GET` (`tools/web/brave.go`). Without the search
provider it answers with made-up results (`tools/web/fixtures/web.json`).
Weather questions go through the same search.

## One request uses email or the web, never both

An email can say "search for this", and the search would send private text to
the search provider. The guard prevents it in code (`OneSource` in
`guard/rules.ts`):

- The first allowed call decides. After an `inbox` call (or any other tool's),
  `web` is blocked until Pi exits, and the other way round.
- Reading or editing a file under `out/` counts as private, because an old
  result can hold email.
- `web` is blocked unless Pi has `AGENT_WEB=1`. Only run-task sets it, and only
  for a request whose `history` and `active` are both empty: earlier answers can
  hold email, and reminders are the owner's own text. A caller that wants a web
  answer must send both empty. In a herdr pane web is always off.
- At most 3 `web` calls per request.

What remains: the words of the request itself can go to the search provider,
also when they repeat something from an email.

## Kei

Kei decides and audits each live call as the registered tool `web.search`
(`policy/kei-tools.json`). It needs no connector, so a permit for the tool is
enough. Kei gets the tool's name, not the query:

```sh
kei policy create --workspace <workspace> --group <group> --allow tool:web.search --no-connector
```

Without `--no-connector`, Kei adds the connector to the rule when the workspace
has exactly one.

## The key

The Brave Search API key is in an OpenShell provider on the gateway. The sandbox
has only a placeholder in `BRAVE_SEARCH_API_KEY`, and OpenShell's proxy puts the
key into the `X-Subscription-Token` header of `GET /res/v1/web/search` on
`api.search.brave.com`. run-task and the tool refuse anything but a placeholder.

The owner creates the provider in their own terminal. The script asks for the
key without showing it:

```sh
scripts/create-search-provider.sh <agent>
scripts/create-sandbox.sh <agent-dir> ... --search-provider
```

## The log

Brave allows only transient storage of results. The conversation log keeps the
query, the number of results and Pi's answer. Where the result text would be it
says `web_results_not_kept`, and after a search it also leaves out the model's
reasoning and the repeated request payloads, which can quote the results.
`convlog/web.ts` is the one place that decides this.

## What has been checked

Real searches worked in the demo on 2026-12-08. How good the answers are has not been
measured: the evals use made-up results.

## Errors

| `error` | Meaning |
| --- | --- |
| `search_key_missing`, `search_key_forbidden` | no placeholder, or something else in its place |
| `search_http_<status>` | Brave's status: 422 for a bad key, 429 for a limit |
| `search_unavailable` | no answer within 5 seconds, or one that is too large or not JSON |
| `kei_denied`, `kei_unavailable`, ... | as for `inbox` |
