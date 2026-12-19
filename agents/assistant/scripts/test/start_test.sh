#!/usr/bin/env bash
# Offline tests for the policy, shim and herdr start scripts. No herdr, kei-proxy
# or network is needed: stub executables on a temp PATH stand in for them.
set -eu
ROOT=$(cd "$(dirname "$0")/../.." && pwd -P)
# A short temp dir: socket paths must fit kei-proxy's 95-byte limit.
TMP=$(cd "$(mktemp -d /tmp/pat.XXXXXX)" && pwd -P)
trap 'rm -rf "$TMP"' EXIT
fail=0
ok()  { echo "ok   - $1"; }
bad() { echo "FAIL - $1"; fail=1; }
check() { # name, expected-exit, actual-exit
	if [ "$2" = "$3" ]; then ok "$1"; else bad "$1 (exit $3, want $2)"; fi
}
contains() { case "$2" in *"$3"*) ok "$1" ;; *) bad "$1 (missing '$3' in: $2)" ;; esac; }
lacks() { case "$2" in *"$3"*) bad "$1 (found '$3')" ;; *) ok "$1" ;; esac; }

SECRET="s3cr3t-planted-value-9f2a"

# An agent's two env files: .agent/env for the pane (no credential) and
# .agent/proxy.env for its kei-proxy only (the runtime credential).
mkagent() { # dir
	mkdir -p "$1/.agent"
	printf 'KEI_PI_SESSION_MODE=owner\nKEI_GMAIL_CONNECTOR_ID=conn-1\n' >"$1/.agent/env"
	chmod 600 "$1/.agent/env"
	printf 'KEI_RUNTIME_TOKEN=%s\nKEI_RUNTIME_CONTROL_PLANE_URL=https://cp.planted.invalid\n' "$SECRET" >"$1/.agent/proxy.env"
	chmod 600 "$1/.agent/proxy.env"
}

# --- check-env.sh ---
A="$TMP/a1"; mkdir -p "$A"
out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
check "env missing exits 1" 1 "$rc"; contains "env missing reason" "$out" env_missing

mkagent "$A"; chmod 644 "$A/.agent/env"
out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
check "mode 644 exits 1" 1 "$rc"; contains "mode reason" "$out" env_mode
lacks "mode output has no secret" "$out" "$SECRET"

mkagent "$A"
out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
check "valid env exits 0" 0 "$rc"; contains "valid env reason" "$out" env_ok
lacks "valid output has no secret" "$out" "$SECRET"

# The templates, copied as documented, pass.
cp "$ROOT/.env.example" "$A/.agent/env"; cp "$ROOT/proxy.env.example" "$A/.agent/proxy.env"; chmod 600 "$A/.agent/env" "$A/.agent/proxy.env"
out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
check "the two env templates pass check-env" 0 "$rc"

# proxy.env: only kei-proxy reads it; mode 0600 with both keys.
mkagent "$A"; rm "$A/.agent/proxy.env"
out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
check "proxy.env missing exits 1" 1 "$rc"; contains "proxy.env missing reason" "$out" "env_missing: $A/.agent/proxy.env"

mkagent "$A"; chmod 644 "$A/.agent/proxy.env"
out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
check "proxy.env mode 644 exits 1" 1 "$rc"; contains "proxy.env mode reason" "$out" "env_mode: $A/.agent/proxy.env"
lacks "proxy.env mode output has no secret" "$out" "$SECRET"

for k in KEI_RUNTIME_TOKEN KEI_RUNTIME_CONTROL_PLANE_URL; do
	mkagent "$A"; grep -v "^$k=" "$A/.agent/proxy.env" >"$A/.agent/p.tmp"; mv "$A/.agent/p.tmp" "$A/.agent/proxy.env"; chmod 600 "$A/.agent/proxy.env"
	out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
	check "proxy.env without $k exits 1" 1 "$rc"; contains "proxy.env without $k reason" "$out" "env_incomplete: $k missing in $A/.agent/proxy.env"
	lacks "proxy.env without $k output has no secret" "$out" "$SECRET"
done

for line in 'LD_PRELOAD=/tmp/x.so' 'DYLD_INSERT_LIBRARIES=/tmp/x.dylib' 'PATH=/tmp/evil' 'BASH_ENV=/tmp/x'; do
	mkagent "$A"; printf '%s\n' "$line" >>"$A/.agent/proxy.env"
	out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
	check "check-env rejects in proxy.env: $line" 1 "$rc"; contains "proxy.env forbidden reason: $line" "$out" "env_forbidden_key"
	lacks "proxy.env forbidden output has no secret: $line" "$out" "$SECRET"
done

# Tokenless owner mode must stay on in the daemon: proxy.env may not turn it
# off, and a server deployment must turn it on explicitly.
for line in 'KEI_TOKENLESS_OWNER_SESSION=false' 'KEI_TOKENLESS_OWNER_SESSION=0' 'export KEI_TOKENLESS_OWNER_SESSION=no' 'KEI_RUNTIME_DEPLOYMENT=server' 'ENV=production'; do
	mkagent "$A"; printf '%s\n' "$line" >>"$A/.agent/proxy.env"
	out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
	check "check-env refuses owner mode off: $line" 1 "$rc"
	case "$out" in *env_owner_session_off* | *env_forbidden_key*) ok "owner mode off reason: $line" ;; *) bad "owner mode off reason: $line ($out)" ;; esac
	lacks "owner mode off output has no secret: $line" "$out" "$SECRET"
done
for extra in 'KEI_TOKENLESS_OWNER_SESSION=true' 'KEI_TOKENLESS_OWNER_SESSION=true
KEI_RUNTIME_DEPLOYMENT=server'; do
	mkagent "$A"; printf '%s\n' "$extra" >>"$A/.agent/proxy.env"
	out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
	check "check-env accepts owner mode on: $(printf '%s' "$extra" | tr '\n' ' ')" 0 "$rc"
done

# --proxy-env <file>: a shared kei-proxy's credential file only.
mkagent "$A"
out=$("$ROOT/scripts/check-env.sh" --proxy-env "$A/.agent/proxy.env" 2>&1) && rc=0 || rc=$?
check "check-env --proxy-env accepts a valid file" 0 "$rc"
chmod 644 "$A/.agent/proxy.env"
out=$("$ROOT/scripts/check-env.sh" --proxy-env "$A/.agent/proxy.env" 2>&1) && rc=0 || rc=$?
check "check-env --proxy-env refuses 0644" 1 "$rc"; contains "check-env --proxy-env mode reason" "$out" env_mode
mkagent "$A"

