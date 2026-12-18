#!/usr/bin/env bash
# Write a Pi agent's model provider from its Kei model profile.
#   scripts/resolve-model.sh --proxy-env <file> --socket <kei.sock> --out <pi-agent-dir>
#       --worktree <worktree> [--agent-id UUID] [--profile-id UUID]
# Runs beside the kei-proxy that serves <kei.sock>, as the operator, before Pi
# starts (start-herdr.sh calls it on every start, so a profile change applies
# on restart). It runs cmd/resolvemodel, which asks kei-proxy for the profile
# (GET /v1/model-config, a token-authenticated socket route) and writes
# <pi-agent-dir>/models.json: endpoint, model id and API kind, and for an
# api_key profile a "!command" that reads its secret_ref with your own cloud
# identity (never the key). <pi-agent-dir> must be outside the worktree.
# The runtime token comes from <file> (checked by check-env.sh --proxy-env)
# and reaches cmd/resolvemodel by environment only, never argv, as in
# start-kei-proxy.sh; nothing else from the caller's environment is passed
# except a few system variables (PATH is kept: it finds aws, az or gcloud).
# Prints reason codes only, never values. Set RESOLVEMODEL to a built
# cmd/resolvemodel to skip the build.
set -euo pipefail

usage() { echo "usage: resolve-model.sh --proxy-env FILE --socket PATH --out DIR --worktree DIR [--agent-id UUID] [--profile-id UUID]" >&2; exit 2; }
pf="" sock="" out="" wt=""
ids=()
while [ $# -gt 0 ]; do
	case "$1" in
		--proxy-env) [ -n "${2:-}" ] || usage; pf=$2; shift 2 ;;
		--socket) [ -n "${2:-}" ] || usage; sock=$2; shift 2 ;;
		--out) [ -n "${2:-}" ] || usage; out=$2; shift 2 ;;
		--worktree) [ -n "${2:-}" ] || usage; wt=$2; shift 2 ;;
		--agent-id | --profile-id) [ -n "${2:-}" ] || usage; ids+=("$1" "$2"); shift 2 ;;
		*) usage ;;
	esac
done
[ -n "$pf" ] && [ -n "$sock" ] && [ -n "$out" ] && [ -n "$wt" ] || usage
here=$(cd "$(dirname "$0")" && pwd -P)

"$here/check-env.sh" --proxy-env "$pf" >/dev/null

bin=${RESOLVEMODEL:-}
tmpd=""
if [ -z "$bin" ]; then
	tmpd=$(mktemp -d)
	trap 'rm -rf "$tmpd"' EXIT
	(cd "$here/.." && go build -o "$tmpd/resolvemodel" ./cmd/resolvemodel)
	bin="$tmpd/resolvemodel"
fi
[ -x "$bin" ] || { echo "resolve-model: resolvemodel_not_found" >&2; exit 1; }

# Run in a subshell with the caller's environment dropped (except a few system
# variables), then proxy.env loaded: the token is in this child's environment
# only. bash keeps SHELLOPTS/BASHOPTS readonly, so those are un-exported.
(
	keep=" HOME PATH TMPDIR USER LOGNAME LANG LC_ALL TZ "
	for v in $(compgen -e); do
		case "$keep" in *" $v "*) continue ;; esac
		# shellcheck disable=SC2163 # un-exports the variable named by $v
		unset "$v" 2>/dev/null || export -n "$v"
	done
	# shellcheck disable=SC2163 # un-exports the function named by $f
	for f in $(compgen -A function); do export -fn "$f"; done
	set -a
	# shellcheck disable=SC1090 # operator-written, checked by check-env.sh
	. "$pf"
	set +a
	exec "$bin" --socket "$sock" --out "$out" --worktree "$wt" ${ids[@]+"${ids[@]}"}
)
