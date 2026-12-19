#!/usr/bin/env bash
# Run a kei-proxy daemon in the foreground, holding the Kei runtime credential.
#   scripts/start-kei-proxy.sh <dir> [--port N]             one agent's own kei-proxy
#   scripts/start-kei-proxy.sh --shared <home> --port N     one kei-proxy for every
#                                                          agent on this host
# Per agent: credential <dir>/.agent/proxy.env, state <dir>/.agent/proxy/,
# socket <dir>/.agent/proxy/kei.sock (start-herdr.sh's default), port from
# --port or agent.json "proxyPort". Shared: credential <home>/proxy.env, state
# <home>/proxy/, socket <home>/proxy/kei.sock (pass it to start-herdr.sh
# --socket). With a shared kei-proxy every agent acts as the same
# installation, so Kei sees one identity.
# The state dir is mode 0700; the daemon listens on 127.0.0.1:<port> only.
# The credential file (mode 0600) is passed to kei-proxy by environment, never
# on a command line. The daemon gets that file, a short list of system
# variables and these settings, nothing else from the caller's environment:
#   KEI_RUNTIME_SOCKET_PATH, KEI_RUNTIME_STATE_DIR, KEI_PROXY_LISTEN_ADDR,
#   KEI_TOKENLESS_OWNER_SESSION=true  (Pi and the tools call without a token;
#                                      kei-proxy turns it off by default for
#                                      server deployments)
#   KEI_CREDENTIAL_RELEASE=identity   (serves POST /v1/credentials:release, the
#                                      route Agentware's runner uses for the
#                                      connector credential; without it the
#                                      route is not served)
#   KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=false
#                                     (GET /v1/model-config names an api_key
#                                      profile's secret_ref and never carries
#                                      the key, because a model key must not
#                                      pass through Pi; resolve-model.sh
#                                      refuses a response with a key. kei-proxy
#                                      0.9.1 ignores this and sends the key.)
# Refuses to start if a live kei-proxy already answers on the socket. Prints
# reasons only, never values.
set -euo pipefail

usage() { echo "usage: start-kei-proxy.sh <dir> [--port N] | --shared <home> --port N" >&2; exit 2; }
fail() { echo "start-kei-proxy: $1" >&2; exit 1; }
shared=0
if [ "${1:-}" = --shared ]; then
	shared=1
	shift
fi
dir=${1:-}
[ -n "$dir" ] && [ -d "$dir" ] || usage
shift
port=""
while [ $# -gt 0 ]; do
	case "$1" in
		--port) [ -n "${2:-}" ] || usage; port=$2; shift 2 ;;
		*) usage ;;
	esac
done
dir=$(cd "$dir" && pwd -P)
here=$(cd "$(dirname "$0")" && pwd -P)

if [ "$shared" = 1 ]; then
	base=$dir
	envfile="$dir/proxy.env"
	"$here/check-env.sh" --proxy-env "$envfile" >/dev/null
	name="shared"
else
	base="$dir/.agent"
	envfile="$dir/.agent/proxy.env"
	"$here/check-env.sh" "$dir" >/dev/null
	name=$(basename "$dir")
	if [ -z "$port" ] && [ -f "$dir/agent.json" ]; then
		port=$(tr -d '\n' <"$dir/agent.json" | sed -n 's/.*"proxyPort"[[:space:]]*:[[:space:]]*\([^,}[:space:]]*\).*/\1/p')
	fi
fi
[ -n "$port" ] || fail "port_missing: pass --port N (or set \"proxyPort\" in agent.json)"
case "$port" in *[!0-9]*) fail "bad_port: must be a number from 1024 to 65535" ;; esac
[ "${#port}" -le 5 ] && [ "$port" -ge 1024 ] && [ "$port" -le 65535 ] || fail "bad_port: must be a number from 1024 to 65535"

# Keep in sync with start-herdr.sh (per-agent default).
state="$base/proxy"
sock="$state/kei.sock"
# kei-proxy binds in <state>/.kpsNNNNNNNNNN/s (8 bytes longer than kei.sock)
# and renames; sun_path is 104 bytes on macOS including the NUL. So 95.
[ "${#sock}" -le 95 ] || fail "socket_path_too_long: $sock (move it to a shorter path)"

for p in "$base" "$state"; do
	if [ -L "$p" ] || { [ -e "$p" ] && [ ! -d "$p" ]; }; then fail "state_dir_unsafe: $p is not a directory"; fi
done
(umask 077; mkdir -p "$state")
chmod 700 "$state"
[ -O "$state" ] || fail "state_dir_unsafe: $state is not owned by you"

# A socket that a process still accepts on is live; curl exits 7 when nothing
# accepts (a stale socket). Without curl, an existing socket counts as live.
socket_live() {
	command -v curl >/dev/null 2>&1 || return 0
	local rc=0
	curl -s -o /dev/null --max-time 2 --unix-socket "$1" http://localhost/ || rc=$?
	[ "$rc" != 7 ]
}
if [ -e "$sock" ] || [ -L "$sock" ]; then
	{ [ -S "$sock" ] && [ ! -L "$sock" ]; } || fail "socket_path_not_socket: $sock exists and is not a socket"
	socket_live "$sock" && fail "socket_in_use: a kei-proxy is already running on $sock"
	rm -f "$sock"
fi

kp=$(command -v kei-proxy) || fail "kei_proxy_not_found: kei-proxy is not on PATH"

# Drop the caller's environment except a few system variables, then load
# proxy.env. bash keeps SHELLOPTS/BASHOPTS readonly, so those are un-exported.
keep=" HOME PATH TMPDIR USER LOGNAME LANG LC_ALL TZ SSL_CERT_FILE SSL_CERT_DIR HTTPS_PROXY HTTP_PROXY NO_PROXY https_proxy http_proxy no_proxy "
for v in $(compgen -e); do
	case "$keep" in *" $v "*) continue ;; esac
	# shellcheck disable=SC2163 # un-exports the variable named by $v
	unset "$v" 2>/dev/null || export -n "$v"
done
# shellcheck disable=SC2163 # un-exports the function named by $f
for f in $(compgen -A function); do export -fn "$f"; done
set -a
# shellcheck disable=SC1090,SC1091 # operator-written, checked by check-env.sh
. "$envfile"
set +a
export KEI_RUNTIME_SOCKET_PATH="$sock" KEI_RUNTIME_STATE_DIR="$state" KEI_PROXY_LISTEN_ADDR="127.0.0.1:$port" \
	KEI_TOKENLESS_OWNER_SESSION=true KEI_CREDENTIAL_RELEASE=identity KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=false
echo "start-kei-proxy: serving $name on $sock and 127.0.0.1:$port" >&2
exec "$kp" serve