# .agent/env must not hold the runtime credential, a named session, or ask
# kei-lime-pi for a model profile (which needs the credential in Pi).
for line in "KEI_RUNTIME_TOKEN=$SECRET" "export KEI_RUNTIME_TOKEN=$SECRET" "A=1 KEI_RUNTIME_TOKEN=$SECRET" \
	'KEI_SESSION_ID=sess-planted-77' 'export KEI_SESSION_ID=s' 'KEI_PI_SESSION_MODE=named' 'KEI_PI_SESSION_MODE="named"' \
	'export KEI_PI_SESSION_MODE=named' 'KEI_PI_SESSION_MODE=other' 'KEI_PI_SESSION_MODE=' 'KEI_PI_SESSION_MODE=owner;KEI_PI_SESSION_MODE=named' \
	'KEI_PI_MODEL_PROFILE=1' 'export KEI_PI_MODEL_PROFILE=1' 'KEI_PI_MODEL_PROFILE_ID=p1' 'KEI_RUNTIME_CONTROL_PLANE_URL=https://cp.planted.invalid' \
	'GMAIL_ACCESS_TOKEN=kei://connectors/c1/access_token' "GMAIL_ACCESS_TOKEN=$SECRET" \
	'PI_CODING_AGENT_DIR=/tmp/other-pi' 'export PI_CODING_AGENT_DIR=/x' "KEI_PI_MODEL_API_KEY=$SECRET" \
	'AGENT_WEB=1' 'export AGENT_WEB=1' "BRAVE_SEARCH_API_KEY=$SECRET"; do
	mkagent "$A"; printf '%s\n' "$line" >>"$A/.agent/env"
	label=${line//$SECRET/<secret>}
	out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
	check "check-env rejects in .agent/env: $label" 1 "$rc"; contains "forbidden key reason: $label" "$out" env_forbidden_key
	lacks "forbidden key output has no secret: $label" "$out" "$SECRET"
	lacks "forbidden key output has no session id: $label" "$out" sess-planted-77
done
for line in 'KEI_PI_SESSION_MODE=owner' 'KEI_PI_SESSION_MODE="owner"' "KEI_PI_SESSION_MODE='owner'" 'export KEI_PI_SESSION_MODE=owner' \
	'KEI_RUNTIME_SOCKET_PATH=/x/kei.sock' '# KEI_RUNTIME_TOKEN=<runtime-token>' 'MY_KEI_SESSION_ID=x'; do
	mkagent "$A"; printf '%s\n' "$line" >>"$A/.agent/env"
	out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
	check "check-env accepts in .agent/env: $line" 0 "$rc"
done

# keys that would change what the pane shell, Pi or its children run
for line in 'PATH=/tmp/evil' 'export PATH=/tmp/evil' 'BASH_ENV=/tmp/x' 'ENV=/tmp/x' 'LD_PRELOAD=/tmp/x.so' \
	'LD_LIBRARY_PATH=/tmp' 'DYLD_INSERT_LIBRARIES=/tmp/x.dylib' 'export DYLD_LIBRARY_PATH=/tmp' 'NODE_OPTIONS=--require=/tmp/x.js' \
	'  PATH=/tmp/evil' 'A=1 PATH=/tmp/evil' 'PATH+=:/tmp/evil' 'readonly BASH_ENV=/tmp/x' \
	'SHELLOPTS=xtrace' 'BASHOPTS=extdebug' 'PS4=$(id)' 'export PS4=x' \
	'inbox() { echo hi; }' 'inbox () { echo hi; }' 'function inbox { echo hi; }' '  function inbox() { :; }' 'f(){ :;}'; do
	mkagent "$A"; printf '%s\n' "$line" >>"$A/.agent/env"
	out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
	check "check-env rejects: $line" 1 "$rc"; contains "forbidden key reason: $line" "$out" env_forbidden_key
	lacks "forbidden key output has no secret: $line" "$out" "$SECRET"
done
for line in 'KEI_GMAIL_CONNECTOR_ID=conn-1' 'MY_PATH=/x' 'ENVIRONMENT=dev' 'NODE_ENV=production' '# PATH=/x' 'MY_PS4=x' 'FUNCTION_NAME=x' 'A="(x)"'; do
	mkagent "$A"; printf '%s\n' "$line" >>"$A/.agent/env"
	out=$("$ROOT/scripts/check-env.sh" "$A" 2>&1) && rc=0 || rc=$?
	check "check-env accepts: $line" 0 "$rc"
done
mkagent "$A"

# --- apply.sh ---
out=$("$ROOT/policy/apply.sh" "$ROOT" 2>&1) && rc=0 || rc=$?
check "apply.sh exits 0" 0 "$rc"
want="kei policy create --workspace \"\$KEI_WORKSPACE\" --group soypete-assistant --allow 'shell:inbox'
kei policy create --workspace \"\$KEI_WORKSPACE\" --group soypete-assistant --allow 'shell:web'
kei policy create --workspace \"\$KEI_WORKSPACE\" --group soypete-assistant --allow 'path:$ROOT/'
kei policy create --workspace \"\$KEI_WORKSPACE\" --group soypete-assistant --allow 'path:$ROOT/out/'
kei policy create --workspace \"\$KEI_WORKSPACE\" --group soypete-assistant --deny 'path:$ROOT/.agent/**'"
if [ "$out" = "$want" ]; then ok "apply.sh prints four allows and the .agent/ deny"; else bad "apply.sh output: $out"; fi

STUB="$TMP/stubbin"; mkdir -p "$STUB"
printf '#!/bin/sh\necho "$@" >>"%s/kei.log"\n' "$TMP" >"$STUB/kei"; chmod +x "$STUB/kei"
PATH="$STUB:$PATH" KEI_WORKSPACE=w "$ROOT/policy/apply.sh" "$ROOT" --run >/dev/null
n=$(wc -l <"$TMP/kei.log" | tr -d ' ')
check "apply.sh --run executes five commands" 5 "$n"
contains "apply.sh --run denies .agent/" "$(cat "$TMP/kei.log")" "--deny path:$ROOT/.agent/**"
contains "apply.sh --run passes the workspace" "$(cat "$TMP/kei.log")" "--workspace w"

# --- shim.sh ---
R="$TMP/root"; mkdir -p "$R/.agent/bin" "$R/tools/bin"
cp "$ROOT/bin/shim.sh" "$R/.agent/bin/inbox"; chmod +x "$R/.agent/bin/inbox"
# make build installs the strip wrapper as tools/bin/<toolId>-run.
contains "make build installs the strip wrapper for inbox" "$(make -n -C "$ROOT" build 2>&1)" "tools/bin/inbox-run"
cp "$ROOT/bin/strip-run.sh" "$R/tools/bin/inbox-run"; chmod 755 "$R/tools/bin/inbox-run"
# The real tool prints its arguments and, for the exact variables under test,
# only whether each is set: a failure never prints an environment value.
cat >"$R/tools/bin/inbox-real" <<'EOF'
#!/bin/sh
echo "REAL $*"
for v in KEI_RUNTIME_TOKEN KEI_SESSION_ID KEI_RUNTIME_CONTROL_PLANE_URL KEI_PI_MODEL_API_KEY KEI_RUNTIME_SOCKET_PATH KEI_GMAIL_CONNECTOR_ID KEEP_ME; do
	eval "[ -n \"\${$v+x}\" ] && echo \"$v=set\""
done
exit 0
EOF
chmod +x "$R/tools/bin/inbox-real"
# A kei-proxy on PATH must never be run by the shim any more.
cat >"$STUB/kei-proxy" <<'EOF'
#!/bin/sh
echo "PROXY $*"
exit 99
EOF
chmod +x "$STUB/kei-proxy"
# Every shim call runs in an empty environment holding only planted values:
# Kei runtime variables (which the CLI must not get), one ordinary variable
# (which it must keep) and a minimal PATH.
isolated() {
	env -i HOME="$TMP" PATH="$STUB:/usr/bin:/bin" KEI_RUNTIME_TOKEN="$SECRET" KEI_SESSION_ID=sess-planted-77 \
		KEI_RUNTIME_CONTROL_PLANE_URL=https://cp.planted.invalid KEI_PI_MODEL_API_KEY=mk-planted-55 KEEP_ME=kept-planted "$@"
}
masked() { # name, output
	for v in KEI_RUNTIME_TOKEN KEI_SESSION_ID KEI_RUNTIME_CONTROL_PLANE_URL KEI_PI_MODEL_API_KEY; do
		lacks "$1: child env lacks $v" "$2" "$v="
	done
	lacks "$1: child env has no secret" "$2" "$SECRET"
}

out=$(isolated "$R/.agent/bin/inbox" search --query x 2>&1) && rc=0 || rc=$?
check "shim without a Gmail connector exits 0" 0 "$rc"
contains "shim uses fixture source" "$out" "REAL --source fixture search --query x"
lacks "fixture path never runs kei-proxy" "$out" PROXY
masked "fixture" "$out"
contains "fixture child keeps the rest of the env" "$out" "KEEP_ME=set"

# Live path: the CLI itself talks to Kei (internal/keiops) over the socket.
out=$(isolated KEI_GMAIL_CONNECTOR_ID=conn-1 KEI_RUNTIME_SOCKET_PATH="$TMP/agent.sock" "$R/.agent/bin/inbox" search --query x 2>&1) && rc=0 || rc=$?
check "shim with a Gmail connector exits 0" 0 "$rc"
contains "live path runs the strip wrapper with the gmail source" "$out" "REAL --source gmail search --query x"
lacks "live path never runs kei-proxy run" "$out" PROXY
contains "live child keeps the agent's socket" "$out" "KEI_RUNTIME_SOCKET_PATH=set"
contains "live child keeps the connector id" "$out" "KEI_GMAIL_CONNECTOR_ID=set"
contains "live child keeps the rest of the env" "$out" "KEEP_ME=set"
masked "live" "$out"

# A GMAIL_ACCESS_TOKEN no longer selects anything: fixture.
out=$(isolated GMAIL_ACCESS_TOKEN="kei://connectors/c1/access_token" KEI_RUNTIME_SOCKET_PATH="$TMP/agent.sock" "$R/.agent/bin/inbox" search 2>&1) && rc=0 || rc=$?
contains "GMAIL_ACCESS_TOKEN alone keeps the fixture source" "$out" "REAL --source fixture search"

# Live path without this agent's socket: refuse rather than reach a default
# (possibly another agent's) kei-proxy.
out=$(isolated KEI_GMAIL_CONNECTOR_ID=conn-1 "$R/.agent/bin/inbox" search 2>&1) && rc=0 || rc=$?
check "live path without KEI_RUNTIME_SOCKET_PATH exits 2" 2 "$rc"
contains "live path without socket reason" "$out" '{"error":"socket_missing"}'
lacks "live path without socket does not run the tool" "$out" REAL

out=$(isolated "$R/.agent/bin/inbox" --source gmail search 2>&1) && rc=0 || rc=$?
check "shim refuses leading flag" 2 "$rc"
contains "shim refusal body" "$out" '{"error":"flag_not_allowed"}'
lacks "shim refusal does not run tool" "$out" REAL

out=$(isolated "$R/.agent/bin/inbox" 2>&1) && rc=0 || rc=$?
check "shim with no args runs tool" 0 "$rc"
masked "no args" "$out"

mv "$R/tools/bin/inbox-run" "$R/tools/bin/inbox-run.off"
out=$(isolated "$R/.agent/bin/inbox" search 2>&1) && rc=0 || rc=$?
[ "$rc" != 0 ] && ok "shim fails without the strip wrapper" || bad "shim ran without the strip wrapper"
lacks "shim without wrapper does not run the tool" "$out" REAL
mv "$R/tools/bin/inbox-run.off" "$R/tools/bin/inbox-run"

# web: the placeholder of the search key selects the brave source.
contains "make build installs the strip wrapper for web" "$(make -n -C "$ROOT" build 2>&1)" "tools/bin/web-run"
cp "$ROOT/bin/shim.sh" "$R/.agent/bin/web"; chmod +x "$R/.agent/bin/web"
cp "$ROOT/bin/strip-run.sh" "$R/tools/bin/web-run"; chmod 755 "$R/tools/bin/web-run"
sed 's/KEI_GMAIL_CONNECTOR_ID/BRAVE_SEARCH_API_KEY/' "$R/tools/bin/inbox-real" >"$R/tools/bin/web-real"; chmod +x "$R/tools/bin/web-real"
out=$(isolated KEI_GMAIL_CONNECTOR_ID=conn-1 KEI_RUNTIME_SOCKET_PATH="$TMP/agent.sock" "$R/.agent/bin/web" search --query x 2>&1) && rc=0 || rc=$?
contains "web shim without a key uses the fixture source" "$out" "REAL --source fixture search --query x"
out=$(isolated BRAVE_SEARCH_API_KEY=openshell:resolve:env:BRAVE_SEARCH_API_KEY KEI_RUNTIME_SOCKET_PATH="$TMP/agent.sock" "$R/.agent/bin/web" search --query x 2>&1) && rc=0 || rc=$?
contains "web shim with a key uses the brave source" "$out" "REAL --source brave search --query x"
contains "web child keeps the key's placeholder" "$out" "BRAVE_SEARCH_API_KEY=set"
masked "web" "$out"

# --- start-kei-proxy.sh with a stub kei-proxy ---
# Sockets for the tests: a live one (a listener) and a stale one (bound, then
# the process exits, leaving the file).
SOCKPIDS=""
trap 'for p in $SOCKPIDS; do kill "$p" 2>/dev/null; done; rm -rf "$TMP"' EXIT
mksock() { # path live(0|1)
	if [ "$2" = 1 ]; then
		python3 -c 'import socket,sys,time; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(5); time.sleep(120)' "$1" &
		SOCKPIDS="$SOCKPIDS $!"
		i=0; while [ ! -S "$1" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
	else
		python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1])' "$1"
	fi
}
KP="$TMP/kpbin"; mkdir -p "$KP"
P="$TMP/pagent"; mkdir -p "$P"; cp "$ROOT/agent.json" "$P/agent.json"; mkagent "$P"
# The stub compares what it got with the expected values (read from a file the
# test writes) and prints only match/mismatch and set/unset, never a value.
cat >"$KP/kei-proxy" <<EOF
#!/bin/sh
echo "ARGV \$*"
. "$TMP/kp.expect"
for v in KEI_RUNTIME_TOKEN KEI_RUNTIME_CONTROL_PLANE_URL PLANTED_OTHER GMAIL_ACCESS_TOKEN KEI_SESSION_ID KEI_RUNTIME_DEPLOYMENT; do
	eval "[ -n \"\\\${\$v+x}\" ] && echo \"\$v=set\" || echo \"\$v=unset\""
