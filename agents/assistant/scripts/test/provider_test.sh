#!/usr/bin/env bash
# Offline tests for scripts/create-kei-provider.sh and the argument checks of
# scripts/provider-swap-test.sh. A stub openshell stands in for the CLI and
# records only its argv and whether the token reached its environment. Dummy
# token only.
set -eu
ROOT=$(cd "$(dirname "$0")/../.." && pwd -P)
TMP=$(cd "$(mktemp -d /tmp/pvt.XXXXXX)" && pwd -P)
trap 'rm -rf "$TMP"' EXIT
fail=0
ok()  { echo "ok   - $1"; }
bad() { echo "FAIL - $1"; fail=1; }
check() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1 (exit $3, want $2)"; fi; }
contains() { case "$2" in *"$3"*) ok "$1" ;; *) bad "$1 (missing '$3' in: $2)" ;; esac; }
lacks() { case "$2" in *"$3"*) bad "$1 (found '$3')" ;; *) ok "$1" ;; esac; }

TOKEN="kh_live_DUMMYdummyDUMMYdummy0000"
# Like OpenShell, the stubs refuse a sandbox name over 19 characters.
NAMECHECK="$TMP/name-check"
cat >"$NAMECHECK" <<'EOF'
case "$1 $2" in "sandbox create")
	prev=""
	for a do
		if [ "$prev" = --name ] && [ "${#a}" -gt 19 ]; then
			echo "stub: sandbox name over 19 characters: $a" >&2
			exit 9
		fi
		prev=$a
	done ;;
esac
EOF
STUB="$TMP/openshell"
cat >"$STUB" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >"$TMP/argv"
. "$NAMECHECK"
prev=""; for a do [ "\$prev" = --policy ] && cp "\$a" "$TMP/policy"; prev=\$a; done
if [ "\${KEI_RUNTIME_TOKEN:-}" = "$TOKEN" ]; then echo token-in-env >"$TMP/env"; else echo no-token >"$TMP/env"; fi
exit \${STUB_EXIT:-0}
EOF
chmod 755 "$STUB"
CP="$ROOT/scripts/create-kei-provider.sh"
run() { OPENSHELL="$STUB" "$CP" "$@" 2>&1; }

cred="$TMP/cred"
printf '%s\n' "$TOKEN" >"$cred"
chmod 600 "$cred"

# --- happy path ---
rm -f "$TMP/argv" "$TMP/env"
out=$(run socials "$cred") && rc=0 || rc=$?
check "create exits 0" 0 "$rc"
contains "create names the provider" "$(cat "$TMP/argv")" "provider create --name kei-socials --type kei-runtime --credential KEI_RUNTIME_TOKEN"
lacks "token is not on openshell's argv" "$(cat "$TMP/argv")" "$TOKEN"
contains "token is in openshell's environment" "$(cat "$TMP/env")" "token-in-env"
lacks "token is not printed" "$out" "$TOKEN"
lacks "token is not printed (prefix)" "$out" "kh_live_"

# --- openshell failure passes its code through, no token printed ---
out=$(STUB_EXIT=7 run socials "$cred") && rc=0 || rc=$?
check "openshell failure exit passes through" 7 "$rc"
lacks "failure does not print the token" "$out" "$TOKEN"

