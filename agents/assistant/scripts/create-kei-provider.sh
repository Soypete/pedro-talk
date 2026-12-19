#!/usr/bin/env bash
# Create an agent's Kei runtime provider on the OpenShell gateway:
#
#   scripts/create-kei-provider.sh <agent> <credential-file>
#
# runs, once:
#
#   openshell provider create --name kei-<agent> --type kei-runtime --credential KEI_RUNTIME_TOKEN
#
# with KEI_RUNTIME_TOKEN set from <credential-file> in that command's
# environment only: never on a command line, never exported to this shell,
# never printed. --credential names the variable, so openshell reads the value
# from its own environment.
#
# <credential-file> is the line `kei bot credential` printed for the agent's
# runtime installation. It must be a regular file (not a terminal, device,
# FIFO or symlink), mode 0600, holding one kh_live_ token. The kei-runtime
# provider profile must already be imported (openshell/providers).
#
# OPENSHELL overrides the openshell binary (tests use a stub). Exit 0 on
# success, 2 on bad usage or a refused credential file, else openshell's code.
set -euo pipefail
set +x

die() { echo "create-kei-provider: $1" >&2; exit "${2:-2}"; }

[ $# -eq 2 ] || die "usage: create-kei-provider.sh <agent> <credential-file>"
agent=$1
cred=$2
openshell=${OPENSHELL:-openshell}

[[ $agent =~ ^[a-z][a-z0-9-]{0,40}$ ]] || die "bad agent name (want ^[a-z][a-z0-9-]{0,40}\$)"
[ ! -L "$cred" ] || die "credential file is a symlink; give the file itself"
[ ! -c "$cred" ] || die "credential file is a terminal or character device"
[ -f "$cred" ] || die "credential file is missing or not a regular file"
mode=$(stat -c %a "$cred" 2>/dev/null || stat -f %Lp "$cred" 2>/dev/null) || die "cannot stat the credential file"
[ "$mode" = 600 ] || die "credential file mode is $mode; want 0600 (chmod 600 <file>)"
[ -r "$cred" ] || die "credential file is not readable"

tok=""
IFS= read -r tok <"$cred" || [ -n "$tok" ] || die "credential file is empty"
# (No {m,n} bound over 255: bash 3.2's regex library rejects it.)
if [[ ! $tok =~ ^kh_live_[A-Za-z0-9_-]+$ ]] || [ "${#tok}" -lt 20 ] || [ "${#tok}" -gt 4096 ]; then
	tok=""
	die "credential file does not hold one kh_live_ runtime token"
fi

# The assignment prefix puts the token in openshell's environment only.
rc=0
KEI_RUNTIME_TOKEN=$tok "$openshell" provider create \
	--name "kei-$agent" --type kei-runtime --credential KEI_RUNTIME_TOKEN || rc=$?
tok=""
[ "$rc" -eq 0 ] || die "openshell provider create failed (exit $rc)" "$rc"
echo "created provider kei-$agent (type kei-runtime)"