done
[ "\${KEI_RUNTIME_TOKEN:-}" = "\$EXP_TOKEN" ] && echo TOKEN=match || echo TOKEN=mismatch
[ "\${KEI_RUNTIME_SOCKET_PATH:-}" = "\$EXP_SOCK" ] && echo SOCKET=match || echo SOCKET=mismatch
[ "\${KEI_RUNTIME_STATE_DIR:-}" = "\$EXP_STATE" ] && echo STATE=match || echo STATE=mismatch
[ "\${KEI_PROXY_LISTEN_ADDR:-}" = "\$EXP_LISTEN" ] && echo LISTEN=match || echo LISTEN=mismatch
[ "\${KEI_CREDENTIAL_RELEASE:-}" = identity ] && echo RELEASE=identity || echo RELEASE=other
[ "\${KEI_TOKENLESS_OWNER_SESSION:-}" = true ] && echo OWNER_SESSION=true || echo OWNER_SESSION=other
[ "\${KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS:-}" = false ] && echo LISTINGS=false || echo LISTINGS=other
echo "STATE_MODE=\$(stat -f '%Lp' "\$KEI_RUNTIME_STATE_DIR" 2>/dev/null || stat -c '%a' "\$KEI_RUNTIME_STATE_DIR")"
EOF
chmod +x "$KP/kei-proxy"
expect() { # listen
	printf 'EXP_TOKEN=%s\nEXP_SOCK=%s\nEXP_STATE=%s\nEXP_LISTEN=%s\n' "$SECRET" "$P/.agent/proxy/kei.sock" "$P/.agent/proxy" "$1" >"$TMP/kp.expect"
}
# The operator's shell may hold unrelated values; the daemon gets none of them.
kp() { env -i HOME="$TMP" PATH="$KP:/usr/bin:/bin" PLANTED_OTHER=other-planted GMAIL_ACCESS_TOKEN=kei://connectors/c1/x \
	KEI_CREDENTIAL_RELEASE=legacy KEI_TOKENLESS_OWNER_SESSION=false KEI_RUNTIME_DEPLOYMENT=server \
	KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=true KEI_SESSION_ID=sess-planted-77 "$ROOT/scripts/start-kei-proxy.sh" "$@"; }