# --- refusals: openshell is never called ---
refuse() { # name, expected-message, args...
	local name=$1 msg=$2
	shift 2
	rm -f "$TMP/argv"
	out=$(run "$@") && rc=0 || rc=$?
	check "$name exits 2" 2 "$rc"
	contains "$name says why" "$out" "$msg"
	[ ! -e "$TMP/argv" ] && ok "$name does not call openshell" || bad "$name called openshell"
	lacks "$name does not print the token" "$out" "$TOKEN"
}
chmod 644 "$cred"
refuse "mode 0644" "want 0600" socials "$cred"
chmod 400 "$cred"
refuse "mode 0400" "want 0600" socials "$cred"
chmod 600 "$cred"
ln -s "$cred" "$TMP/link"
refuse "symlink" "symlink" socials "$TMP/link"
refuse "missing file" "not a regular file" socials "$TMP/nope"
refuse "directory" "not a regular file" socials "$TMP"
refuse "terminal or device" "character device" socials /dev/null
printf 'openshell:resolve:env:v1_KEI_RUNTIME_TOKEN\n' >"$TMP/ph" && chmod 600 "$TMP/ph"
refuse "not a kh_live_ token" "kh_live_" socials "$TMP/ph"
: >"$TMP/empty" && chmod 600 "$TMP/empty"
refuse "empty file" "empty" socials "$TMP/empty"
refuse "bad agent name" "bad agent name" "Bad;name" "$cred"
refuse "no arguments" "usage"
refuse "one argument" "usage" socials

# --- create-search-provider.sh: the key is typed at a terminal ---
SP_KEY="MADEUPsearchKEY_0123456789-ab"
SS="$ROOT/scripts/create-search-provider.sh"
SSTUB="$TMP/openshell-search"
cat >"$SSTUB" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >>"$TMP/search-calls"
case "\$1 \$2 \$3" in
"provider profile export") [ -z "\${STUB_NO_PROFILE:-}" ] || exit 5 ;;
"provider profile import") [ -f "\$5" ] || exit 8; exit \${STUB_IMPORT_EXIT:-0} ;;
"provider create --name")
	[ "\${BRAVE_SEARCH_API_KEY:-}" = "$SP_KEY" ] && echo key-in-env >>"$TMP/search-calls"
	echo "stub output \${STUB_LEAK:+\$BRAVE_SEARCH_API_KEY}"
	exit \${STUB_EXIT:-0} ;;
esac
EOF
chmod 755 "$SSTUB"
# attty <typed text> <command...> runs a command on a new terminal, types the
# text once the prompt is there, and prints all the terminal showed.
cat >"$TMP/attty.py" <<'EOF'
import os, pty, select, sys, time
typed, cmd = sys.argv[1].encode().decode("unicode_escape").encode(), sys.argv[2:]
pid, fd = pty.fork()
if pid == 0:
    os.execvp(cmd[0], cmd)
seen, sent, end = b"", False, time.time() + 20
while time.time() < end:
    if select.select([fd], [], [], 0.2)[0]:
        try:
            b = os.read(fd, 4096)
        except OSError:
            b = b""
        if not b:
            break
        seen += b
    if not sent and b"hidden" in seen:
        time.sleep(0.2)
        os.write(fd, typed)
        sent = True
