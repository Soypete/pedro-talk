#!/usr/bin/env bash
# Pi, Pedro's assistant: the image and the two sandboxes (made-up mailbox, Gmail).
#   pi.sh             builds the image only if it is missing
#   REBUILD=1 pi.sh   builds it again
. "$(dirname "$0")/lib.sh"
[ -f "$PEDRO_HOME/setup.json" ] || die "Run make config first."
for p in podman openshell go git; do has "$p" || die "$p is missing. Run: make check"; done
sync_python
settings write madeup one-voice
image=$(settings get image)
podman info >/dev/null 2>&1 || die "podman is not running. Run: podman machine start"
osh status 2>/dev/null | grep -q Connected || die "the OpenShell gateway does not answer. Run: make check"

if [ "${REBUILD:-}" = 1 ] || ! podman image exists "$image"; then
	echo "building $image (some minutes the first time)..."
	(cd "$ASSISTANT" && images/agent/build.sh . --tag "$image")
	[ "${REBUILD:-}" != 1 ] || echo "A sandbox that is there keeps the old image until you delete it."
else
	echo "image: $image is here (make pi REBUILD=1 builds it again)"
fi

# The credentials are the owner's to hand over, so this script only says how.
have=$(osh provider list 2>/dev/null || true)
missing=""
if ! grep -q '^kei-example ' <<<"$have"; then
	missing=1
	cat <<EOF

The provider kei-example is missing. It gives Pi its Kei credential. First make this Mac's own
installation for Pi (docs/setup.md, Kei). Then, in your own terminal:
  cd $ASSISTANT
  export XDG_CONFIG_HOME=~/.config
  openshell provider profile import -f openshell/providers/kei-runtime.yaml
  (umask 077; kei bot credential --installation PI_INSTALLATION_ID --workspace WORKSPACE > ~/pi.credential)
  scripts/create-kei-provider.sh example ~/pi.credential && rm ~/pi.credential
EOF
fi
if ! grep -q '^search-example ' <<<"$have"; then
	missing=1
	cat <<EOF

The provider search-example is missing. It holds the Brave Search key. In your own terminal (it asks
for the key and does not show it):
  cd $ASSISTANT
  XDG_CONFIG_HOME=~/.config scripts/create-search-provider.sh example
EOF
fi
[ -z "$missing" ] || { echo; die "No sandbox was made. Do the steps above and run make pi again."; }

settings sandbox madeup
if [ -n "$(settings get gmail_connector_id)" ]; then
	settings sandbox gmail
else
	echo "sandbox for Gmail: skipped, because the settings have no Gmail connector id"
fi
echo "Next: make key-test, make mic-test, make demo"
