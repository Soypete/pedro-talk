#!/usr/bin/env bash
# Build an agent's OpenShell sandbox image with podman.
#
#   images/agent/build.sh <agent-dir> [--tag NAME] [--platform linux/arm64,...]
#       [--stage-only DIR]
#
# Needs: podman, git, go (to download Go modules here, where private modules
# resolve, into a staged module cache the build reads as a file:// GOPROXY;
# go.sum still verifies every module. Not `go mod vendor`: on a
# case-insensitive filesystem vendor/github.com/HaikeiLabs and
# vendor/github.com/haikeilabs collide.), and two checkouts, named by environment variables (no default):
#   KEI_CONNECTOR_RUNTIME  the folder of kei-connector-runtime
#   KEI_LIME_PI            the folder of kei-lime-pi (not public yet)
# Pins (override only to move a pin on purpose):
#   KEI_PROXY_REV, KEI_PROXY_VERSION  KEI_LIME_PI_REV=a31beab
# kei-proxy must be 0.16.1 or newer: 0.16.0 looks up the owner's Gmail login under the wrong name
# (credential_not_connected; kei-connector-runtime #364). Run-task needs the version as a number,
# so it is set apart from the tag.
#
# Each build context is staged from git (tracked and unignored files only), so
# nothing ignored, no .agent/ dir and no env file reaches the image. A staged
# file that looks like a credential stops the build. --stage-only stages the
# contexts into DIR and stops (the tests use it).
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd -P)
template=$(cd "$here/../.." && pwd -P)
runtime_repo=${KEI_CONNECTOR_RUNTIME:-}
lime_repo=${KEI_LIME_PI:-}
proxy_rev=${KEI_PROXY_REV:-proxy-v0.16.1}
proxy_version=${KEI_PROXY_VERSION:-0.16.1}
lime_rev=${KEI_LIME_PI_REV:-a31beab}

die() { echo "build.sh: $*" >&2; exit 1; }

[ $# -ge 1 ] || die "usage: build.sh <agent-dir> [--tag NAME] [--platform P] [--stage-only DIR]"
agent=$(cd "$1" && pwd -P) || die "no agent dir $1"
shift
tag="" platform="" stage_only=""
while [ $# -gt 0 ]; do
	case "$1" in
	--tag) tag=${2:?}; shift 2 ;;
	--platform) platform=${2:?}; shift 2 ;;
	--stage-only) stage_only=${2:?}; shift 2 ;;
	*) die "unknown argument $1" ;;
	esac
done
[ -n "$runtime_repo" ] || die "set KEI_CONNECTOR_RUNTIME to your kei-connector-runtime checkout"
[ -n "$lime_repo" ] || die "set KEI_LIME_PI to your kei-lime-pi checkout (not public yet)"
[ -f "$agent/agent.json" ] || die "$agent has no agent.json"
[ -f "$agent/policy/kei-tools.json" ] || die "$agent has no policy/kei-tools.json (use {\"schema\":\"kei.tool-manifest/v3\",\"tools\":[]} for none)"
id=$(sed -n 's/^[[:space:]]*"id"[[:space:]]*:[[:space:]]*"\([a-z][a-z0-9-]*\)".*/\1/p' "$agent/agent.json" | head -1)
[ -n "$id" ] || die "agent.json has no id"
tag=${tag:-localhost/pi-agent-$id:dev}

if [ -n "$stage_only" ]; then
	mkdir -p "$stage_only"
	stage=$(cd "$stage_only" && pwd -P)
else
	stage=$(mktemp -d "${TMPDIR:-/tmp}/agent-image.XXXXXX")
	trap 'chmod -R u+w "$stage" 2>/dev/null; rm -rf "$stage"' EXIT
fi

# copy_tree SRC DEST: tracked and unignored files of the git work tree at SRC.
copy_tree() {
	local src=$1 dest=$2
	mkdir -p "$dest"
	(cd "$src" && git ls-files -co --exclude-standard -z .) |
		(cd "$src" && grep -zv -E '(^|/)(\.agent|\.git|node_modules|out)(/|$)|(^|/)(\.env[^/]*|[^/]*proxy\.env)$' |
			xargs -0 -I{} sh -c 'test -e "$1" && mkdir -p "$2/$(dirname "$1")" && cp -p "$1" "$2/$1"' _ {} "$dest")
}

# archive_rev REPO REV DEST: the tree at REV, nothing from the work tree.
archive_rev() {
	local repo=$1 rev=$2 dest=$3
	git -C "$repo" rev-parse -q --verify "$rev^{commit}" >/dev/null || die "$repo has no $rev"
	mkdir -p "$dest"
	git -C "$repo" archive --format=tar "$rev" | tar -x -C "$dest"
}

download() { (cd "$1" && GOMODCACHE="$stage/gomod" GOFLAGS=-mod=mod go mod download) || die "go mod download failed in $1"; }

echo "staging contexts in $stage" >&2
copy_tree "$agent" "$stage/agent"
copy_tree "$template" "$stage/template"
archive_rev "$runtime_repo" "$proxy_rev" "$stage/kei-runtime"
archive_rev "$lime_repo" "$lime_rev" "$stage/kei-lime-pi"
rm -rf "$stage/agent/tools/bin" "$stage/kei-runtime/.github"
mkdir -p "$stage/kei-runtime/cmd/agent-manifestcheck"
cp "$here/_manifestcheck/main.go" "$stage/kei-runtime/cmd/agent-manifestcheck/main.go"
download "$stage/agent"
download "$stage/template"
download "$stage/kei-runtime"

# The tool manifest must pass kei-proxy's own loader (pinned version) and the
# template's v3 rules before anything is built. Nothing is registered here:
# tools are registered at sandbox start-up by kei-proxy runtime bootstrap.
(cd "$stage/kei-runtime" && GOMODCACHE="$stage/gomod" GOFLAGS=-mod=mod GOTOOLCHAIN=local \
	go run ./cmd/agent-manifestcheck "$stage/agent/policy/kei-tools.json" "$stage/agent/agent.json") >&2 ||
	die "policy/kei-tools.json is not a valid tool manifest"

# Refuse anything in the agent or template context that looks like a Kei
# runtime credential or a private key (tests may hold dummy kh_live_ values).
# The upstream archives come from pinned revisions and are not scanned.
if grep -rIl -E 'kh_live_[A-Za-z0-9_-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----' \
	--exclude='*_test.go' --exclude='*_test.sh' --exclude='*.test.ts' "$stage/agent" "$stage/template" >/dev/null 2>&1; then
	die "a staged file looks like a credential; refusing to build"
fi

[ -z "$stage_only" ] || exit 0

args=(build --file "$here/Containerfile" --tag "$tag"
	--build-context "template=$stage/template"
	--build-context "kei-runtime=$stage/kei-runtime"
	--build-context "kei-lime-pi=$stage/kei-lime-pi"
	--build-context "gomod=$stage/gomod/cache/download"
	--build-arg "KEI_LIME_PI_COMMIT=$lime_rev"
	--build-arg "KEI_PROXY_VERSION=$proxy_version")
[ -z "$platform" ] || args+=(--platform "$platform")
podman "${args[@]}" "$stage/agent"
echo "$tag"