sys.stdout.write(seen.decode(errors="replace"))
_, st = os.waitpid(pid, 0)
sys.exit(os.waitstatus_to_exitcode(st) % 256)
EOF
searchp() { # typed text, arguments...
	local typed=$1
	shift
	rm -f "$TMP/search-calls"; : >"$TMP/search-calls"
	mkdir -p "$TMP/shome" "$TMP/stmp"
	HOME="$TMP/shome" TMPDIR="$TMP/stmp" OPENSHELL="$SSTUB" python3 "$TMP/attty.py" "$typed" "$@" 2>&1
}
nokey() { # name, output
	lacks "$1: the key is not shown" "$2" "$SP_KEY"
	lacks "$1: the key is not on a command line" "$(cat "$TMP/search-calls")" "$SP_KEY"
	[ -z "$(grep -rl "$SP_KEY" "$TMP/shome" "$TMP/stmp" 2>/dev/null)" ] && ok "$1: the key is in no file" || bad "$1: the key is in a file"
}
out=$(searchp "$SP_KEY\\n" "$SS" socials) && rc=0 || rc=$?
check "create-search-provider exits 0" 0 "$rc"
contains "it creates the provider" "$(cat "$TMP/search-calls")" "provider create --name search-socials --type brave-search --credential BRAVE_SEARCH_API_KEY"
contains "the key is in openshell's environment" "$(cat "$TMP/search-calls")" key-in-env
lacks "an existing profile is not imported again" "$(cat "$TMP/search-calls")" "profile import"
nokey "create" "$out"
out=$(searchp "$SP_KEY\\n" bash -x "$SS" socials) && rc=0 || rc=$?
check "with bash -x it exits 0" 0 "$rc"
nokey "bash -x" "$out"
out=$(STUB_LEAK=1 searchp "$SP_KEY\\n" "$SS" socials) && rc=0 || rc=$?
nokey "openshell prints the key" "$out"
out=$(STUB_NO_PROFILE=1 searchp "$SP_KEY\\n" "$SS" socials) && rc=0 || rc=$?
check "without the profile it exits 0" 0 "$rc"
contains "it imports the profile" "$(cat "$TMP/search-calls")" "provider profile import -f $ROOT/openshell/providers/brave-search.yaml"
out=$(STUB_NO_PROFILE=1 STUB_IMPORT_EXIT=6 searchp "$SP_KEY\\n" "$SS" socials) && rc=0 || rc=$?
check "a failed import passes its code" 6 "$rc"
lacks "a failed import asks for no key" "$out" hidden
out=$(STUB_EXIT=7 searchp "$SP_KEY\\n" "$SS" socials) && rc=0 || rc=$?
check "a failed create passes its code" 7 "$rc"
nokey "failed create" "$out"
for typed in "\\n" "short\\n" "has a space in the key 0123\\n" "openshell:resolve:env:BRAVE_SEARCH_API_KEY\\n"; do
	out=$(searchp "$typed" "$SS" socials) && rc=0 || rc=$?
	check "a bad key ($typed) exits 2" 2 "$rc"
	lacks "a bad key creates nothing" "$(cat "$TMP/search-calls")" "provider create"
done
# Ctrl-C at the prompt: nothing is created and the terminal shows input again.
out=$(searchp "\\x03" bash -c "trap : INT; '$SS' socials; stty -a") && rc=0 || rc=$?
lacks "Ctrl-C creates nothing" "$(cat "$TMP/search-calls")" "provider create"
lacks "Ctrl-C leaves echo on" "$out" "-echo "
contains "Ctrl-C: stty was read" "$out" "echo"
: >"$TMP/search-calls"
for args in "" "Bad;name" "socials $SP_KEY"; do
	# shellcheck disable=SC2086 # words on purpose
	out=$(printf '%s\n' "$SP_KEY" | OPENSHELL="$SSTUB" "$SS" $args 2>&1) && rc=0 || rc=$?
	check "bad arguments exit 2" 2 "$rc"
	lacks "bad arguments: the key is not printed" "$out" "$SP_KEY"
done
out=$(printf '%s\n' "$SP_KEY" | OPENSHELL="$SSTUB" "$SS" socials 2>&1) && rc=0 || rc=$?
check "without a terminal it exits 2" 2 "$rc"
contains "without a terminal it says why" "$out" "terminal"
[ ! -s "$TMP/search-calls" ] && ok "without a terminal openshell is not called" || bad "without a terminal openshell was called"

# --- provider-swap-test.sh refuses bad usage before touching the gateway ---
SW="$ROOT/scripts/provider-swap-test.sh"
if [ -x "$SW" ]; then
	rm -f "$TMP/argv"
	out=$(OPENSHELL="$STUB" "$SW" 2>&1) && rc=0 || rc=$?
	check "swap test without agent exits 2" 2 "$rc"
	out=$(OPENSHELL="$STUB" "$SW" "Bad;name" 2>&1) && rc=0 || rc=$?
	check "swap test bad agent exits 2" 2 "$rc"
	[ ! -e "$TMP/argv" ] && ok "swap test bad usage does not call openshell" || bad "swap test called openshell"
fi

