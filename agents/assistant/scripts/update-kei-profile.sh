#!/usr/bin/env bash
# Update the kei-runtime provider profile already on the OpenShell gateway:
#
#   scripts/update-kei-profile.sh [profile-file]
#
# The default file is openshell/providers/kei-runtime.yaml. A saved export
# works too, to go back to it. OpenShell refuses an update that does not carry
# the gateway profile's current resource_version, so this exports the profile,
# puts that version in a temporary copy of the file and updates from the copy.
# The file itself is not changed, and a profile holds no secret. The first
# time, use `openshell provider profile import` instead.
#
# OPENSHELL overrides the openshell binary (tests use a stub). Exit 0 on
# success, 2 on bad usage, 1 when the current version cannot be read, else
# openshell's code.
set -euo pipefail

die() { echo "update-kei-profile: $1" >&2; exit "${2:-2}"; }
here=$(cd "$(dirname "$0")/.." && pwd -P)
openshell=${OPENSHELL:-openshell}

[ $# -le 1 ] || die "usage: update-kei-profile.sh [profile-file]"
file=${1:-$here/openshell/providers/kei-runtime.yaml}
[ -f "$file" ] || die "no profile file $file"
grep -qx 'id: kei-runtime' "$file" || die "$file is not the kei-runtime profile"

current=$("$openshell" provider profile export kei-runtime) ||
	die "cannot export kei-runtime; if it is not on the gateway yet, use: openshell provider profile import -f $file" 1
version=$(printf '%s\n' "$current" | sed -n 's/^resource_version: \([1-9][0-9]*\)$/\1/p')
[[ $version =~ ^[1-9][0-9]*$ ]] || die "the exported profile has no usable resource_version" 1

dir=$(mktemp -d "${TMPDIR:-/tmp}/kei-profile.XXXXXX")
trap 'rm -rf "$dir"' EXIT
{
	printf 'resource_version: %s\n' "$version"
	sed '/^resource_version:/d' "$file"
} >"$dir/kei-runtime.yaml"
rc=0
"$openshell" provider profile update -f "$dir/kei-runtime.yaml" kei-runtime || rc=$?
[ "$rc" -eq 0 ] || die "openshell provider profile update failed (exit $rc)" "$rc"
echo "updated profile kei-runtime (was resource_version $version)"
