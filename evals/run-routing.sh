#!/usr/bin/env bash
# Run the pedro-voice routing evals against a local LFM3 llama server. Opt-in and
# local only: never part of `uv run pytest` or CI.
#
#   PEDRO_LFM3_BASE_URL=http://127.0.0.1:<port>/v1 evals/run-routing.sh [--repeats N] [--case ID]...
#
# Uses Agentware's eval runner (agentware.eval-suite.v1, `agentware-evals`) from the
# published haikeilabs-agentware[evals] wheel, run with uvx so the worker's own pinned
# agentware dependency is not changed. Raw output goes to evals/raw/<run>/ (never in git)
# and the scores to evals/results/<run>/; <run> is <date>-lfm3-audio-2b, or set EVAL_OUT.
#
# PEDRO_ROUTING=worker measures the worker instead of the bare model: the runner is
# pointed at evals/worker_router.py (loopback, ephemeral port), which runs the worker's
# request, checks and optional ask-first call against the same server. Its flags
# come from PEDRO_ROUTER_ARGS (for example "--ask-first --no-guardrails").
# PEDRO_SUITE=heldout runs the held-out suite (evals/heldout_cases.json) instead.
set -euo pipefail
umask 077   # the raw output holds transcripts and model text: owner-only files
here="$(cd "$(dirname "$0")" && pwd)"
: "${PEDRO_LFM3_BASE_URL:?set PEDRO_LFM3_BASE_URL to the llama server base URL, including /v1}"
case "$PEDRO_LFM3_BASE_URL" in
  http://127.0.0.1:*|http://localhost:*) ;;
  *) echo "run-routing: PEDRO_LFM3_BASE_URL must be a loopback llama server" >&2; exit 2 ;;
esac
AGENTWARE_EVALS="${AGENTWARE_EVALS:-haikeilabs-agentware[evals]==0.20.0}"
scores="${EVAL_OUT:-$here/results/$(date +%F)-lfm3-audio-2b}"
out="$here/raw/$(basename "$scores")"
mkdir -p "$out" "$scores"
scores="$(cd "$scores" && pwd)"
# The suite must match the worker's current prompt and catalog before it is run.
(cd "$here/.." && uv run python evals/build_routing_suite.py --check)
if [ "${PEDRO_ROUTING:-model}" = worker ]; then
  : >"$out/routing.jsonl"   # the trace of this run only
  fifo="$(mktemp -u)"; mkfifo "$fifo"
  (cd "$here/.." && exec uv run python evals/worker_router.py \
      --upstream "${PEDRO_LFM3_BASE_URL%/v1}" --trace "$out/routing.jsonl" \
      ${PEDRO_ROUTER_ARGS:-}) >"$fifo" &
  router=$!
  trap 'kill "$router" 2>/dev/null; rm -f "$fifo"' EXIT
  read -r _ port <"$fifo"
  export PEDRO_LFM3_BASE_URL="http://127.0.0.1:$port/v1"
elif [ "${PEDRO_ROUTING:-model}" != model ]; then
  echo "run-routing: PEDRO_ROUTING is model or worker" >&2; exit 2
fi
status=0
uvx --from "$AGENTWARE_EVALS" agentware-evals \
  --suite "$here/suites/pedro-voice.routing${PEDRO_SUITE:+-$PEDRO_SUITE}.json" \
  --profiles "$here/model-profiles.yaml" \
  --model-profile lfm3-audio-2b \
  --out "$out" \
  --jobs 1 \
  --max-tokens 256 \
  --timeout 60 \
  --threshold 0.9 \
  --transcripts "$out/transcripts.jsonl" \
  "$@" || status=$?
[ "$status" -le 1 ] || exit "$status"
# The runner's exit code is about the pass rate. A failed model call makes the run invalid: 3.
out="$(cd "$out" && pwd)"
cd "$here/.."
uv run python evals/publish.py "$out" "$scores"
uv run python evals/answered.py "$out"
exit "$status"
