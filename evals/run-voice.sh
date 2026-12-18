#!/usr/bin/env bash
# Voice evals: speak the cases with macOS `say`, let LFM3 hear them, and score what the
# worker does with the transcript. Opt-in and local: never part of `uv run pytest` or CI.
#
#   PEDRO_LFM3_BASE_URL=http://127.0.0.1:<port>/v1 evals/run-voice.sh [--repeats N] [--case ID]...
#
# LFM3 is always the speech-to-text, and by default also the brain. Another brain:
#   PEDRO_BRAIN=qwen3.8-27b PEDRO_BRAIN_BASE_URL=http://127.0.0.1:<port>/v1
# (PEDRO_BRAIN is a profile in model-profiles.yaml). The brain's URL is always loopback: for
# a model on another machine, run a forwarder here. PEDRO_WORKER_CONFIG=<worker.json> uses
# that worker's sampling, thinking and limits (default: temperature 0, seed 42). Raw output: evals/raw/<run>/, never in
# git. Scores: evals/results/<run>/ (<run> is <date>-voice-<brain>; or set EVAL_OUT). Plays no audio and opens no microphone. See evals/README.md.
set -euo pipefail
umask 077   # the raw output holds transcripts and model text: owner-only files
here="$(cd "$(dirname "$0")" && pwd)"
die() { echo "run-voice: $*" >&2; exit 2; }
: "${PEDRO_LFM3_BASE_URL:?set PEDRO_LFM3_BASE_URL to the LFM3 llama server base URL, including /v1}"
case "$PEDRO_LFM3_BASE_URL" in
  http://127.0.0.1:*/v1|http://localhost:*/v1) ;;
  *) die "PEDRO_LFM3_BASE_URL must be a loopback llama server, ending in /v1" ;;
esac
brain="${PEDRO_BRAIN:-lfm3-audio-2b}"
if [ "$brain" = lfm3-audio-2b ]; then
  brain_url="$PEDRO_LFM3_BASE_URL"
else
  brain_url="${PEDRO_BRAIN_BASE_URL:?set PEDRO_BRAIN_BASE_URL for PEDRO_BRAIN=$brain, including /v1}"
fi
brain_args=(--upstream "${brain_url%/v1}" --model "$brain")
[ -z "${PEDRO_WORKER_CONFIG:-}" ] || brain_args+=(--worker-config "$PEDRO_WORKER_CONFIG")
brain_args+=(--pause-when-live)

repeats=3; cases=()
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || die "$1 needs a value, or is unknown"
  case "$1" in
    --repeats) repeats="$2" ;;
    --case) cases+=(--case "$2") ;;
    *) die "unknown argument $1" ;;
  esac
  shift 2
done

AGENTWARE_EVALS="${AGENTWARE_EVALS:-haikeilabs-agentware[evals]==0.20.0}"
scores="${EVAL_OUT:-$here/results/$(date +%F)-voice-$brain}"
out="$here/raw/$(basename "$scores")"
for d in "$scores" "$out"; do
  [ ! -e "$d/report.md" ] || die "$d already has results; set EVAL_OUT to another directory"
done
mkdir -p "$out/routing" "$scores"
scores="$(cd "$scores" && pwd)"
cd "$here/.."

# What was run: the commit (with "-dirty" if tracked files differ) and the settings.
uv run python - "$out/run.json" "$brain" "$repeats" "${PEDRO_WORKER_CONFIG:-}" \
  "$(git describe --always --dirty --abbrev=40 --exclude='*')" <<'PY'
import json, sys
path, brain, repeats, config, commit = sys.argv[1:]
model = json.load(open(config))["model"] if config else None
settings = {k: model[k] for k in model if k not in ("base_url", "allow_remote")} if model else "default: temperature 0, seed 42"
run = {"commit": commit, "brain": brain, "repeats": int(repeats), "brain_settings": settings}
open(path, "w").write(json.dumps(run, indent=2) + "\n")
PY

echo "== 1/4 speak and hear"
uv run python evals/voice_hear.py --stt-url "${PEDRO_LFM3_BASE_URL%/v1}" --out "$out" \
  ${cases[@]+"${cases[@]}"} || die "speaking or hearing failed"

echo "== 2/4 first step: typed and spoken suites"
rm -f "$out/routing/routing.jsonl"
fifo="$(mktemp -u)"; mkfifo "$fifo"
uv run python evals/worker_router.py "${brain_args[@]}" --trace "$out/routing/routing.jsonl" >"$fifo" &
router=$!
trap 'kill "$router" 2>/dev/null || true; rm -f "$fifo"' EXIT
read -r _ port <"$fifo" || die "the worker router did not start"
# The runner talks to the router only, whichever variable the profile reads.
status=0
PEDRO_LFM3_BASE_URL="http://127.0.0.1:$port/v1" PEDRO_BRAIN_BASE_URL="http://127.0.0.1:$port/v1" \
uvx --from "$AGENTWARE_EVALS" agentware-evals \
  --suite "$out/typed.suite.json" --suite "$out/spoken.suite.json" \
  --profiles "$here/model-profiles.yaml" --model-profile "$brain" \
  --out "$out/routing" --transcripts "$out/routing/transcripts.jsonl" \
  --jobs 1 --max-tokens 256 --timeout 3600 --threshold 0.9 --repeats "$repeats" || status=$?
[ "$status" -le 1 ] || exit "$status"

echo "== 3/4 whole request: worker-loop scorer"
uv run python evals/voice_loop.py "${brain_args[@]}" --out "$out" --repeats "$repeats"

echo "== 4/4 report"
valid=0
uv run python evals/voice_report.py "$out" || valid=$?
uv run python evals/publish.py "$out" "$scores"
[ "$valid" -eq 0 ] || exit "$valid"   # 3: a model call failed, the run is invalid
exit "$status"   # 0: both suites at 90%; 1: one is below it
