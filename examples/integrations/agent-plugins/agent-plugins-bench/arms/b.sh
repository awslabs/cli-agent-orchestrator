#!/bin/bash
# Arm b: install or remove a whole Agent Plugins package for Claude Code and Kiro CLI.
set -eu
mode=$1 pkg=$2
srv=cao-ops
for seat in "$HOME/.claude/skills" "$HOME/.kiro/skills"; do
  mkdir -p "$seat"
  for s in "$pkg"/skills/*/; do rm -rf "$seat/$(basename "$s")"; done
  [ "$mode" = install ] && cp -R "$pkg"/skills/. "$seat"/
done
claude mcp remove --scope user "$srv" >/dev/null 2>&1 || true
k="$HOME/.kiro/settings/mcp.json"; mkdir -p "${k%/*}"; [ -f "$k" ] || echo '{"mcpServers":{}}' >"$k"
if [ "$mode" = install ]; then
  claude mcp add-json --scope user "$srv" "$(jq -c ".mcpServers[\"$srv\"]|del(.type)|.type=\"stdio\"" "$pkg/mcp.json")" >/dev/null
  jq --slurpfile p "$pkg/mcp.json" ".mcpServers[\"$srv\"]=(\$p[0].mcpServers[\"$srv\"]|del(.type))" "$k" >"$k.tmp" && mv "$k.tmp" "$k"
else
  jq "del(.mcpServers[\"$srv\"])" "$k" >"$k.tmp" && mv "$k.tmp" "$k"
fi
