#!/usr/bin/env bash
# Print (or with --run, execute) the kei policy commands for an agent directory.
#   policy/apply.sh <agent-dir> [--run]
# Reads keiGroup from <agent-dir>/agent.json and the allow and deny lists from
# <agent-dir>/policy/kei-policy.json. The workspace comes from $KEI_WORKSPACE.
# Printed targets are single-quoted so a pasted "**" is not globbed.
set -euo pipefail

dir=${1:-}
mode=${2:-}
[ -n "$dir" ] && [ -d "$dir" ] || { echo "usage: apply.sh <agent-dir> [--run]" >&2; exit 2; }
case "$mode" in ""|--run) ;; *) echo "usage: apply.sh <agent-dir> [--run]" >&2; exit 2 ;; esac
dir=$(cd "$dir" && pwd -P)

group=$(sed -n 's/.*"keiGroup"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$dir/agent.json" | head -n1)
[ -n "$group" ] || { echo "apply.sh: keiGroup_missing" >&2; exit 1; }

# list <key>: one string per line from inside the "<key>" array.
list() {
	tr -d '\n' <"$dir/policy/kei-policy.json" | sed -n 's/.*"'"$1"'"[[:space:]]*:[[:space:]]*\[\([^]]*\)\].*/\1/p' | grep -o '"[^"]*"' | tr -d '"' || true
}
allows=$(list allow)
[ -n "$allows" ] || { echo "apply.sh: allow_missing" >&2; exit 1; }
denies=$(list deny)

if [ "$mode" = --run ]; then
	[ -n "${KEI_WORKSPACE:-}" ] || { echo "apply.sh: KEI_WORKSPACE is not set" >&2; exit 1; }
fi

# emit <--allow|--deny> <targets>
emit() {
	local flag=$1 a
	[ -n "$2" ] || return 0
	while IFS= read -r a; do
		a=${a//\{\{WORKTREE\}\}/$dir}
		if [ "$mode" = --run ]; then
			kei policy create --workspace "$KEI_WORKSPACE" --group "$group" "$flag" "$a"
		else
			printf 'kei policy create --workspace "$KEI_WORKSPACE" --group %s %s %s\n' "$group" "$flag" "'$a'"
		fi
	done <<<"$2"
}
emit --allow "$allows"
emit --deny "$denies"
