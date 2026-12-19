#!/usr/bin/env bash
# Offline, read-only checks for the local app.
set -u
missing=0
printf 'Local prerequisites\n'
for cmd in python3 uv; do
  if command -v "$cmd" >/dev/null 2>&1; then printf '  ok %s\n' "$cmd"; else printf '  missing %s\n' "$cmd"; missing=1; fi
done
if command -v kei-proxy >/dev/null 2>&1; then
  printf '  optional kei-proxy is installed\n'
else
  printf '  optional kei-proxy is not installed\n'
fi
printf '  Public kei-proxy 0.20.0 is available; it has not been tested with this app.\n'
printf '  Pi is optional. Its image needs kei-lime-pi, which is not public yet.\n'
exit "$missing"
