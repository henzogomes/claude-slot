#!/bin/sh
# Fails when the plugin's shipped files changed but plugins/slot/.claude-plugin/plugin.json kept
# the same "version". Installed copies only update when the version changes, so a fix pushed
# without a bump never reaches anyone. Tests are not shipped behaviour and need no bump.
#   usage: check-version-bump.sh <base-commit> [<head-commit>]
set -eu
base="${1:-}"
head="${2:-HEAD}"
manifest=plugins/slot/.claude-plugin/plugin.json

case "$base" in
  ""|0000000000000000000000000000000000000000)
    echo "version check: no base commit (new branch or first push), skipped"; exit 0 ;;
esac
if ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  echo "version check: base $base not available, skipped"; exit 0
fi

changed=$(git diff --name-only "$base" "$head" -- plugins/slot ':(exclude)plugins/slot/tests')
if [ -z "$changed" ]; then
  echo "version check: no shipped plugin files changed"; exit 0
fi

version_at() {
  git show "$1:$manifest" 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' 2>/dev/null || true
}
old=$(version_at "$base")
new=$(version_at "$head")
if [ -n "$old" ] && [ "$old" = "$new" ]; then
  echo "version check: FAILED. These shipped files changed but the version is still $new:"
  echo "$changed" | sed 's/^/  /'
  echo "Raise \"version\" in $manifest (e.g. a patch bump for a fix) so installed copies update."
  exit 1
fi
echo "version check: $old -> $new"
