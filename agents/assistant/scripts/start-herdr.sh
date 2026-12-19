#!/usr/bin/env bash
# DEPRECATED: the template's runtime is an OpenShell sandbox per agent
# (images/agent, cmd/runtask; see docs/openshell.md). This script still works
# for local development under herdr and is kept until callers have moved.
#
# Start the agent under herdr: checks -> worktree -> env/tools -> pane -> pi.
#   scripts/start-herdr.sh <dir> [--socket PATH] [--proxy-env FILE]
#       [--kei-agent-id UUID] [--model-profile-id UUID] [--machine M] [--policy-applied]
# <dir> must be a git repo (scripts/new-agent.sh makes one). The herdr worktree
# is the unit: tools, shims, env, Pi's cwd and the Kei path policy all live in it.
# Needs KEI_LIME_PI and a running kei-proxy, which alone holds the runtime
# credential: the agent's own (scripts/start-kei-proxy.sh <dir>; socket
# <dir>/.agent/proxy/kei.sock, the default) or a shared one for the host
# (start-kei-proxy.sh --shared <home>; pass --socket <home>/proxy/kei.sock, and
# <dir>/.agent/proxy.env is then not needed).
# Pi's model comes from the Kei model profile, re-read on every start:
# scripts/resolve-model.sh (the token from the kei-proxy's proxy.env, by
# environment only) writes <dir>/.agent/pi/models.json, outside the worktree,
# and the pane points Pi at it with PI_CODING_AGENT_DIR. The profile is
# agent.json "modelProfileId" (a UUID, or "default" for the agent's default),
# or --model-profile-id; --kei-agent-id selects the Kei agent (default: the
# runtime's default agent). --proxy-env defaults to <dir>/.agent/proxy.env, or
# with --socket <home>/proxy/kei.sock to <home>/proxy.env.
# Pi runs in kei-lime-pi's tokenless owner mode on that kei-proxy's socket and
# never gets KEI_RUNTIME_TOKEN or KEI_SESSION_ID. Only paths appear on command
# lines. The worktree copy of .agent/env (no credential) exists only from just
# before the pane sources it until the pane removes it. Pi is not started unless
# --policy-applied acknowledges that policy/apply.sh was run for the worktree
# (Kei is not queried).
set -euo pipefail

echo "start-herdr.sh: deprecated; the runtime is OpenShell (docs/openshell.md)" >&2

usage() { echo "usage: start-herdr.sh <dir> [--socket PATH] [--proxy-env FILE] [--kei-agent-id UUID] [--model-profile-id UUID] [--machine M] [--policy-applied]" >&2; exit 2; }
dir=${1:-}
[ -n "$dir" ] && [ -d "$dir" ] || usage
shift
machine=()
acked=0
sock=""
socket_set=0
pf=""
kei_agent=""
profile=""
while [ $# -gt 0 ]; do
	case "$1" in
		--socket) [ $# -ge 2 ] || usage; sock=$2; socket_set=1; shift 2 ;;
		--proxy-env) [ -n "${2:-}" ] || usage; pf=$2; shift 2 ;;
		--kei-agent-id) [ -n "${2:-}" ] || usage; kei_agent=$2; shift 2 ;;
		--model-profile-id) [ -n "${2:-}" ] || usage; profile=$2; shift 2 ;;
		--machine) [ -n "${2:-}" ] || usage; machine=(--machine "$2"); shift 2 ;;
		--policy-applied) acked=1; shift ;;
		*) usage ;;
	esac
done
dir=$(cd "$dir" && pwd -P)
here=$(cd "$(dirname "$0")" && pwd -P)

