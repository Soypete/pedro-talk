#!/usr/bin/env bash
# Smoke-test an agent's Kei runtime provider (the placeholder swap):
#
#   scripts/provider-swap-test.sh <agent>
#
# Creates a throwaway sandbox (curl image) with the provider kei-<agent>
# attached and a policy that lets only /usr/bin/curl send
# GET /api/v1/runtime/whoami to app.haikeilabs.com:443. Inside, curl sends
# "Authorization: Bearer $KEI_RUNTIME_TOKEN": the sandbox holds only the
# provider's placeholder, and the OpenShell proxy swaps in the real token on
# that request. It prints only
#
#   http_status=<code>
#   installation_id=<id>      (on 200)
#   workspace_id=<id>         (on 200, when the installation has one)
#
# and never the token or any other part of the response. The sandbox is
# deleted on every exit path. Exit 0 on HTTP 200, 1 otherwise, 2 on bad usage.
# This calls the real Kei control plane: the owner runs it, with the provider
# made by scripts/create-kei-provider.sh.
#
# Why no curl in the kei-runtime profile and no separate test profile:
# OpenShell resolves a static credential placeholder by endpoint, not by
# binary (provider profiles docs, "Binary-scoped credential injection"). The
# placeholder is swapped on any request that (1) the sandbox's network policy
# admits for the calling binary and (2) falls inside the profile's endpoint
# binding. So this sandbox's own policy, admitting curl for this one route, is
# enough; the shared profile is not changed, even briefly. The same fact is why
# agent sandboxes must admit no binary but kei-proxy to app.haikeilabs.com
# (sandboxpolicy --kei-provider does that).
#
# OPENSHELL overrides the openshell binary; SWAPTEST_IMAGE the image (it needs
# /bin/sh, sed, tr and /usr/bin/curl).
set -euo pipefail
set +x

die() { echo "provider-swap-test: $1" >&2; exit 2; }
[ $# -eq 1 ] || die "usage: provider-swap-test.sh <agent>"
agent=$1
[[ $agent =~ ^[a-z][a-z0-9-]{0,40}$ ]] || die "bad agent name (want ^[a-z][a-z0-9-]{0,40}\$)"
openshell=${OPENSHELL:-openshell}
image=${SWAPTEST_IMAGE:-docker.io/curlimages/curl:8.17.0@sha256:1501f7cbeae5e1669b57df757eae2ffa1530e143d957c46e2a60e37da93c7bf7}
# OpenShell allows at most 19 characters in a sandbox name, so the agent isn't in it.
name="kei-swap-$(od -An -N3 -tx1 /dev/urandom | tr -d ' \n')"

dir=$(mktemp -d "${TMPDIR:-/tmp}/kei-swaptest.XXXXXX")
created=""
cleanup() {
	[ -z "$created" ] || "$openshell" sandbox delete "$name" >/dev/null 2>&1 || echo "provider-swap-test: delete $name by hand" >&2
	rm -rf "$dir"
}
trap cleanup EXIT

cat >"$dir/policy.yaml" <<'EOF'
version: 1
filesystem_policy:
  include_workdir: false
  read_only: ["/bin", "/usr", "/lib", "/etc", "/proc", "/dev/urandom"]
  read_write: ["/tmp", "/dev/null"]
landlock:
  compatibility: best_effort
network_policies:
  kei_whoami_probe:
    name: kei_whoami_probe
    endpoints:
      - host: "app.haikeilabs.com"
        port: 443
        protocol: rest
        enforcement: enforce
        rules:
          - allow:
              method: GET
              path: "/api/v1/runtime/whoami"
    binaries:
      - path: "/usr/bin/curl"
EOF

created=1
"$openshell" sandbox create --name "$name" --from "$image" --policy "$dir/policy.yaml" \
	--provider "kei-$agent" --no-auto-providers --no-tty --detach >/dev/null

for _ in $(seq 1 30); do
	phase=$("$openshell" sandbox get "$name" 2>/dev/null | sed -n 's/^[[:space:]]*Phase:[[:space:]]*//p' | head -1)
	case "$phase" in
	Ready) break ;;
	*[Ee]rror* | *[Ff]ail*) echo "provider-swap-test: sandbox $name is $phase" >&2; exit 1 ;;
	esac
	sleep 4
done
[ "${phase:-}" = Ready ] || { echo "provider-swap-test: sandbox $name not ready" >&2; exit 1; }

# Runs inside the sandbox. $KEI_RUNTIME_TOKEN is the sandbox's placeholder,
# expanded there (single quotes keep this shell from expanding anything).
probe='b=/tmp/whoami.json
code=$(curl -sS -o "$b" -w "%{http_code}" --max-time 20 -H "Authorization: Bearer $KEI_RUNTIME_TOKEN" https://app.haikeilabs.com/api/v1/runtime/whoami 2>/dev/null) || code=${code:-000}
printf "http_status=%s\n" "$code"
if [ "$code" = 200 ]; then
	{ tr -d "\n" <"$b"; echo; } | sed -n "s/.*[{,][[:space:]]*\"id\"[[:space:]]*:[[:space:]]*\"\([A-Za-z0-9-]\{1,64\}\)\".*/installation_id=\1/p"
	{ tr -d "\n" <"$b"; echo; } | sed -n "s/.*\"workspace_id\"[[:space:]]*:[[:space:]]*\"\([A-Za-z0-9-]\{1,64\}\)\".*/workspace_id=\1/p"
fi
rm -f "$b"'

raw=$("$openshell" sandbox exec "$name" --no-tty --no-login-shell --timeout 60 -- sh -c "$probe" 2>/dev/null) || true
# Pass on only the three expected lines, and never anything token-shaped.
out=$(printf '%s\n' "$raw" | grep -E '^(http_status=[0-9]{3}|installation_id=[A-Za-z0-9-]{1,64}|workspace_id=[A-Za-z0-9-]{1,64})$' | grep -v 'kh_live_' || true)
[ -n "$out" ] || out="http_status=000"
printf '%s\n' "$out"
case "$out" in
*http_status=200*) exit 0 ;;
*http_status=401*) echo "provider-swap-test: 401: Kei rejected the token (placeholder not swapped, or the credential is revoked)" >&2 ;;
*http_status=403*) echo "provider-swap-test: 403: denied (sandbox policy or Kei)" >&2 ;;
esac
exit 1
