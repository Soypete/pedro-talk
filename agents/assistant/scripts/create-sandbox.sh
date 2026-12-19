#!/usr/bin/env bash
# Create an agent's OpenShell sandbox from its image:
#
#   scripts/create-sandbox.sh <agent-dir> --image IMAGE --model-endpoint URL
#       [--model-allowed-ip CIDR]... [--name NAME]
#       [--credential-mount HOST_FILE] [--search-provider]
#
# --search-provider also attaches search-<agent id>
# (scripts/create-search-provider.sh makes it): web search is then live.
# Without it the web tool answers with made-up results.
#
# Default (the provider model): attach the agent's Kei runtime provider,
# --provider kei-<agent id> (scripts/create-kei-provider.sh makes it), and
# generate the sandbox policy with --kei-provider, so kei-proxy's control-plane
# rule is the provider profile's exact routes. Nothing about the credential is
# read here.
#
# --credential-mount HOST_FILE (the fallback): no provider; the file is bind-mounted read-only at
# /run/kei/credential through --driver-config-json. The podman gateway must
# allow it (docs/openshell.md, "Local podman"). The file is never read here,
# only named.
#
# The policy is written to a temp file and removed afterwards. OPENSHELL
# overrides the openshell binary, SANDBOXPOLICY the policy generator (tests).
set -euo pipefail

die() { echo "create-sandbox: $1" >&2; exit 2; }
here=$(cd "$(dirname "$0")/.." && pwd -P)
openshell=${OPENSHELL:-openshell}

[ $# -ge 1 ] || die "usage: create-sandbox.sh <agent-dir> --image IMAGE --model-endpoint URL [--model-allowed-ip CIDR]... [--name NAME] [--credential-mount HOST_FILE] [--search-provider]"
agent=$1
shift
[ -f "$agent/agent.json" ] || die "$agent has no agent.json"
id=$(sed -n 's/^[[:space:]]*"id"[[:space:]]*:[[:space:]]*"\([a-z][a-z0-9-]*\)".*/\1/p' "$agent/agent.json" | head -1)
[ -n "$id" ] || die "agent.json has no id"

image="" endpoint="" name="" mount="" search=""
ips=()
while [ $# -gt 0 ]; do
	case "$1" in
	--image) image=${2:?}; shift 2 ;;
	--model-endpoint) endpoint=${2:?}; shift 2 ;;
	--model-allowed-ip) ips+=(--model-allowed-ip "${2:?}"); shift 2 ;;
	--name) name=${2:?}; shift 2 ;;
	--credential-mount) mount=${2:?}; shift 2 ;;
	--search-provider) search=1; shift ;;
	*) die "unknown argument $1" ;;
	esac
done
[ -n "$image" ] && [ -n "$endpoint" ] || die "--image and --model-endpoint are required"
name=${name:-$id}
[[ $name =~ ^[a-z][a-z0-9-]*$ ]] || die "bad sandbox name"
[ "${#name}" -le 19 ] || die "sandbox name $name has ${#name} characters; OpenShell allows at most 19 (pass a shorter --name)"
[[ $image =~ ^[A-Za-z0-9./:@_-]+$ ]] || die "bad image reference"

policy=$(mktemp "${TMPDIR:-/tmp}/sandbox-policy.XXXXXX")
trap 'rm -f "$policy"' EXIT
gen=(--agent "$agent" --model-endpoint "$endpoint" ${ips[@]+"${ips[@]}"} --format yaml)
[ -n "$mount" ] || gen+=(--kei-provider)
if [ -n "${SANDBOXPOLICY:-}" ]; then
	"$SANDBOXPOLICY" "${gen[@]}" >"$policy"
else
	(cd "$here" && go run ./cmd/sandboxpolicy "${gen[@]}") >"$policy"
fi

args=(sandbox create --name "$name" --from "$image" --policy "$policy"
	--no-auto-providers --no-tty --detach)
if [ -n "$mount" ]; then
	case "$mount" in /*) ;; *) die "--credential-mount needs an absolute host path" ;; esac
	[[ $mount =~ ^[A-Za-z0-9/._-]+$ ]] || die "--credential-mount path has unexpected characters"
	args+=(--driver-config-json "{\"podman\":{\"mounts\":[{\"type\":\"bind\",\"source\":\"$mount\",\"target\":\"/run/kei/credential\",\"read_only\":true}]}}")
else
	args+=(--provider "kei-$id")
fi
[ -z "$search" ] || args+=(--provider "search-$id")
"$openshell" "${args[@]}"
