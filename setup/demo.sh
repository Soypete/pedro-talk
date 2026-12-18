#!/usr/bin/env bash
# Talk with Pedro. Email and web questions go to Pi in its sandbox.
# Web searches are REAL (Brave) in every mode: the words of a web question go to Brave.
#   demo.sh                 one voice, made-up mailbox
#   demo.sh --real-gmail    the same with your REAL Gmail, read only; it asks first
#   demo.sh --with-moshi    Moshi for small talk; its server must run on 8998. Can go with --real-gmail
#   NAME=...       is added to the session folder     TALK_KEY=alt_r   another key than in the settings
#   DEBUG=1        writes the conversation down: transcript, summary and Pi's log. Without it, the
#                  session folder has only the programs' own logs. It also shows each step of the start;
#                  without it the terminal has only the conversation and errors
# Ctrl-C stops everything this script started, except LFM3 (make lfm-stop). Each run has a folder:
# ~/.pedro-realtime/sessions/<date>_<time>_<name>/
. "$(dirname "$0")/lib.sh"

detail() { [ "${DEBUG:-}" != 1 ] || echo "$*"; }
MODE=one-voice
MAIL=madeup
for a in "$@"; do
	case "$a" in
	--with-moshi) MODE=moshi ;;
	--real-gmail) MAIL=gmail ;;
	*) echo "unknown option $a" >&2; exit 2 ;;
	esac
done
if [ "$MAIL" = gmail ]; then
	[ -t 0 ] && [ -t 1 ] || { echo "demo-gmail needs your own terminal window" >&2; exit 2; }
	echo "Pi will read your REAL inbox (read only) when you ask about email, and Pedro says the answer aloud."
	[ "${DEBUG:-}" != 1 ] || echo "DEBUG=1: what is read and said is saved in logs on this Mac."
	read -r -p "Continue? [y/N] " a
	[ "$a" = y ] || { echo "nothing was started"; exit 0; }
fi
NAME=${NAME:-pi-$MAIL}
case "$NAME" in *[!A-Za-z0-9_-]*) echo "the session name may use letters, digits, - and _" >&2; exit 2 ;; esac

PEDRO_PAT='bin/pedro-(worker|voice|bridge)( |$)|-m pedro_face( |$)'
if pgrep -f "$PEDRO_PAT" >/dev/null; then
	echo "a pedro process is already running; stop it first:" >&2
	pgrep -fl "$PEDRO_PAT" >&2
	exit 1
