# shellcheck shell=bash
# Shared by the scripts here. Nothing in it starts or changes anything.
#   PEDRO_HOME    where this Mac's files are (default ~/.pedro-realtime)
#   LFM_PORT, BRIDGE_PORT   other ports, for a test next to a running Pedro
set -euo pipefail
umask 077
SOL=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
export PEDRO_HOME=${PEDRO_HOME:-$HOME/.pedro-realtime}
export LFM_PORT=${LFM_PORT:-9931} BRIDGE_PORT=${BRIDGE_PORT:-8997}
DEMO=$PEDRO_HOME/demo
CRED=$PEDRO_HOME/kei/agents/pedro-voice.credential
LFM_REV=02355c1a141e464a064f2ab2c276638dbcb7f38a
# make lfm puts the model files here. The same files from "llama serve -hf" are fine too.
HF_FILES=$HOME/.cache/huggingface/hub/models--LiquidAI--LFM3-Audio-2B-GGUF/snapshots/$LFM_REV
if [ -z "${PEDRO_MODELS:-}" ]; then
	PEDRO_MODELS=$PEDRO_HOME/models/lfm3-audio-2b-${LFM_REV:0:8}
	[ -d "$PEDRO_MODELS" ] || [ ! -f "$HF_FILES/mmproj-LFM3-Audio-2B-Q8_0.gguf" ] || [ ! -f "$HF_FILES/mmproj-LFM3-Audio-2B-Q4_0.gguf" ] || PEDRO_MODELS=$HF_FILES
fi
export PEDRO_MODELS
ASSISTANT="$SOL/agents/assistant"
PY=$SOL/.venv/bin/python

# The oldest versions to use. Agentware 0.21.0 needs kei 0.8.0 and kei-proxy 0.17.0.
MIN_LLAMA_BUILD=11960 # 0.8.0. Also the oldest that LFM3's model card names
MIN_UV=0.11.24 MIN_KEI=0.8.0 MIN_KEI_PROXY=0.17.0 MIN_PODMAN=6.1.3 MIN_GO=1.27
OPENSHELL_VERSION=0.1.12 # the optional Python package is pinned to this version

die() { echo "$*" >&2; exit 1; }
has() { command -v "$1" >/dev/null 2>&1; }
# at_least HAVE WANT
at_least() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }
number() { grep -oE '[0-9]+(\.[0-9]+)+' | head -1; }
llama_build() { llama --version 2>&1 | sed -nE 's/.*build ([0-9]+).*/\1/p' | head -1; }
# openshell looks for its gateway below XDG_CONFIG_HOME. Only this command gets the standard
# place: with it, podman would not find its own settings.
osh() { XDG_CONFIG_HOME="$HOME/.config" openshell "$@"; }
up() { curl -s -f -m 3 -o /dev/null "$1"; }
lfm_up() { curl -s -m 3 "http://127.0.0.1:$LFM_PORT/v1/models" 2>/dev/null | grep -q lfm3-audio-2b; }
port_used() { lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; }
sync_python() {
	has uv || die "uv is missing. Run: brew install uv"
	uv sync --quiet --frozen --project "$SOL" --extra live --extra openshell
	uv sync --quiet --frozen --project "$SOL/client"
}
settings() { "$PY" "$SOL/setup/pedro_setup.py" "$@"; }
