#!/usr/bin/env bash
# Offline test for bin/shim.sh: each tool's live source is chosen only by its own
# variable, and only with the kei-proxy socket path set.
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd -P)
TMP=$(mktemp -d)
cleanup() {
	rm -f "$TMP"/agent/.agent/bin/{inbox,web} "$TMP"/agent/tools/bin/{inbox,web}-run
	rmdir "$TMP"/agent/{.agent/bin,.agent,tools/bin,tools} "$TMP/agent" "$TMP"
}
trap cleanup EXIT
fails=0
expect() {
	if [ "$2" = "$3" ]; then echo "ok   - $1"; else echo "FAIL - $1: got '$2' want '$3'"; fails=$((fails + 1)); fi
}

R="$TMP/agent"
mkdir -p "$R/.agent/bin" "$R/tools/bin"
for t in inbox web; do
	install -m 755 "$HERE/bin/shim.sh" "$R/.agent/bin/$t"
	printf '#!/bin/sh\necho "%s $*"\n' "$t" >"$R/tools/bin/$t-run"
	chmod 755 "$R/tools/bin/$t-run"
done

# shim <tool> [VAR=value ...]: run the tool's shim with "x" as its subcommand.
shim() {
	local t=$1 rc=0 out
	shift
	out=$(env -i PATH=/usr/bin:/bin AGENT_ROOT="$R" "$@" "$R/.agent/bin/$t" "${sub:-x}" 2>&1) || rc=$?
	echo "$out rc=$rc"
}
sock=KEI_RUNTIME_SOCKET_PATH=/tmp/s/kei.sock

key=BRAVE_SEARCH_API_KEY=openshell:resolve:env:BRAVE_SEARCH_API_KEY
expect "inbox: fixture by default" "$(shim inbox)" "inbox --source fixture x rc=0"
expect "web: fixture by default" "$(shim web)" "web --source fixture x rc=0"
expect "inbox: its connector selects gmail" "$(shim inbox KEI_GMAIL_CONNECTOR_ID=g $sock)" "inbox --source gmail x rc=0"
expect "web: the key's placeholder selects brave" "$(shim web $key $sock)" "web --source brave x rc=0"
expect "Gmail's connector does not make web live" "$(shim web KEI_GMAIL_CONNECTOR_ID=g $sock)" "web --source fixture x rc=0"
expect "the search key does not make mail live" "$(shim inbox $key $sock)" "inbox --source fixture x rc=0"
expect "live without the socket is refused" "$(shim web $key)" '{"error":"socket_missing"} rc=2'
for t in inbox web; do
	expect "$t: a leading flag is refused" "$(sub=--source shim $t)" '{"error":"flag_not_allowed"} rc=2'
done

[ "$fails" -eq 0 ] && echo "PASS" || { echo "$fails failed"; exit 1; }