if [ "$socket_set" = 1 ]; then
	# A shared kei-proxy: only the pane env is this agent's.
	"$here/check-env.sh" --agent-env "$dir" >/dev/null
	# The path is put in single quotes in the pane command: absolute, and only
	# characters that need no quoting.
	case "$sock" in
		/*) ;;
		*) echo "start-herdr: bad_socket: --socket must be an absolute path" >&2; exit 1 ;;
	esac
	case "$sock" in
		*[!A-Za-z0-9._/-]*) echo "start-herdr: bad_socket: --socket may contain only A-Z a-z 0-9 . _ / -" >&2; exit 1 ;;
	esac
	hint="scripts/start-kei-proxy.sh --shared <home> --port <port>"
	# start-kei-proxy.sh --shared <home> keeps its credential in <home>/proxy.env.
	[ -n "$pf" ] || pf="$(dirname "$(dirname "$sock")")/proxy.env"
	"$here/check-env.sh" --proxy-env "$pf" >/dev/null
else
	"$here/check-env.sh" "$dir" >/dev/null
	# This agent's own kei-proxy socket (keep in sync with start-kei-proxy.sh).
	sock="$dir/.agent/proxy/kei.sock"
	hint="scripts/start-kei-proxy.sh $dir"
	if [ -n "$pf" ]; then "$here/check-env.sh" --proxy-env "$pf" >/dev/null; else pf="$dir/.agent/proxy.env"; fi
fi
# Pi's agent dir (models.json from the Kei model profile), outside the worktree.
# It is single-quoted into the pane command.
pidir="$dir/.agent/pi"
case "$pidir" in
	*[!A-Za-z0-9._/-]*) echo "start-herdr: bad_path: $dir may contain only A-Z a-z 0-9 . _ / -" >&2; exit 1 ;;
esac
# The model profile: --model-profile-id, else agent.json modelProfileId unless
# it is "default" (the agent's default profile). resolvemodel checks UUIDs.
if [ -z "$profile" ]; then
	profile=$(sed -n 's/.*"modelProfileId"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$dir/agent.json" | head -n1)
	[ "$profile" != default ] || profile=""
fi
model_ids=()
[ -z "$kei_agent" ] || model_ids+=(--agent-id "$kei_agent")
[ -z "$profile" ] || model_ids+=(--profile-id "$profile")
# The socket can only be checked here when herdr runs on this machine.
if [ ${#machine[@]} -eq 0 ] && [ ! -S "$sock" ]; then
	echo "start-herdr: kei_proxy_not_running: start it first: $hint" >&2
	exit 1
fi

# piargs <dir> [--models FILE] prints the Pi flags, including
# -e <dir>/guard/guard.ts and, with --models, the profile's provider and model.
piargs() {
	if [ -n "${PIARGS:-}" ]; then
		"$PIARGS" "$@"
	else
		(cd "$here/.." && go run ./cmd/piargs "$@")
	fi
}
# Check the Pi flags first: if this fails nothing has been created or started.
args_out=$(piargs "$dir")
[ -n "$args_out" ] || { echo "start-herdr: piargs_empty" >&2; exit 1; }

id=$(sed -n 's/.*"id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$dir/agent.json" | head -n1)
[ -n "$id" ] || { echo "start-herdr: id_missing" >&2; exit 1; }
tools=$(tr -d '\n' <"$dir/agent.json" | sed -n 's/.*"toolIds"[[:space:]]*:[[:space:]]*\[\([^]]*\)\].*/\1/p' | grep -o '"[^"]*"' | tr -d '"')

h() { herdr ${machine[@]+"${machine[@]}"} "$@"; }

created=$(h worktree create --cwd "$dir" --branch "agent/$id" --label "$id" 2>/dev/null) \
	|| created=$(h worktree open --cwd "$dir" --branch "agent/$id" --label "$id")
pane=$(printf '%s' "$created" | sed -n 's/.*"pane_id":"\([^"]*\)".*/\1/p' | head -n1)
wt=$(printf '%s' "$created" | sed -n 's/.*"checkout_path":"\([^"]*\)".*/\1/p' | head -n1)
[ -n "$pane" ] && [ -n "$wt" ] || { echo "start-herdr: worktree_unparsed" >&2; exit 1; }