fi
echo "Starting Pedro..."
cd "$SOL" # the sample calendar and mailbox are in fixtures/
[ -f "$PEDRO_HOME/setup.json" ] || die "this Mac has no settings yet. Run: make config"
sync_python
settings start "$MAIL" "$MODE"
[ "$MAIL" = madeup ] || [ -n "$(settings get gmail_connector_id)" ] || die "there is no Gmail connector id yet. Run: make config"
port_used "$BRIDGE_PORT" && die "port $BRIDGE_PORT is in use: lsof -nP -iTCP:$BRIDGE_PORT -sTCP:LISTEN"
setup/certs.sh >/dev/null
upstream=()
if [ "$MODE" = moshi ]; then
	curl -sk -m 3 -o /dev/null https://localhost:8998/ || die "Moshi is not running on 8998"
	detail "Moshi 8998: up"
	upstream=(--upstream wss://localhost:8998 --upstream-ca "$PEDRO_HOME/moshi/certs/cert.pem")
fi

SESSION="$PEDRO_HOME/sessions/$(date +%Y-%m-%d_%H%M%S)_$NAME"
mkdir -p "$SESSION"
size() { if [ -f "$1" ]; then stat -f %z "$1"; else echo 0; fi; }
T_OFF=$(size "$DEMO/transcript.jsonl")
A_OFF=$(size "$DEMO/audit.jsonl")
"$PY" setup/pedro_session.py start "$SESSION" "$DEMO" "$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
detail "Debug: this conversation is saved in $SESSION"
detail "mailbox: $MAIL"
detail "voice: $MODE"
KEY=$("$PY" -c 'import sys; from pedro_voice.config import key_name; print(key_name(sys.argv[1]))' "${TALK_KEY:-$(settings get talk_key)}")

pids=()
cleanup() {
	local code=$?
	[ "$code" != 130 ] || code=0 # Ctrl-C is how it ends, not an error
	trap - EXIT INT TERM
	echo; echo "Stopping..."
	for p in ${pids[@]+"${pids[@]}"}; do kill "$p" 2>/dev/null || true; done
	wait 2>/dev/null || true
	[ "${DEBUG:-}" != 1 ] || "$PY" setup/pedro_session.py save "$SESSION" "$DEMO" "$T_OFF" "$A_OFF" || echo "could not save the transcript; it is still in $DEMO/transcript.jsonl" >&2
	exit "$code"
}
trap cleanup EXIT INT TERM

if [ "${DEBUG:-}" = 1 ]; then setup/lfm.sh start; else setup/lfm.sh start >/dev/null; fi

# Stale sockets: nothing pedro is running, checked above.
rm -f "${DEMO:?}/face.sock" "${DEMO:?}/bridge.sock" "${DEMO:?}/results.sock"

# Pedro's own kei-proxy decides every tool call. Without it the worker refuses to start.
kei_ready() { [ "$(curl -s -m 2 -o /dev/null -w '%{http_code}' --unix-socket "$PEDRO_HOME/run/kei.sock" http://localhost/readyz 2>/dev/null)" = 200 ]; }
if ! kei_ready; then
	detail "starting Pedro's kei-proxy (log: $SESSION/kei-proxy.log)..."
	setup/kei-proxy.sh >"$SESSION/kei-proxy.log" 2>&1 &
	pids+=($!)
	for _ in $(seq 1 30); do kei_ready && break; kill -0 "${pids[0]}" 2>/dev/null || break; sleep 1; done
	kei_ready || { tail -3 "$SESSION/kei-proxy.log" >&2; die "kei-proxy did not start; see $SESSION/kei-proxy.log"; }
fi
detail "Kei: up"
[ -f "$CRED" ] || die "missing $CRED (docs/setup.md, Kei)"
# The worker and the bridge get the token through their environment only.
IFS= read -r PEDRO_KEI_TOKEN <"$CRED" || [ -n "$PEDRO_KEI_TOKEN" ]
PEDRO_KEI_TOKEN="${PEDRO_KEI_TOKEN#KEI_RUNTIME_TOKEN=}"

detail "starting worker (log: $SESSION/worker.log)..."
KEI_RUNTIME_TOKEN="$PEDRO_KEI_TOKEN" .venv/bin/pedro-worker --config "$DEMO/worker.json" >"$SESSION/worker.log" 2>&1 &
pids+=($!)

detail "starting face..."
PEDRO_FACE_ASSET_DIR="$(settings get face_assets)" "$PY" -m pedro_face --socket "$DEMO/face.sock" >"$SESSION/face.log" 2>&1 &
pids+=($!)

# still_up: everything started so far still runs after 3 seconds.
still_up() {
	sleep 3
	for p in "${pids[@]}"; do
		kill -0 "$p" 2>/dev/null || { tail -n 5 "$SESSION"/*.log >&2; die "a process stopped at once; see $SESSION"; }
	done
}
still_up

detail "starting bridge on $BRIDGE_PORT (log: $SESSION/bridge.log)..."
KEI_RUNTIME_TOKEN="$PEDRO_KEI_TOKEN" PEDRO_FACE_SOCKET="$DEMO/face.sock" .venv/bin/pedro-bridge \
	--listen-host 127.0.0.1 --listen-port "$BRIDGE_PORT" ${upstream[@]+"${upstream[@]}"} \
	--tls-cert "$DEMO/certs/cert.pem" --tls-key "$DEMO/certs/key.pem" \
	--socket "$DEMO/bridge.sock" \
	--stt lfm --stt-url "http://127.0.0.1:$LFM_PORT" \
	--voice-config "$DEMO/voice.json" >"$SESSION/bridge.log" 2>&1 &
pids+=($!)
still_up

echo "Ready. Talk to Pedro. To confirm a change, hold $KEY and say yes. Ctrl-C stops."
SSL_CERT_FILE="$DEMO/certs/cert.pem" client/.venv/bin/python client/moshi_client.py --voice-config "$DEMO/voice.json" \
	--https --host localhost --port "$BRIDGE_PORT" 2>"$SESSION/client.log" || { echo; echo "the client stopped:" >&2; tail -5 "$SESSION/client.log" >&2; }
