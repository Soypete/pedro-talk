#!/usr/bin/env bash
# Verify an agent's two env files without printing any value:
#   <dir>/.agent/env        sourced by the pane and inherited by Pi. Mode 0600.
#                           No runtime credential: it must not set
#                           KEI_RUNTIME_TOKEN, KEI_SESSION_ID,
#                           KEI_RUNTIME_CONTROL_PLANE_URL, KEI_PI_MODEL_PROFILE(_ID),
#                           KEI_PI_MODEL_API_KEY, PI_CODING_AGENT_DIR (start-herdr
#                           sets it to the dir holding the Kei profile's
#                           models.json), GMAIL_ACCESS_TOKEN (Gmail goes
#                           through Kei now), AGENT_WEB or
#                           BRAVE_SEARCH_API_KEY (web works only in a run-task
#                           sandbox) or a KEI_PI_SESSION_MODE other than owner.
#   <dir>/.agent/proxy.env  read only by scripts/start-kei-proxy.sh for this
#                           agent's kei-proxy. Mode 0600, KEI_RUNTIME_TOKEN and
#                           KEI_RUNTIME_CONTROL_PLANE_URL required, and it must
#                           not turn tokenless owner sessions off
#                           (KEI_TOKENLESS_OWNER_SESSION other than true, or
#                           KEI_RUNTIME_DEPLOYMENT=server without it: reason
#                           env_owner_session_off).
#   check-env.sh --proxy-env <file> checks only a shared kei-proxy's file.
#   check-env.sh --agent-env <dir> checks only <dir>/.agent/env (an agent
#   that uses a shared kei-proxy has no proxy.env of its own).
# Neither may set keys that change what a shell, Pi, kei-proxy or their
# children run (PATH, BASH_ENV, ENV, SHELLOPTS, BASHOPTS, PS4, LD_*, DYLD_*,
# NODE_OPTIONS) or define shell functions (set -a would export them).
# Prints one-line reasons only; never prints values.
set -euo pipefail

usage() { echo "usage: check-env.sh <dir> | --agent-env <dir> | --proxy-env <file>" >&2; exit 2; }
dir=${1:-}
[ -n "$dir" ] || usage
proxy_only=0
agent_only=0
if [ "$dir" = --proxy-env ]; then
	[ -n "${2:-}" ] || usage
	proxy_only=1; pf=$2; f=""
elif [ "$dir" = --agent-env ]; then
	[ -n "${2:-}" ] || usage
	agent_only=1; f="$2/.agent/env"; pf=""
else
	f="$dir/.agent/env"
	pf="$dir/.agent/proxy.env"
fi

# Lines that are not comments.
code() { grep -v '^[[:space:]]*#' "$1" || true; }

# exists and mode 600
check_file() {
	[ -f "$1" ] || { echo "env_missing: $1 not found" >&2; exit 1; }
	local mode
	mode=$(stat -f '%Lp' "$1" 2>/dev/null || stat -c '%a' "$1")
	[ "$mode" = 600 ] || { echo "env_mode: $1 must be mode 600, is $mode" >&2; exit 1; }
}

# An assignment of a key matching the ERE $2 anywhere on a line (also after
# export, readonly or another assignment, and as +=). Prints the key name only.
refuse_keys() { # file, key-ERE
	local re="(^|[[:space:];&|])($2)\\+?="
	if code "$1" | grep -Eq "$re"; then
		local k
		k=$(code "$1" | grep -Eo "$re" | head -n1 | sed -E 's/^[^A-Z_]*//; s/\+?=$//')
		echo "env_forbidden_key: $k must not be set in $1" >&2
		exit 1
	fi
}

refuse_exec_inputs() { # file
	refuse_keys "$1" 'PATH|BASH_ENV|ENV|SHELLOPTS|BASHOPTS|PS4|LD_[A-Za-z0-9_]*|DYLD_[A-Za-z0-9_]*|NODE_OPTIONS'
	# A function definition: "name()" or "function name".
	if code "$1" | grep -Eq '(^|[[:space:];&|])([A-Za-z_][A-Za-z0-9_.:-]*[[:space:]]*\([[:space:]]*\)|function[[:space:]]+[A-Za-z_])'; then
		echo "env_forbidden_key: shell function definitions must not be in $1" >&2
		exit 1
	fi
}

# proxy.env: the credential, for kei-proxy only; owner sessions stay on.
check_proxy_env() {
	check_file "$pf"
	refuse_exec_inputs "$pf"
	for k in KEI_RUNTIME_TOKEN KEI_RUNTIME_CONTROL_PLANE_URL; do
		grep -Eq "^(export[[:space:]]+)?$k=." "$pf" || { echo "env_incomplete: $k missing in $pf" >&2; exit 1; }
	done
	local on=0 a
	while IFS= read -r a; do
		case "$a" in
			KEI_TOKENLESS_OWNER_SESSION=true | 'KEI_TOKENLESS_OWNER_SESSION="true"' | "KEI_TOKENLESS_OWNER_SESSION='true'") on=1 ;;
			*) echo "env_owner_session_off: KEI_TOKENLESS_OWNER_SESSION must be true (or unset) in $pf" >&2; exit 1 ;;
		esac
	done < <(code "$pf" | grep -Eo '(^|[[:space:];&|])KEI_TOKENLESS_OWNER_SESSION\+?=[^[:space:];&|]*' | sed -E 's/^[[:space:];&|]//')
	if [ "$on" = 0 ] && code "$pf" | grep -Eq '(^|[[:space:];&|])KEI_RUNTIME_DEPLOYMENT\+?='; then
		echo "env_owner_session_off: KEI_RUNTIME_DEPLOYMENT in $pf needs KEI_TOKENLESS_OWNER_SESSION=true" >&2
		exit 1
	fi
}

if [ "$proxy_only" = 1 ]; then
	check_proxy_env
	echo "env_ok"
	exit 0
fi

check_file "$f"
[ "$agent_only" = 1 ] || check_file "$pf"

# .agent/env: Pi runs in kei-lime-pi's tokenless owner mode, so it never holds
# the runtime credential or a named session, and does not look up a Kei model
# profile itself (that runs kei-proxy as Pi's child and needs the credential in
# Pi): start-herdr resolves the profile before Pi starts and sets
# PI_CODING_AGENT_DIR.
refuse_exec_inputs "$f"
refuse_keys "$f" 'KEI_RUNTIME_TOKEN|KEI_SESSION_ID|KEI_RUNTIME_CONTROL_PLANE_URL|KEI_PI_MODEL_PROFILE|KEI_PI_MODEL_PROFILE_ID|KEI_PI_MODEL_API_KEY|PI_CODING_AGENT_DIR|GMAIL_ACCESS_TOKEN|AGENT_WEB|BRAVE_SEARCH_API_KEY'
# Every KEI_PI_SESSION_MODE assignment must be owner (start-herdr also sets it).
while IFS= read -r a; do
	case "$a" in
		KEI_PI_SESSION_MODE=owner | 'KEI_PI_SESSION_MODE="owner"' | "KEI_PI_SESSION_MODE='owner'") ;;
		*) echo "env_forbidden_key: KEI_PI_SESSION_MODE must be owner (or unset) in $f" >&2; exit 1 ;;
	esac
done < <(code "$f" | grep -Eo '(^|[[:space:];&|])KEI_PI_SESSION_MODE\+?=[^[:space:];&|]*' | sed -E 's/^[[:space:];&|]//')

[ "$agent_only" = 1 ] || check_proxy_env
echo "env_ok"
