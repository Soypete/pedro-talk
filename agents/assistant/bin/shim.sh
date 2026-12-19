#!/usr/bin/env bash
# Credential shim, installed as .agent/bin/<toolId>. Pi's bash tool calls this;
# it runs the real tool, through kei-proxy when a connector reference is present.
#
# Pi runs in kei-lime-pi's tokenless owner mode: its environment holds no Kei
# runtime credential and no session id, only the kei-proxy socket
# (KEI_RUNTIME_SOCKET_PATH). With the tool's connector configured
# (KEI_GMAIL_CONNECTOR_ID for inbox; for web, OpenShell's placeholder for the search key in BRAVE_SEARCH_API_KEY)
# the CLI runs with the live source and
# talks to Kei itself (internal/keiops, Agentware SDK): it authorizes each
# Gmail operation on that socket and gets the provider credential released for
# that call only. Without it, the CLI reads the offline fixture. The live path
# refuses to run without the socket path rather than reach a default
# (possibly another installation's) kei-proxy. The shim never runs the CLI
# directly: it runs tools/bin/<tool>-run (bin/strip-run.sh), which removes any
# Kei runtime credential variables (defense in depth) and execs the CLI.
#
# The model may only supply the subcommand and its flags: a first argument that
# starts with "-" is refused so it cannot pick --source or --fixture itself.
set -euo pipefail

tool=$(basename "$0")
here=$(cd "$(dirname "$0")" && pwd -P)
root=${AGENT_ROOT:-$(cd "$here/../.." && pwd -P)}
run="$root/tools/bin/$tool-run"

# Per-tool variable whose presence selects the live source (not a secret: the
# web CLI refuses anything but the placeholder).
case "$tool" in
	inbox) var=KEI_GMAIL_CONNECTOR_ID; source_name=gmail ;;
	web) var=BRAVE_SEARCH_API_KEY; source_name=brave ;;
	*) var=""; source_name="" ;;
esac

if [ "$#" -gt 0 ] && [ "${1#-}" != "$1" ]; then
	echo '{"error":"flag_not_allowed"}' >&2
	exit 2
fi

live=""
[ -n "$var" ] && live=${!var:-}
if [ -n "$live" ]; then
	[ -n "${KEI_RUNTIME_SOCKET_PATH:-}" ] || { echo '{"error":"socket_missing"}' >&2; exit 2; }
	exec "$run" --source "$source_name" "$@"
fi
exec "$run" --source fixture "$@"
