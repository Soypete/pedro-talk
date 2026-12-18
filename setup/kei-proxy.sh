#!/usr/bin/env bash
# kei-proxy for Pedro's worker. It has its own state folder, socket and port, so it never touches the
# kei-proxy of Claude Code or others on this Mac. The credential goes to kei-proxy through the
# environment only, never as an argument or into a log.
. "$(dirname "$0")/lib.sh"
[ -f "$CRED" ] || die "missing $CRED (docs/setup.md, Kei)"
[ "$(stat -f %Lp "$CRED")" = 600 ] || die "only you may read the credential. Run: chmod 600 $CRED"
PROXY=$(command -v kei-proxy) || die "kei-proxy is missing (docs/setup.md, Programs)"
RUN=$PEDRO_HOME/run STATE=$PEDRO_HOME/kei/agents/pedro-voice.state
mkdir -p "$RUN" "$STATE"
# Start from a clean environment, so no other Kei setting leaks in.
for v in $(compgen -e); do case "$v" in HOME | PATH | TMPDIR | USER | LANG) ;; *) unset "$v" 2>/dev/null || true ;; esac; done
IFS= read -r KEI_RUNTIME_TOKEN <"$CRED" || [ -n "$KEI_RUNTIME_TOKEN" ]
export KEI_RUNTIME_TOKEN="${KEI_RUNTIME_TOKEN#KEI_RUNTIME_TOKEN=}"
export KEI_RUNTIME_CONTROL_PLANE_URL="https://app.haikeilabs.com"
export KEI_RUNTIME_VERSION="pedro-voice-dev"
export KEI_RUNTIME_STATE_DIR="$STATE"
export KEI_RUNTIME_SOCKET_PATH="$RUN/kei.sock"
export KEI_PROXY_LISTEN_ADDR="127.0.0.1:0"
# Never rewrite the Claude Code, Codex or OpenCode config from this runtime.
export KEI_PROXY_HARNESS_RESYNC_INTERVAL="off"
"$PROXY" runtime bootstrap | /usr/bin/env -u KEI_RUNTIME_TOKEN "$PY" -c '
import json, sys
d = json.load(sys.stdin)
print(json.dumps({k: d.get(k) for k in ("installation_id", "status", "binding_status", "workspace_id", "agent_id")}))'
exec "$PROXY" serve
