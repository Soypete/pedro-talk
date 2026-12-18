#!/usr/bin/env bash
# Copy this template into <dir> as agent <id> and validate it.
#   scripts/new-agent.sh <id> <dir>
set -euo pipefail

id=${1:-}
dir=${2:-}
[ -n "$id" ] && [ -n "$dir" ] || { echo "usage: new-agent.sh <id> <dir>" >&2; exit 2; }
[[ $id =~ ^[a-z][a-z0-9-]{0,31}$ ]] || { echo "new-agent: bad_id" >&2; exit 1; }
[ ! -e "$dir" ] || { echo "new-agent: $dir already exists" >&2; exit 1; }

root=$(cd "$(dirname "$0")/.." && pwd -P)
mkdir -p "$dir"
(cd "$root" && tar --exclude=.git --exclude=.agent --exclude=out --exclude=tools/bin -cf - .) | (cd "$dir" && tar -xf -)
mkdir -p "$dir/tools/bin"
for t in inbox web; do
	[ -x "$root/tools/bin/$t-real" ] && cp "$root/tools/bin/$t-real" "$dir/tools/bin/" || true
done

sed -i.bak -e "s/\"id\": *\"[^\"]*\"/\"id\": \"$id\"/" -e "s/\"keiGroup\": *\"[^\"]*\"/\"keiGroup\": \"pi-agent-$id\"/" "$dir/agent.json"
rm -f "$dir/agent.json.bak"
sed -i.bak -e "s/^name: .*/name: $id/" "$dir/skill/SKILL.md"
rm -f "$dir/skill/SKILL.md.bak"

# herdr worktrees need a git repo.
git -C "$dir" init -q -b main
git -C "$dir" add -A
git -C "$dir" -c user.name=pi-agent-template -c user.email=noreply@example.invalid commit -q -m "Initial agent: $id"

(cd "$root" && go run ./cmd/agentcheck "$dir")