expect 127.0.0.1:18123
out=$(kp "$P" 2>&1) && rc=0 || rc=$?
check "start-kei-proxy without a port exits 1" 1 "$rc"; contains "port missing reason" "$out" port_missing
lacks "no port: kei-proxy not started" "$out" ARGV

for bad in 80 70000 abc 1e4; do
	out=$(kp "$P" --port "$bad" 2>&1) && rc=0 || rc=$?
	check "start-kei-proxy refuses port $bad" 1 "$rc"; contains "bad port reason: $bad" "$out" bad_port
	lacks "bad port $bad: kei-proxy not started" "$out" ARGV
done

out=$(kp "$P" --port 18123 2>&1) && rc=0 || rc=$?
check "start-kei-proxy exits 0" 0 "$rc"
contains "runs kei-proxy serve with no other arguments" "$out" "ARGV serve"
lacks "argv holds only serve" "$out" "ARGV serve "
lacks "start-kei-proxy output has no secret" "$out" "$SECRET"
contains "daemon gets the runtime token by environment" "$out" "KEI_RUNTIME_TOKEN=set"
contains "daemon token is the one from proxy.env" "$out" "TOKEN=match"
contains "daemon gets the control-plane URL" "$out" "KEI_RUNTIME_CONTROL_PLANE_URL=set"
contains "per-agent socket path" "$out" "SOCKET=match"
contains "per-agent state dir" "$out" "STATE=match"
contains "listens on loopback at the agent's port" "$out" "LISTEN=match"
contains "state dir is mode 700" "$out" "STATE_MODE=700"
for v in PLANTED_OTHER GMAIL_ACCESS_TOKEN KEI_SESSION_ID KEI_RUNTIME_DEPLOYMENT; do
	contains "daemon does not inherit $v" "$out" "$v=unset"
done
# Session credential release (POST /v1/credentials:release) is served only
# with KEI_CREDENTIAL_RELEASE=identity; the caller's own value is not used.
contains "daemon runs with KEI_CREDENTIAL_RELEASE=identity (caller had legacy)" "$out" "RELEASE=identity"
contains "daemon runs with tokenless owner sessions on (caller had false)" "$out" "OWNER_SESSION=true"
# GET /v1/model-config must name the key's secret_ref, never carry the key.
contains "daemon drops the model key from listings (caller had true)" "$out" "LISTINGS=false"
printf 'KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=true\n' >>"$P/.agent/proxy.env"
out=$(kp "$P" --port 18123 2>&1) && rc=0 || rc=$?
check "start-kei-proxy with listings=true in proxy.env exits 0" 0 "$rc"
contains "proxy.env cannot put the model key back in listings" "$out" "LISTINGS=false"
mkagent "$P"

printf 'KEI_TOKENLESS_OWNER_SESSION=false\n' >>"$P/.agent/proxy.env"
out=$(kp "$P" --port 18123 2>&1) && rc=0 || rc=$?
check "start-kei-proxy refuses proxy.env turning owner mode off" 1 "$rc"; contains "owner off reason" "$out" env_owner_session_off
lacks "owner off: kei-proxy not started" "$out" ARGV
mkagent "$P"

sed 's/"keiGroup"/"proxyPort": 18124, "keiGroup"/' "$ROOT/agent.json" >"$P/agent.json"
expect 127.0.0.1:18124
out=$(kp "$P" 2>&1) && rc=0 || rc=$?
check "start-kei-proxy takes the port from agent.json" 0 "$rc"; contains "agent.json port used" "$out" "LISTEN=match"
expect 127.0.0.1:18125
out=$(kp "$P" --port 18125 2>&1) && rc=0 || rc=$?
contains "--port overrides agent.json" "$out" "LISTEN=match"
expect 127.0.0.1:18124

chmod 644 "$P/.agent/proxy.env"
out=$(kp "$P" 2>&1) && rc=0 || rc=$?
check "start-kei-proxy refuses a 0644 proxy.env" 1 "$rc"; contains "proxy.env mode reason" "$out" env_mode
lacks "0644 proxy.env: kei-proxy not started" "$out" ARGV
lacks "0644 proxy.env: no secret in output" "$out" "$SECRET"
chmod 600 "$P/.agent/proxy.env"

chmod 755 "$P/.agent/proxy"
out=$(kp "$P" 2>&1) && rc=0 || rc=$?
contains "an existing state dir is made 700 again" "$out" "STATE_MODE=700"

if command -v python3 >/dev/null 2>&1; then
	mksock "$P/.agent/proxy/kei.sock" 1
	out=$(kp "$P" 2>&1) && rc=0 || rc=$?
	check "start-kei-proxy refuses a live socket" 1 "$rc"; contains "live socket reason" "$out" socket_in_use
	lacks "live socket: kei-proxy not started" "$out" ARGV
	for p in $SOCKPIDS; do kill "$p" 2>/dev/null; wait "$p" 2>/dev/null || true; done; SOCKPIDS=""
	rm -f "$P/.agent/proxy/kei.sock"
	mksock "$P/.agent/proxy/kei.sock" 0
	out=$(kp "$P" 2>&1) && rc=0 || rc=$?
	check "start-kei-proxy replaces a stale socket" 0 "$rc"; contains "stale socket: kei-proxy started" "$out" "ARGV serve"
	[ ! -e "$P/.agent/proxy/kei.sock" ] && ok "stale socket removed" || bad "stale socket left"
else
	ok "socket liveness (skipped: no python3)"
fi
rm -f "$P/.agent/proxy/kei.sock"
printf 'x' >"$P/.agent/proxy/kei.sock"
out=$(kp "$P" 2>&1) && rc=0 || rc=$?
check "start-kei-proxy refuses a non-socket at the socket path" 1 "$rc"; contains "non-socket reason" "$out" socket_path_not_socket
rm -f "$P/.agent/proxy/kei.sock"

rm -rf "$P/.agent/proxy"; mkdir -p "$TMP/elsewhere"; ln -s "$TMP/elsewhere" "$P/.agent/proxy"
out=$(kp "$P" 2>&1) && rc=0 || rc=$?
check "start-kei-proxy refuses a symlinked state dir" 1 "$rc"; contains "symlinked state reason" "$out" state_dir_unsafe
rm "$P/.agent/proxy"

LONG="$TMP/$(printf 'd%.0s' $(seq 1 90))"; mkdir -p "$LONG"; cp "$ROOT/agent.json" "$LONG/agent.json"; mkagent "$LONG"
out=$(kp "$LONG" --port 18126 2>&1) && rc=0 || rc=$?
check "start-kei-proxy refuses a socket path too long for sun_path" 1 "$rc"; contains "long socket reason" "$out" socket_path_too_long
lacks "long socket: kei-proxy not started" "$out" ARGV

