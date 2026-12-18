#!/usr/bin/env bash
# The end-to-end eval: speech in, speech out, through the real bridge, Moshi, LFM3 and Qwen.
# Opt-in and local: never part of `uv run pytest` or CI. It plays no sound and opens no
# microphone. Needs the brain running, and Moshi on 8998 unless the config has one_voice.
# Starts its own LFM3 and stops it.
#
#   evals/run-e2e.sh [--cases FILE] [--stop-by HH:MM] [--case ID]...
#
# PEDRO_BRAIN_BASE_URL   the brain's URL with /v1 (default: base_url in the worker config)
# PEDRO_WORKER_CONFIG    its model, sampling and limits (default: config.pedrogpt.example.json)
# PEDRO_MOSHI_CA         Moshi's cert.pem (default: ~/.pedro-realtime/moshi/certs/cert.pem)
# PEDRO_LFM3_PORT        default 9932; never 9931, the live one
# EVAL_OUT               the scores folder (default: evals/results/<date>-e2e). Raw output, with
#                        what was heard and said, goes to evals/raw/<same name>, never into git.
# Exit code: 0 PASS, 1 FAIL, 2 did not run, 3 INVALID. See evals/e2e.md.
set -euo pipefail
umask 077
here="$(cd "$(dirname "$0")" && pwd)"
die() { echo "run-e2e: $*" >&2; exit 2; }
port="${PEDRO_LFM3_PORT:-9932}"
[ "$port" != 9931 ] || die "9931 is the live LFM3"
ca="${PEDRO_MOSHI_CA:-$HOME/.pedro-realtime/moshi/certs/cert.pem}"
scores="${EVAL_OUT:-$here/results/$(date +%F)-e2e}"
out="$here/raw/$(basename "$scores")"
for d in "$scores" "$out"; do
  [ ! -e "$d" ] || die "$d exists; set EVAL_OUT to another folder"
done
config="${PEDRO_WORKER_CONFIG:-config.pedrogpt.example.json}"
moshi=()
if [ "$(cd "$here/.." && jq -r '.routing.one_voice // false' "$config")" != true ]; then
  [ -f "$ca" ] || die "no Moshi certificate at $ca"
  curl -s -m 5 -o /dev/null --cacert "$ca" https://localhost:8998/ || die "Moshi does not answer on 8998"
  moshi=(--moshi-ca "$ca")
fi
[ -z "$(lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null)" ] || die "port $port is in use"
mkdir -p "$here/raw"
cd "$here/.."

llama serve -hf LiquidAI/LFM3-Audio-2B-GGUF:Q4_K_M --temp 0 -c 8192 --host 127.0.0.1 \
  --port "$port" --alias lfm3-audio-2b >"$here/raw/lfm3-$port.log" 2>&1 &
lfm3=$!
trap 'kill "$lfm3" 2>/dev/null || true; wait "$lfm3" 2>/dev/null || true' EXIT
for _ in $(seq 1 120); do
  curl -sf -m 2 -o /dev/null "http://127.0.0.1:$port/health" && break
  kill -0 "$lfm3" 2>/dev/null || die "LFM3 did not start; see $here/raw/lfm3-$port.log"
  sleep 1
done
curl -sf -m 2 -o /dev/null "http://127.0.0.1:$port/health" || die "LFM3 is not ready"

brain=()
[ -z "${PEDRO_BRAIN_BASE_URL:-}" ] || brain=(--brain-url "${PEDRO_BRAIN_BASE_URL%/v1}")
status=0
uv run python evals/e2e_run.py --stt-url "http://127.0.0.1:$port" ${moshi[@]+"${moshi[@]}"} \
  --worker-config "$config" \
  ${brain[@]+"${brain[@]}"} --raw "$out" --out "$scores" "$@" || status=$?
exit "$status"
