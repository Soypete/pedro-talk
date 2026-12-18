#!/usr/bin/env bash
# Create an agent's web search provider on the OpenShell gateway. Run it in
# your own terminal:
#
#   scripts/create-search-provider.sh <agent>
#
# It asks for the Brave Search API key without showing it, and runs:
#
#   openshell provider create --name search-<agent> --type brave-search --credential BRAVE_SEARCH_API_KEY
#
# with the key in that command's environment only: never on a command line, in
# the shell history, in a file or in the output. Without a terminal it refuses,
# so the key cannot come from a pipe or a file. If the gateway does not have
# the brave-search profile yet, it imports openshell/providers/brave-search.yaml
# first. Then create the sandbox with scripts/create-sandbox.sh --search-provider.
#
# OPENSHELL overrides the openshell binary (tests use a stub). Exit 0 on
# success, 2 on bad usage, no terminal or a bad key, else openshell's code.
set +x
set -euo pipefail

die() { echo "create-search-provider: $1" >&2; exit "${2:-2}"; }
here=$(cd "$(dirname "$0")/.." && pwd -P)
openshell=${OPENSHELL:-openshell}

[ $# -eq 1 ] || die "usage: create-search-provider.sh <agent> (the key is asked for, never an argument)"
agent=$1
[[ $agent =~ ^[a-z][a-z0-9-]{0,40}$ ]] || die "bad agent name (want ^[a-z][a-z0-9-]{0,40}\$)"
[ -t 0 ] && [ -t 2 ] || die "run this in a terminal: the key must be typed or pasted there"

if ! "$openshell" provider profile export brave-search >/dev/null 2>&1 </dev/null; then
	rc=0
	"$openshell" provider profile import -f "$here/openshell/providers/brave-search.yaml" </dev/null || rc=$?
	[ "$rc" -eq 0 ] || die "openshell provider profile import failed (exit $rc)" "$rc"
fi

# Show input again however this ends.
tty=$(stty -g)
trap 'stty "$tty"' EXIT
trap 'echo >&2; exit 130' INT TERM HUP
stty -echo
key=""
IFS= read -rsp "Brave Search API key (hidden): " key || true
echo >&2
if [[ ! $key =~ ^[A-Za-z0-9_-]+$ ]] || [ "${#key}" -lt 16 ] || [ "${#key}" -gt 256 ]; then
	key=""
	die "that is not an API key (16 to 256 letters, digits, - or _); nothing was created"
fi

# The assignment prefix puts the key in openshell's environment only. Its
# output is held back, and not shown if the key is in it.
rc=0
out=$(BRAVE_SEARCH_API_KEY=$key "$openshell" provider create \
	--name "search-$agent" --type brave-search --credential BRAVE_SEARCH_API_KEY 2>&1 </dev/null) || rc=$?
case "$out" in
*"$key"*) echo "create-search-provider: openshell's output held the key and is not shown" >&2 ;;
"") ;;
*) printf '%s\n' "$out" ;;
esac
key="" out=""
[ "$rc" -eq 0 ] || die "openshell provider create failed (exit $rc)" "$rc"
echo "created provider search-$agent (type brave-search)"