# kei-proxy binds in a staging dir (<state>/.kpsNNNNNNNNNN/s, 8 bytes longer
# than <state>/kei.sock) before renaming, so the limit is 95 bytes, not 103.
SHORT=$(cd "$(mktemp -d /tmp/kpXXXXXX)" && pwd -P)
pad=$((100 - 22 - ${#SHORT} - 1))
MID="$SHORT/$(printf 'm%.0s' $(seq 1 "$pad"))"; mkdir -p "$MID"; cp "$ROOT/agent.json" "$MID/agent.json"; mkagent "$MID"
sock_len=$(printf '%s' "$MID/.agent/proxy/kei.sock" | wc -c | tr -d ' ')
check "socket path under test is 100 bytes" 100 "$sock_len"
out=$(kp "$MID" --port 18127 2>&1) && rc=0 || rc=$?
check "start-kei-proxy refuses a 100-byte socket path (staging path would not bind)" 1 "$rc"; contains "100-byte socket reason" "$out" socket_path_too_long
rm -rf "$SHORT"

# --shared <home>: one kei-proxy (one installation) for many agents on a host.
H="$TMP/shared"; mkdir -p "$H"
printf 'KEI_RUNTIME_TOKEN=%s\nKEI_RUNTIME_CONTROL_PLANE_URL=https://cp.planted.invalid\n' "$SECRET" >"$H/proxy.env"; chmod 600 "$H/proxy.env"
out=$(kp --shared "$H" 2>&1) && rc=0 || rc=$?
check "shared kei-proxy without a port exits 1" 1 "$rc"; contains "shared port missing reason" "$out" port_missing
printf 'EXP_TOKEN=%s\nEXP_SOCK=%s\nEXP_STATE=%s\nEXP_LISTEN=%s\n' "$SECRET" "$H/proxy/kei.sock" "$H/proxy" 127.0.0.1:18130 >"$TMP/kp.expect"
out=$(kp --shared "$H" --port 18130 2>&1) && rc=0 || rc=$?
check "shared kei-proxy exits 0" 0 "$rc"
contains "shared: runs kei-proxy serve only" "$out" "ARGV serve"
lacks "shared: argv holds only serve" "$out" "ARGV serve "
lacks "shared: output has no secret" "$out" "$SECRET"
for m in TOKEN=match SOCKET=match STATE=match LISTEN=match STATE_MODE=700 RELEASE=identity OWNER_SESSION=true LISTINGS=false; do
	contains "shared: $m" "$out" "$m"
done
chmod 644 "$H/proxy.env"
out=$(kp --shared "$H" --port 18130 2>&1) && rc=0 || rc=$?
check "shared kei-proxy refuses a 0644 proxy.env" 1 "$rc"; contains "shared proxy.env mode reason" "$out" env_mode
lacks "shared 0644: kei-proxy not started" "$out" ARGV
chmod 600 "$H/proxy.env"
out=$(kp --shared "$TMP/no-such-home" --port 18130 2>&1) && rc=0 || rc=$?
check "shared kei-proxy refuses a missing home" 2 "$rc"

# --- resolve-model.sh ---
# The resolver gets the runtime token from proxy.env by environment only. The
# stub prints its argv and, per name, set/unset or match/mismatch, never a value.
R="$TMP/rm"; mkdir -p "$R/bin"
RA="$TMP/ragent"; mkagent "$RA"; RW="$TMP/rwt"; mkdir -p "$RW"
printf 'EXP_TOKEN=%s\n' "$SECRET" >"$TMP/rm.expect"
cat >"$R/bin/resolvemodel" <<EOF
#!/bin/sh
echo "ARGV \$*"
echo "\$*" >>"$TMP/resolve.log"
. "$TMP/rm.expect"
[ "\${KEI_RUNTIME_TOKEN:-}" = "\$EXP_TOKEN" ] && echo TOKEN=match || echo TOKEN=mismatch
for v in PLANTED_OTHER KEI_SESSION_ID GMAIL_ACCESS_TOKEN RESOLVEMODEL; do
	eval "[ -n \"\\\${\$v+x}\" ] && echo \"\$v=set\" || echo \"\$v=unset\""
done
out=""
while [ \$# -gt 0 ]; do case "\$1" in --out) out=\$2; shift 2 ;; *) shift ;; esac; done
mkdir -p "\$out"
printf '{"providers":{"kei-model-profile":{"baseUrl":"http://m.local/v1","api":"openai-completions","apiKey":"kei-no-auth","models":[{"id":"stub-model"}]}}}\n' >"\$out/models.json"
EOF
printf '#!/bin/sh\necho "resolvemodel: bad_endpoint: planted refusal" >&2\nexit 1\n' >"$R/bin/resolvemodel_fail"
chmod +x "$R/bin/resolvemodel" "$R/bin/resolvemodel_fail"
UUID_A=00000000-0000-4000-8000-0000000c0002
UUID_P=00000000-0000-4000-8000-0000000c0001
rmodel() { env -i HOME="$TMP" PATH="${RM_PATH:-/usr/bin:/bin}" PLANTED_OTHER=other-planted KEI_SESSION_ID=sess-planted-77 \
	KEI_RUNTIME_TOKEN=caller-token-other RESOLVEMODEL="${RESOLVEMODEL_BIN:-$R/bin/resolvemodel}" "$ROOT/scripts/resolve-model.sh" "$@"; }

out=$(rmodel --proxy-env "$RA/.agent/proxy.env" --socket /x/kei.sock --out "$RA/.agent/pi" --worktree "$RW" --agent-id "$UUID_A" --profile-id "$UUID_P" 2>&1) && rc=0 || rc=$?
check "resolve-model exits 0" 0 "$rc"
contains "resolve-model passes only paths and ids on argv" "$out" "ARGV --socket /x/kei.sock --out $RA/.agent/pi --worktree $RW --agent-id $UUID_A --profile-id $UUID_P"
lacks "resolve-model argv and output hold no token" "$out" "$SECRET"
contains "resolver gets the token from proxy.env, not the caller" "$out" "TOKEN=match"
for v in PLANTED_OTHER KEI_SESSION_ID GMAIL_ACCESS_TOKEN RESOLVEMODEL; do
	contains "resolver does not inherit $v" "$out" "$v=unset"
done
chmod 644 "$RA/.agent/proxy.env"
out=$(rmodel --proxy-env "$RA/.agent/proxy.env" --socket /x/kei.sock --out "$RA/.agent/pi" --worktree "$RW" 2>&1) && rc=0 || rc=$?
check "resolve-model refuses a 0644 proxy.env" 1 "$rc"; contains "resolve-model proxy.env mode reason" "$out" env_mode
lacks "0644 proxy.env: resolver not run" "$out" ARGV
chmod 600 "$RA/.agent/proxy.env"
out=$(rmodel --socket /x/kei.sock --out "$RA/.agent/pi" --worktree "$RW" 2>&1) && rc=0 || rc=$?
check "resolve-model without --proxy-env is a usage error" 2 "$rc"

# The real resolver against a stub kei-proxy socket that serves
# GET /v1/model-config only to the token in proxy.env.
(cd "$ROOT" && go build -o "$TMP/resolvemodel-real" ./cmd/resolvemodel)
CLOUD="$TMP/cloud"; mkdir -p "$CLOUD"
printf '#!/bin/sh\necho "cloud CLI must not run during resolution" >&2\nexit 9\n' >"$CLOUD/aws"; chmod +x "$CLOUD/aws"
MC="$TMP/mc"; mkdir -p "$MC"
printf '%s\n' "$SECRET" >"$MC/token"
cat >"$MC/server.py" <<'EOF'
import http.server, socketserver, sys
sock, d = sys.argv[1], sys.argv[2]
ep = '"model":"llama-3.3-70b","endpoint":"%s"'
bodies = {
    "none": '{"agent_id":"","profile_id":"p-none",' + ep % "http://llama.local:8000/v1" + ',"auth_type":"none","credential":"","is_default":false}',
    "apikey": '{"agent_id":"a","profile_id":"p",' + ep % "https://api.openai.com/v1" + ',"auth_type":"api_key","credential_source":"reference","secret_ref":"aws-secrets-manager://us-east-1/prod/pi/openai","is_default":true}',
    "window": '{"agent_id":"a","profile_id":"p",' + ep % "https://api.openai.com/v1" + ',"auth_type":"api_key","secret_ref":"aws-secrets-manager://us-east-1/prod/pi/openai","credential":"sk-sentinel-planted","deprecations":["model_credential_in_listing"],"is_default":true}',
    "badendpoint": '{"agent_id":"","profile_id":"p",' + ep % "file:///etc/passwd" + ',"auth_type":"none","credential":"","is_default":false}',
    "oauth": '{"agent_id":"","profile_id":"p",' + ep % "https://m.example/v1" + ',"auth_type":"oauth","is_default":false}',
}
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        tok = open(d + "/token").read().strip()
        mode = open(d + "/mode").read().strip()
        if self.path.split("?")[0] != "/v1/model-config" or self.headers.get("Authorization") != "Bearer " + tok:
            self.send_response(401); self.end_headers(); self.wfile.write(b'{"error":{"code":"invalid_runtime_token"}}'); return
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(bodies[mode].encode())
    def address_string(self): return "unix"
    def log_message(self, *a): pass
class S(socketserver.UnixStreamServer):
    def get_request(self):
        r, _ = super().get_request()
        return r, ("unix", 0)
S(sock, H).serve_forever()
EOF
MCSOCK="$MC/k.sock"
python3 "$MC/server.py" "$MCSOCK" "$MC" &
SOCKPIDS="$SOCKPIDS $!"
disown "$!" 2>/dev/null || true
i=0; while [ ! -S "$MCSOCK" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
PIDIR="$RA/.agent/pi"
real() { RM_PATH="$CLOUD:/usr/bin:/bin" RESOLVEMODEL_BIN="$TMP/resolvemodel-real" rmodel --proxy-env "$RA/.agent/proxy.env" --socket "$MCSOCK" --out "$1" --worktree "$RW"; }
fmode() { stat -f '%Lp' "$1" 2>/dev/null || stat -c '%a' "$1"; }

echo none >"$MC/mode"
out=$(real "$PIDIR" 2>&1) && rc=0 || rc=$?
check "real resolver: auth none exits 0" 0 "$rc"; contains "real resolver: model_ok" "$out" "model_ok: provider kei-model-profile, model llama-3.3-70b, auth_type none"
cfg=$(cat "$PIDIR/models.json" 2>/dev/null || true)
contains "none: provider endpoint" "$cfg" '"baseUrl": "http://llama.local:8000/v1"'
contains "none: OpenAI chat completions API" "$cfg" '"api": "openai-completions"'
contains "none: model id" "$cfg" '"id": "llama-3.3-70b"'
contains "none: placeholder key only" "$cfg" '"apiKey": "kei-no-auth"'
lacks "none: models.json has no token" "$cfg" "$SECRET"
check "models.json is mode 600" 600 "$(fmode "$PIDIR/models.json")"
check "Pi agent dir is mode 700" 700 "$(fmode "$PIDIR")"
[ -z "$(find "$RW" -name models.json)" ] && ok "nothing written into the worktree" || bad "models.json in the worktree"
lacks "real resolver output has no token" "$out" "$SECRET"

echo apikey >"$MC/mode"
out=$(real "$PIDIR" 2>&1) && rc=0 || rc=$?
check "real resolver: api_key exits 0" 0 "$rc"
cfg=$(cat "$PIDIR/models.json" 2>/dev/null || true)
contains "api_key: Pi reads the key with a !command from secret_ref" "$cfg" "\"apiKey\": \"!'$CLOUD/aws' secretsmanager get-secret-value --region 'us-east-1' --secret-id 'prod/pi/openai' --query SecretString --output text\""
lacks "api_key: models.json has no token" "$cfg" "$SECRET"
lacks "api_key: the cloud CLI did not run" "$out" "must not run"

for m in window:model_credential_in_listing badendpoint:bad_endpoint oauth:auth_type_unsupported; do
	echo "${m%%:*}" >"$MC/mode"
	out=$(real "$PIDIR" 2>&1) && rc=0 || rc=$?
	check "real resolver refuses ${m%%:*}" 1 "$rc"; contains "${m%%:*} reason" "$out" "${m#*:}"
	[ ! -e "$PIDIR/models.json" ] && ok "${m%%:*}: the earlier models.json is gone" || bad "${m%%:*}: models.json left"
	lacks "${m%%:*}: output has no token or key" "$out$SECRET" "sk-sentinel-planted"
done
echo none >"$MC/mode"; printf 'other-token\n' >"$MC/token"
out=$(real "$PIDIR" 2>&1) && rc=0 || rc=$?
check "real resolver: kei-proxy refuses the token" 1 "$rc"; contains "unauthorized reason" "$out" kei_unauthorized
printf '%s\n' "$SECRET" >"$MC/token"
out=$(real "$RW/.agent/pi" 2>&1) && rc=0 || rc=$?
check "real resolver refuses a Pi dir in the worktree" 1 "$rc"; contains "in-worktree reason" "$out" config_in_worktree
[ ! -e "$RW/.agent/pi" ] && ok "in-worktree: nothing created" || bad "in-worktree: dir created"

# --- start-herdr.sh with stubs ---
S="$TMP/start"; mkdir -p "$S/bin"
D="$TMP/agentdir"; mkdir -p "$D/tools/bin" "$D/skill" "$D/bin"
cp "$ROOT/agent.json" "$D/agent.json"; cp "$ROOT/bin/shim.sh" "$D/bin/shim.sh"
mkagent "$D"
W="$TMP/worktree"; mkdir -p "$W/bin"; cp "$ROOT/bin/shim.sh" "$W/bin/shim.sh"
cat >"$S/bin/herdr" <<EOF
#!/bin/sh
echo "herdr \$*" >>"$TMP/herdr.log"
case "\$1 \$2" in
  "worktree create") echo '{"result":{"root_pane":{"pane_id":"w1:p1"},"workspace":{"worktree":{"checkout_path":"$W"}}}}' ;;
esac
EOF
printf '#!/bin/sh\necho "$1" >>"%s/piargs.log"\necho "$*" >>"%s/piargs-all.log"\nprintf "%%s\\n" --no-skills -e /x\n' "$TMP" "$TMP" >"$S/bin/piargs"
printf '#!/bin/sh\necho "piargs failed" >&2; exit 1\n' >"$S/bin/piargs_fail"
printf '#!/bin/sh\necho "make $*" >>"%s/make.log"\n' "$TMP" >"$S/bin/make"
chmod +x "$S/bin/herdr" "$S/bin/piargs" "$S/bin/piargs_fail" "$S/bin/make"
start() { HERDR_PANE_SETTLE=0 MAKE="$S/bin/make" PATH="$S/bin:$PATH" PIARGS="${PIARGS_STUB:-$S/bin/piargs}" \
	RESOLVEMODEL="${RESOLVEMODEL_STUB:-$R/bin/resolvemodel}" "$ROOT/scripts/start-herdr.sh" "$@"; }

# no kei-proxy socket for this agent: fail closed before anything is created
rm -f "$TMP/herdr.log"
out=$(start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
check "start-herdr without the agent's kei-proxy exits 1" 1 "$rc"
contains "kei_proxy_not_running reason" "$out" kei_proxy_not_running
[ ! -e "$TMP/herdr.log" ] && ok "no kei-proxy: no herdr call" || bad "herdr called without kei-proxy"
mkdir -p "$D/.agent/proxy"; chmod 700 "$D/.agent/proxy"; mksock "$D/.agent/proxy/kei.sock" 0
SOCK="$D/.agent/proxy/kei.sock"

# piargs failure: fail closed before any worktree, pane or agent call
rm -f "$TMP/herdr.log"
out=$(PIARGS_STUB="$S/bin/piargs_fail" start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
check "piargs failure exits 1" 1 "$rc"
[ ! -e "$TMP/herdr.log" ] && ok "piargs failure makes no herdr call" || bad "herdr called after piargs failure: $(cat "$TMP/herdr.log")"

# no acknowledgement: worktree is prepared, policy command printed, pi not started
rm -f "$TMP/herdr.log" "$TMP/resolve.log"
out=$(start "$D" 2>&1) && rc=0 || rc=$?
check "start without --policy-applied exits 1" 1 "$rc"
contains "policy_not_confirmed reason" "$out" policy_not_confirmed
contains "prints apply command for the worktree" "$out" "policy/apply.sh \"$W\""
lacks "no agent start without ack" "$(cat "$TMP/herdr.log")" "agent start"
lacks "no pane run without ack" "$(cat "$TMP/herdr.log")" "pane run"
[ ! -e "$W/.agent/env" ] && ok "no credential copied into the worktree without ack" || bad "env copied without ack"
lacks "start-herdr output has no secret" "$out" "$SECRET"
contains "tools built in the worktree" "$(cat "$TMP/make.log")" "-C $W build"
[ ! -e "$TMP/resolve.log" ] && ok "no model resolution without ack" || bad "model resolved without ack"

# The model profile cannot be resolved: Pi is not started (no fallback model).
rm -f "$TMP/herdr.log" "$TMP/resolve.log"
out=$(RESOLVEMODEL_STUB="$R/bin/resolvemodel_fail" start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
check "start-herdr with an unresolvable model profile exits 1" 1 "$rc"
contains "unresolved profile reason" "$out" model_profile_unresolved
contains "resolver's reason is shown" "$out" bad_endpoint
lacks "unresolved profile: no pane run" "$(cat "$TMP/herdr.log")" "pane run"
lacks "unresolved profile: no agent start" "$(cat "$TMP/herdr.log")" "agent start"
[ ! -e "$W/.agent/env" ] && ok "unresolved profile: env not copied into the worktree" || bad "env copied without a model"

rm -f "$TMP/herdr.log" "$TMP/piargs.log" "$TMP/piargs-all.log" "$TMP/resolve.log"
out=$(start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
check "start-herdr exits 0" 0 "$rc"
check "piargs checked on the source dir, then built for the worktree" "$D $W" "$(tr '\n' ' ' <"$TMP/piargs.log" | sed 's/ $//')"
contains "piargs for the worktree selects the profile's model file" "$(cat "$TMP/piargs-all.log")" "$W --models $D/.agent/pi/models.json"
check "model resolved from this agent's kei-proxy, Pi dir outside the worktree" \
	"--socket $D/.agent/proxy/kei.sock --out $D/.agent/pi --worktree $W" "$(cat "$TMP/resolve.log")"
contains "resolver gets the agent's proxy.env token" "$out" "TOKEN=match"
lacks "resolver: caller's other variables dropped" "$out" "PLANTED_OTHER=set"
[ -z "$(find "$W" -name models.json)" ] && ok "no models.json in the worktree" || bad "models.json in the worktree"
log=$(cat "$TMP/herdr.log")
contains "start-herdr creates worktree" "$log" "worktree create --cwd $D --branch agent/example --label example"
contains "start-herdr starts a pi agent in the pane" "$log" "agent start example --kind pi --pane w1:p1 -- --no-skills -e /x"
contains "pane sources the worktree env by path" "$log" ". '$W/.agent/env'"
[ -f "$W/.agent/env" ] && ok "env copied into worktree" || bad "env not copied"
[ ! -e "$W/.agent/proxy.env" ] && ok "proxy.env never enters the worktree" || bad "proxy.env copied into the worktree"
mode=$(stat -f '%Lp' "$W/.agent/env" 2>/dev/null || stat -c '%a' "$W/.agent/env")
check "worktree env mode 600" 600 "$mode"
pane_cmd=$(grep '^herdr pane run ' "$TMP/herdr.log" | sed 's/^herdr pane run w1:p1 //')
case "$pane_cmd" in "unset BASH_ENV ENV PS4;"*) ok "pane command unsets BASH_ENV, ENV and PS4 first" ;; *) bad "pane command does not start with unset: $pane_cmd" ;; esac
want_order="unset BASH_ENV ENV PS4;|unset SHELLOPTS BASHOPTS|set -a;|. '$W/.agent/env';|set +a;|rm -f '$W/.agent/env';|unset KEI_RUNTIME_TOKEN KEI_SESSION_ID|export KEI_PI_SESSION_MODE=owner KEI_RUNTIME_SOCKET_PATH='$SOCK' PI_CODING_AGENT_DIR='$D/.agent/pi' AGENT_ROOT='$W' PATH='$W/.agent/bin':\"\$PATH\""
rest=$pane_cmd; in_order=1
IFS='|' read -r -a parts <<<"$want_order"
for p in "${parts[@]}"; do
	case "$rest" in *"$p"*) rest=${rest#*"$p"} ;; *) in_order=0; bad "pane command missing or out of order: $p (in: $pane_cmd)" ;; esac
done
[ "$in_order" = 1 ] && ok "pane command: unset, source, remove env, drop credential, then owner mode, socket, Pi dir and PATH"
lacks "pane command never sets the runtime token" "$pane_cmd" "KEI_RUNTIME_TOKEN="
lacks "pane command never sets a session id" "$pane_cmd" "KEI_SESSION_ID="
lacks "pane command has no secret" "$pane_cmd" "$SECRET"
# --socket: a shared kei-proxy's socket instead of the per-agent default.
SH_SOCK="$H/proxy/kei.sock"; mksock "$SH_SOCK" 0
rm -f "$TMP/herdr.log"
out=$(start "$D" --policy-applied --socket "$SH_SOCK" 2>&1) && rc=0 || rc=$?
check "start-herdr --socket exits 0" 0 "$rc"
contains "pane uses the shared socket" "$(grep '^herdr pane run ' "$TMP/herdr.log")" "KEI_RUNTIME_SOCKET_PATH='$SH_SOCK'"
contains "shared: model resolved on the shared socket" "$out" "ARGV --socket $SH_SOCK --out $D/.agent/pi --worktree $W"
contains "shared: resolver token from <home>/proxy.env" "$out" "TOKEN=match"
# Selection: --model-profile-id / --kei-agent-id, or agent.json modelProfileId.
out=$(start "$D" --policy-applied --model-profile-id "$UUID_P" --kei-agent-id "$UUID_A" 2>&1) && rc=0 || rc=$?
check "start-herdr with a profile and Kei agent exits 0" 0 "$rc"
contains "profile and agent passed to the resolver" "$out" "--agent-id $UUID_A --profile-id $UUID_P"
cp "$D/agent.json" "$TMP/agent.json.keep"
sed "s/\"modelProfileId\": \"default\"/\"modelProfileId\": \"$UUID_P\"/" "$TMP/agent.json.keep" >"$D/agent.json"
out=$(start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
contains "agent.json modelProfileId selects the profile" "$out" "--worktree $W --profile-id $UUID_P"
cp "$TMP/agent.json.keep" "$D/agent.json"
out=$(start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
lacks "modelProfileId default selects no profile id" "$out" "--profile-id"
# A shared socket whose <home> has no proxy.env: refused before anything starts.
NOPF="$TMP/nopf"; mkdir -p "$NOPF/proxy"; mksock "$NOPF/proxy/kei.sock" 0
rm -f "$TMP/herdr.log"
out=$(start "$D" --policy-applied --socket "$NOPF/proxy/kei.sock" 2>&1) && rc=0 || rc=$?
check "shared socket without <home>/proxy.env exits 1" 1 "$rc"; contains "shared proxy.env missing reason" "$out" "env_missing: $NOPF/proxy.env"
[ ! -e "$TMP/herdr.log" ] && ok "missing shared proxy.env: no herdr call" || bad "herdr called without shared proxy.env"
out=$(start "$D" --policy-applied --socket "$NOPF/proxy/kei.sock" --proxy-env "$H/proxy.env" 2>&1) && rc=0 || rc=$?
check "--proxy-env names the shared credential file" 0 "$rc"
for bad_sock in "rel/kei.sock" "$H/proxy/it's.sock" "$TMP/missing/kei.sock" ""; do
	rm -f "$TMP/herdr.log"
	out=$(start "$D" --policy-applied --socket "$bad_sock" 2>&1) && rc=0 || rc=$?
	[ "$rc" != 0 ] && ok "start-herdr refuses --socket '$bad_sock'" || bad "start-herdr accepted --socket '$bad_sock'"
	[ ! -e "$TMP/herdr.log" ] && ok "bad --socket '$bad_sock': no herdr call" || bad "herdr called with bad --socket '$bad_sock'"
done
# An agent on the shared kei-proxy needs no proxy.env of its own.
mv "$D/.agent/proxy.env" "$TMP/proxy.env.off"
rm -f "$TMP/herdr.log"
out=$(start "$D" --policy-applied --socket "$SH_SOCK" 2>&1) && rc=0 || rc=$?
check "start-herdr --socket works without <dir>/.agent/proxy.env" 0 "$rc"
out=$(start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
check "per-agent start still requires proxy.env" 1 "$rc"; contains "per-agent proxy.env missing reason" "$out" env_missing
mv "$TMP/proxy.env.off" "$D/.agent/proxy.env"
out=$("$ROOT/scripts/check-env.sh" --agent-env "$D" 2>&1) && rc=0 || rc=$?
check "check-env --agent-env accepts the pane env alone" 0 "$rc"
rm -f "$TMP/herdr.log"; start "$D" --policy-applied >/dev/null 2>&1 || true

pane_line=$(grep -n '^herdr pane run ' "$TMP/herdr.log" | cut -d: -f1)
agent_line=$(grep -n '^herdr agent start ' "$TMP/herdr.log" | cut -d: -f1)
[ -n "$pane_line" ] && [ -n "$agent_line" ] && [ "$pane_line" -lt "$agent_line" ] && ok "pane command runs before agent start" || bad "pane/agent order"

# Run the pane command in a real bash and zsh with a hostile inherited
# environment; print only variable names (never values) afterwards.
cp "$D/.agent/env" "$W/.agent/env.keep"
for sh in bash zsh; do
	shp=$(command -v "$sh") || { ok "pane command in $sh (skipped: no $sh)"; continue; }
	cp "$W/.agent/env.keep" "$W/.agent/env"
	names=$(cd "$TMP" && env -i HOME="$TMP" PATH=/usr/bin:/bin ENV=/nonexistent PS4='+ ' \
		'BASH_FUNC_inbox%%=() { echo hijack; }' SHELLOPTS=braceexpand BASHOPTS=checkwinsize \
		KEI_RUNTIME_TOKEN="$SECRET" KEI_SESSION_ID=sess-planted-77 KEI_PI_SESSION_MODE=named KEI_RUNTIME_SOCKET_PATH=/tmp/other.sock \
		PI_CODING_AGENT_DIR=/tmp/other-pi KEI_PI_MODEL_API_KEY="$SECRET" AGENT_WEB=1 BRAVE_SEARCH_API_KEY="$SECRET" \
		"$shp" -c "$pane_cmd >/dev/null 2>&1; env | cut -d= -f1; echo \"PATH1=\${PATH%%:*}\"; [ \"\$KEI_PI_SESSION_MODE\" = owner ] && echo MODE=owner; [ \"\$KEI_RUNTIME_SOCKET_PATH\" = '$SOCK' ] && echo SOCK=agent; [ \"\$PI_CODING_AGENT_DIR\" = '$D/.agent/pi' ] && echo PIDIR=agent" 2>/dev/null)
	for v in BASH_ENV ENV PS4 SHELLOPTS BASHOPTS; do
		case "$(printf '%s\n' "$names" | grep -x "$v")" in "") ok "pane in $sh: $v not exported" ;; *) bad "pane in $sh: $v still exported" ;; esac
	done
	lacks "pane in $sh: no exported functions" "$names" BASH_FUNC_
	contains "pane in $sh: env sourced and exported" "$names" KEI_GMAIL_CONNECTOR_ID
	for v in KEI_RUNTIME_TOKEN KEI_SESSION_ID KEI_PI_MODEL_API_KEY AGENT_WEB BRAVE_SEARCH_API_KEY; do
		case "$(printf '%s\n' "$names" | grep -x "$v")" in "") ok "pane in $sh: inherited $v dropped" ;; *) bad "pane in $sh: $v still exported" ;; esac
	done
	contains "pane in $sh: owner mode" "$names" MODE=owner
	contains "pane in $sh: this agent's socket" "$names" SOCK=agent
	contains "pane in $sh: Pi's agent dir holds the profile's models.json" "$names" PIDIR=agent
	contains "pane in $sh: .agent/bin first on PATH" "$names" "PATH1=$W/.agent/bin"
	[ ! -e "$W/.agent/env" ] && ok "pane in $sh: worktree env removed" || bad "pane in $sh: worktree env left"
	lacks "pane in $sh: output has no secret" "$names" "$SECRET"
done
rm -f "$W/.agent/env.keep"

# a restart copies the env again from <dir> (the pane removed the worktree copy)
rm -f "$W/.agent/env"
[ -f "$D/.agent/env" ] && ok "source env stays in <dir>" || bad "source env gone"
out=$(start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
check "restart exits 0" 0 "$rc"
[ -f "$W/.agent/env" ] && ok "restart copies the env again" || bad "restart did not copy env"
contains "AGENT_ROOT is the worktree" "$log" "AGENT_ROOT='$W'"
lacks "AGENT_ROOT is not the source dir" "$log" "AGENT_ROOT='$D'"
lacks "start-herdr log has no secret" "$log$out" "$SECRET"
[ -x "$W/.agent/bin/inbox" ] && ok "start-herdr installs the shim in the worktree" || bad "shim not installed"

chmod 644 "$D/.agent/env"
out=$(start "$D" --policy-applied 2>&1) && rc=0 || rc=$?
check "start-herdr refuses a bad env" 1 "$rc"; contains "start-herdr refusal reason" "$out" env_mode

# --- new-agent.sh ---
N="$TMP/new"
out=$("$ROOT/scripts/new-agent.sh" demo "$N" 2>&1) && rc=0 || rc=$?
check "new-agent exits 0" 0 "$rc"
contains "new-agent sets id" "$(cat "$N/agent.json")" '"id": "demo"'
contains "new-agent sets group" "$(cat "$N/agent.json")" '"keiGroup": "pi-agent-demo"'
git -C "$N" rev-parse --is-inside-work-tree >/dev/null 2>&1 && ok "new-agent result is a git repo" || bad "not a git repo"
[ "$(git -C "$N" rev-list --count HEAD 2>/dev/null)" = 1 ] && ok "new-agent made one initial commit" || bad "no initial commit"
[ -z "$(git -C "$N" status --porcelain)" ] && ok "new-agent tree is clean" || bad "tree not clean"
contains "skill uses the new id" "$(cat "$N/skill/SKILL.md")" 'name: demo'
contains "skill name uses the new id" "$(cat "$N/skill/SKILL.md")" 'name: demo'
lacks "skill has no leftover example id" "$(cat "$N/skill/SKILL.md")" "\"agent\": \"example\""

[ "$fail" = 0 ] && echo "ALL PASS" || { echo "FAILURES"; exit 1; }