# --- create-sandbox.sh: provider by default, mount only as the fallback ---
SP="$TMP/sandboxpolicy"
(cd "$ROOT" && go build -o "$SP" ./cmd/sandboxpolicy)
CS="$ROOT/scripts/create-sandbox.sh"
rm -f "$TMP/argv" "$TMP/policy"
out=$(OPENSHELL="$STUB" SANDBOXPOLICY="$SP" "$CS" "$ROOT" --image localhost/pi-agent-example:dev \
	--model-endpoint https://models.example.test/v1 2>&1) && rc=0 || rc=$?
check "create-sandbox exits 0" 0 "$rc"
contains "create-sandbox attaches the agent's provider" "$(cat "$TMP/argv")" "--provider kei-example"
contains "create-sandbox names the image" "$(cat "$TMP/argv")" "--from localhost/pi-agent-example:dev"
lacks "provider mode mounts nothing" "$(cat "$TMP/argv")" "driver-config-json"
lacks "provider-mode policy has no own kei-proxy rule" "$(cat "$TMP/policy")" "kei_control_plane"
contains "policy keeps the model rule" "$(cat "$TMP/policy")" "/usr/local/bin/node"
rm -f "$TMP/argv" "$TMP/policy"
out=$(OPENSHELL="$STUB" SANDBOXPOLICY="$SP" "$CS" "$ROOT" --image localhost/pi-agent-example:dev \
	--model-endpoint https://models.example.test/v1 --credential-mount "$cred" 2>&1) && rc=0 || rc=$?
check "create-sandbox (mount fallback) exits 0" 0 "$rc"
lacks "mount fallback attaches no provider" "$(cat "$TMP/argv")" "--provider"
contains "mount fallback binds the file read-only" "$(cat "$TMP/argv")" "\"target\":\"/run/kei/credential\",\"read_only\":true"
contains "mount fallback policy keeps kei-proxy's rule" "$(cat "$TMP/policy")" "kei_control_plane"
lacks "create-sandbox never reads the credential" "$out$(cat "$TMP/argv")" "$TOKEN"

rm -f "$TMP/argv"
out=$(OPENSHELL="$STUB" SANDBOXPOLICY="$SP" "$CS" "$ROOT" --image localhost/pi-agent-example:dev \
	--model-endpoint https://models.example.test/v1 --search-provider 2>&1) && rc=0 || rc=$?
check "create-sandbox --search-provider exits 0" 0 "$rc"
contains "--search-provider attaches both providers" "$(cat "$TMP/argv")" "--provider kei-example --provider search-example"

# A sandbox name over 19 characters is refused before openshell is called,
# whether it is the agent id or --name; a shorter --name fixes a long id.
mkdir "$TMP/long"
printf '{\n  "id": "a2345678901234567890"\n}\n' >"$TMP/long/agent.json"
printf '#!/bin/sh\necho "version: 1"\n' >"$TMP/nopolicy"
chmod 755 "$TMP/nopolicy"
cs() { rm -f "$TMP/argv"; OPENSHELL="$STUB" SANDBOXPOLICY="$TMP/nopolicy" "$CS" "$@" --image i:dev --model-endpoint https://models.example.test/v1 2>&1; }
for args in "$TMP/long" "$ROOT --name a2345678901234567890"; do
	# shellcheck disable=SC2086 # two words on purpose
	out=$(cs $args) && rc=0 || rc=$?
	check "a 20-character sandbox name exits 2" 2 "$rc"
	contains "a 20-character sandbox name says why" "$out" "at most 19"
	contains "a 20-character sandbox name says what to do" "$out" "--name"
	[ ! -e "$TMP/argv" ] && ok "a 20-character sandbox name does not call openshell" || bad "a 20-character sandbox name called openshell"
done
out=$(cs "$TMP/long" --name a234567890123456789) && rc=0 || rc=$?
check "a 19-character --name for a long agent id exits 0" 0 "$rc"
contains "the provider keeps the agent id" "$(cat "$TMP/argv")" "--provider kei-a2345678901234567890"
out=$(OPENSHELL="$STUB" SANDBOXPOLICY="$SP" "$CS" "$ROOT" --image x --model-endpoint https://m.example.test/v1 --credential-mount relative/path 2>&1) && rc=0 || rc=$?
check "relative mount path refused" 2 "$rc"

# --- provider-swap-test.sh against a stub gateway ---
# "sandbox exec" runs the script's own probe, with a fake curl and a sed that,
# like busybox's, ends its output without a newline when its input has none.
mkdir "$TMP/box"
cat >"$TMP/box/curl" <<EOF
#!/bin/sh
while [ \$# -gt 0 ]; do [ "\$1" = -o ] && out=\$2; shift; done
printf '{"id":"inst-123","secret":"x",\n"workspace_id":"ws-9"}' >"\$out"
cat "$TMP/status"
EOF
cat >"$TMP/box/sed" <<EOF
#!/bin/sh
cat >"$TMP/sed-in"
if [ -n "\$(tail -c 1 "$TMP/sed-in")" ]; then
	printf '%s' "\$($(command -v sed) "\$@" <"$TMP/sed-in")"
else
	$(command -v sed) "\$@" <"$TMP/sed-in"
fi
EOF
chmod 755 "$TMP/box/curl" "$TMP/box/sed"
printf 200 >"$TMP/status"
SWSTUB="$TMP/os-swap"
cat >"$SWSTUB" <<EOF
#!/bin/sh
echo "\$*" >>"$TMP/swap-calls"
. "$NAMECHECK"
case "\$1 \$2" in
"sandbox create") prev=""; for a do [ "\$prev" = --policy ] && cp "\$a" "$TMP/swap-policy"; prev=\$a; done ;;
"sandbox get") echo "  Phase: Ready" ;;
"sandbox exec")
	for probe do :; done
	printf '%s\n' "\$probe" | sed "s#/tmp/whoami.json#$TMP/whoami.json#" >"$TMP/probe"
	PATH="$TMP/box:\$PATH" KEI_RUNTIME_TOKEN=placeholder sh "$TMP/probe"
	printf '\nkh_live_LEAKLEAKLEAKLEAK\n{"id":"inst-123","secret":"x"}\n' ;;
esac
exit 0
EOF
chmod 755 "$SWSTUB"
rm -f "$TMP/swap-calls"
out=$(OPENSHELL="$SWSTUB" "$SW" socials 2>&1) && rc=0 || rc=$?
check "swap test exits 0 on 200" 0 "$rc"
contains "swap test prints the status" "$out" "http_status=200"
contains "swap test prints the installation id" "$out" "installation_id=inst-123"
contains "swap test prints the workspace id" "$out" "workspace_id=ws-9"
lacks "swap test drops token-shaped lines" "$out" "kh_live_"
lacks "swap test drops the body" "$out" "secret"
contains "swap test attaches the provider" "$(cat "$TMP/swap-calls")" "--provider kei-socials"
contains "swap test deletes its sandbox" "$(cat "$TMP/swap-calls")" "sandbox delete kei-swap-"
contains "swap policy admits curl only" "$(cat "$TMP/swap-policy")" '- path: "/usr/bin/curl"'
contains "swap policy allows whoami GET only" "$(cat "$TMP/swap-policy")" 'path: "/api/v1/runtime/whoami"'
[ "$(grep -c 'method:' "$TMP/swap-policy")" = 1 ] && ok "swap policy has one rule" || bad "swap policy has more than one rule"
if [ -n "${OPENSHELL_CLI:-}" ]; then
	"$OPENSHELL_CLI" policy lint "$TMP/swap-policy" >/dev/null 2>&1 && ok "swap policy lints" || bad "swap policy lint failed"
fi
printf 401 >"$TMP/status"
out=$(OPENSHELL="$SWSTUB" "$SW" socials 2>&1) && rc=0 || rc=$?
check "swap test exits 1 on 401" 1 "$rc"
[ "$(grep -c 'sandbox delete' "$TMP/swap-calls")" = 2 ] && ok "swap test deletes on failure too" || bad "no delete on failure"
"$SWSTUB" sandbox create --name a234567890123456789 2>/dev/null && rc=0 || rc=$?
check "the stub takes a 19-character sandbox name" 0 "$rc"
"$SWSTUB" sandbox create --name a2345678901234567890 2>/dev/null && rc=0 || rc=$?
check "the stub refuses a 20-character sandbox name" 9 "$rc"
"$STUB" sandbox create --name a2345678901234567890 2>/dev/null && rc=0 || rc=$?
check "the create-sandbox stub refuses it too" 9 "$rc"

# --- update-kei-profile.sh: the stub refuses an update without the gateway's
# current resource_version, as OpenShell does ---
UP="$ROOT/scripts/update-kei-profile.sh"
UPSTUB="$TMP/openshell-profile"
cat >"$UPSTUB" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >>"$TMP/up-calls"
case "\$1 \$2 \$3" in
"provider profile export")
	[ -z "\${STUB_NO_PROFILE:-}" ] || { echo "not found" >&2; exit 5; }
	printf 'id: kei-runtime\n%s\nnested:\n  resource_version: 99\n' "\${STUB_VERSION:-resource_version: 7}" ;;
"provider profile update")
	cp "\$5" "$TMP/up-file"
	[ "\$(grep '^resource_version:' "\$5")" = "resource_version: 7" ] || { echo "requires a non-zero resource_version" >&2; exit 6; } ;;
esac
EOF
chmod 755 "$UPSTUB"
up() { : >"$TMP/up-calls"; rm -f "$TMP/up-file"; OPENSHELL="$UPSTUB" "$UP" "$@" 2>&1; }
profile="$ROOT/openshell/providers/kei-runtime.yaml"
before=$(cksum <"$profile")
out=$(up) && rc=0 || rc=$?
check "profile update exits 0" 0 "$rc"
contains "profile update names the profile" "$(cat "$TMP/up-calls")" "/kei-runtime.yaml kei-runtime"
[ "$(grep -v '^resource_version:' "$TMP/up-file" | cksum)" = "$before" ] && ok "profile update changes nothing else" || bad "profile update changed the profile"
[ "$(cksum <"$profile")" = "$before" ] && ok "profile update leaves the repo file alone" || bad "profile update edited the repo file"
# A saved export carries an old version: it is replaced, not repeated.
printf 'id: kei-runtime\nresource_version: 2\ndisplay_name: old\n' >"$TMP/saved.yaml"
out=$(up "$TMP/saved.yaml") && rc=0 || rc=$?
check "restoring a saved export exits 0" 0 "$rc"
contains "restoring sends the saved profile" "$(cat "$TMP/up-file")" "display_name: old"
no_update() { # name, want-exit
	check "$1 exits $2" "$2" "$rc"
	case "$(cat "$TMP/up-calls")" in *"profile update"*) bad "$1 sent an update" ;; *) ok "$1 sends no update" ;; esac
}
out=$(STUB_NO_PROFILE=1 up) && rc=0 || rc=$?
no_update "profile not on the gateway" 1
contains "profile not on the gateway says import" "$out" "import"
for v in "resource_version: 0" "resource_version: x" "other: 1"; do
	out=$(STUB_VERSION="$v" up) && rc=0 || rc=$?
	no_update "export with '$v'" 1
done
out=$(up "$TMP/nope") && rc=0 || rc=$?
no_update "missing profile file" 2
printf 'id: github\n' >"$TMP/other.yaml"
out=$(up "$TMP/other.yaml") && rc=0 || rc=$?
no_update "another profile's file" 2

[ "$fail" = 0 ] && echo "ALL PASS" || { echo "FAILURES"; exit 1; }