# Everything the agent uses lives in the worktree.
${MAKE:-make} -C "$wt" build >/dev/null
mkdir -p "$wt/.agent/bin" "$wt/.agent/sessions" "$wt/out"
rm -f "$wt/.agent/env"
shim="$wt/bin/shim.sh"; [ -f "$shim" ] || shim="$dir/bin/shim.sh"
for t in $tools; do
	cp "$shim" "$wt/.agent/bin/$t"
	chmod 755 "$wt/.agent/bin/$t"
done

echo "worktree: $wt"
echo "apply the Kei policy for this worktree, then re-run with --policy-applied:"
echo "  KEI_WORKSPACE=<workspace-id> $wt/policy/apply.sh \"$wt\" --run"
if [ "$acked" != 1 ]; then
	echo "start-herdr: policy_not_confirmed" >&2
	exit 1
fi

# Pi's model from the Kei model profile, resolved now (every start). On any
# failure Pi is not started: there is no fallback model.
if ! "$here/resolve-model.sh" --proxy-env "$pf" --socket "$sock" --out "$pidir" --worktree "$wt" ${model_ids[@]+"${model_ids[@]}"}; then
	echo "start-herdr: model_profile_unresolved: Pi not started" >&2
	exit 1
fi

# Build the flags again for the worktree, so Pi loads the worktree's guard and
# the profile's model.
args_out=$(piargs "$wt" --models "$pidir/models.json")
[ -n "$args_out" ] || { echo "start-herdr: piargs_empty" >&2; exit 1; }
args=()
while IFS= read -r l; do args+=("$l"); done <<<"$args_out"

# The pane env enters the worktree only now, and the pane removes it as soon as
# it has sourced it (<dir>/.agent/env stays, so a restart copies it again;
# proxy.env never enters the worktree). Order matters: BASH_ENV/ENV/PS4 are
# unset before anything runs, the env file is sourced before PATH is set
# (check-env.sh also refuses PATH in it), the runtime credential and session id
# are dropped in case the operator's shell had them, and owner mode, this
# agent's socket, Pi's agent dir (the profile's models.json) and .agent/bin
# first on PATH are set last. The guard re-checks the Kei settings when Pi
# loads.
(umask 077; cp "$dir/.agent/env" "$wt/.agent/env"); chmod 600 "$wt/.agent/env"
sleep "${HERDR_PANE_SETTLE:-1}"
# Bash start-up inputs are dropped too: PS4 (runs with xtrace), SHELLOPTS and
# BASHOPTS (readonly in bash, so they are un-exported there) and exported
# functions (BASH_FUNC_*; zsh does not pass those on).
# shellcheck disable=SC2016 # expanded by the pane shell, not here
scrub='[ -n "${BASH_VERSION:-}" ] && { export -n SHELLOPTS BASHOPTS; for f in $(compgen -A function); do export -fn "$f"; done; }'
h pane run "$pane" "unset BASH_ENV ENV PS4; unset SHELLOPTS BASHOPTS 2>/dev/null; cd '$wt'; set -a; . '$wt/.agent/env'; set +a; rm -f '$wt/.agent/env'; $scrub; unset KEI_RUNTIME_TOKEN KEI_SESSION_ID KEI_RUNTIME_CONTROL_PLANE_URL KEI_PI_MODEL_PROFILE KEI_PI_MODEL_PROFILE_ID KEI_PI_MODEL_API_KEY AGENT_WEB BRAVE_SEARCH_API_KEY; export KEI_PI_SESSION_MODE=owner KEI_RUNTIME_SOCKET_PATH='$sock' PI_CODING_AGENT_DIR='$pidir' AGENT_ROOT='$wt' PATH='$wt/.agent/bin':\"\$PATH\""
h agent start "$id" --kind pi --pane "$pane" -- "${args[@]}"
echo "started $id in pane $pane ($wt)"
