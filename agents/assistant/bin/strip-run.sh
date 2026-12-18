#!/bin/sh
# Strip wrapper, installed by `make build` as tools/bin/<toolId>-run. The shim
# runs it for both sources. It removes the Kei runtime variables and execs
# tools/bin/<toolId>-real: the CLI never gets the runtime credential, session
# id, control-plane URL or model key. In owner mode Pi holds none of them, so
# this is defense in depth against an operator shell or a future change that
# puts them back in the environment. Every other variable
# (KEI_RUNTIME_SOCKET_PATH and the connector id included) passes through.
set -eu
unset KEI_RUNTIME_TOKEN KEI_SESSION_ID KEI_RUNTIME_CONTROL_PLANE_URL KEI_PI_MODEL_API_KEY
name=$(basename "$0")
tool=${name%-run}
[ "$tool" != "$name" ] || { echo '{"error":"strip_wrapper_misnamed"}' >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd -P)
exec "$here/$tool-real" "$@"
