#!/bin/bash
# Helpers sourced by bench.sh. bash 3.2 and macOS tools only.

now_ms() { perl -MTime::HiRes=time -e 'printf "%d\n", time*1000'; }

srv=cao-ops
v_new='cli-agent-orchestrator==2.5.5'
v_old='cli-agent-orchestrator==2.5.4'

set_env() {
  local d=$1
  export HOME=$d/home CAO_HOME_DIR=$d/cao CLAUDE_CONFIG_DIR=$d/home/.claude
  export XDG_CONFIG_HOME=$d/xdg/config XDG_DATA_HOME=$d/xdg/data XDG_STATE_HOME=$d/xdg/state XDG_CACHE_HOME=$d/xdg/cache
  export UV_TOOL_DIR=$d/uv/tools UV_TOOL_BIN_DIR=$d/uv/bin
  export UV_CACHE_DIR=$REAL_UV_CACHE UV_PYTHON_INSTALL_DIR=$REAL_UV_PYTHON
  export CAO_API_PORT=9 CAO_AGENT_PLUGINS_ENABLED=1 TMUX_TMPDIR=$d/tmux
  unset TMUX TMUX_PANE
  mkdir -p "$TMUX_TMPDIR" "$HOME" "$CAO_HOME_DIR" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"
}

assert_env() {
  local v val
  for v in HOME CAO_HOME_DIR CLAUDE_CONFIG_DIR XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME UV_TOOL_DIR UV_TOOL_BIN_DIR TMUX_TMPDIR; do
    eval "val=\${$v:-}"
    case "$val" in "$RUNS"/*) ;; *) echo "ABORT: $v=$val is not under $RUNS" >&2; exit 2 ;; esac
  done
  [ "${CAO_API_PORT:-}" = 9 ] || { echo "ABORT: CAO_API_PORT=${CAO_API_PORT:-unset}" >&2; exit 2; }
  [ -z "${TMUX:-}${TMUX_PANE:-}" ] || { echo "ABORT: TMUX is set" >&2; exit 2; }
  [ "$HOME" != "$REAL_HOME" ] || { echo "ABORT: HOME is the real home" >&2; exit 2; }
}

# Fingerprint of the real install. Run with the real HOME.
real_fingerprint() {
  local p
  for p in "$REAL_HOME/.claude/skills" "$REAL_HOME/.kiro/agents" "$REAL_HOME/.kiro/settings/mcp.json" \
           "$REAL_HOME/.aws/cli-agent-orchestrator/skills" "$REAL_HOME/.aws/cli-agent-orchestrator/agent-plugins" \
           "$REAL_HOME/.local/share/uv/tools/cli-agent-orchestrator" "$REAL_HOME/.local/bin/cao"; do
    # __pycache__ is excluded: any cao process on the machine may write bytecode there.
    if [ -e "$p" ]; then printf '%s ' "$p"; find "$p" -not -path '*/__pycache__*' \( -type f -o -type l \) -exec stat -f '%N %z %m %Y' {} + 2>/dev/null | sort | shasum -a 256 | cut -c1-16; else echo "$p absent"; fi
  done
  printf 'claude.json.mcpServers '; jq -S '.mcpServers // {}' "$REAL_HOME/.claude.json" 2>/dev/null | shasum -a 256 | cut -c1-16
}

# One line per file or symlink under the temp HOME and CAO home: path<TAB>content-hash or link target.
snapshot() {
  local root
  for root in "$HOME" "$CAO_HOME_DIR"; do
    find "$root" \( -type f -o -type l \) 2>/dev/null | sort | while IFS= read -r f; do
      if [ -L "$f" ]; then printf '%s\tlink:%s\n' "$f" "$(readlink "$f")"
      else printf '%s\t%s\n' "$f" "$(shasum -a 256 "$f" | cut -c1-64)"; fi
    done
  done
}

# added modified removed
diff_snap() {
  awk -F'\t' 'FILENAME==ARGV[1]{b[$1]=$2;next}{a[$1]=$2}
    END{ad=0;mo=0;rm=0; for(k in a){ if(!(k in b))ad++; else if(a[k]!=b[k])mo++ } for(k in b) if(!(k in a))rm++; print ad, mo, rm }' "$1" "$2"
}

tree_hash() {
  [ -d "$1" ] || { echo none; return; }
  ( cd "$1" && find -L . -type f | LC_ALL=C sort | while IFS= read -r f; do shasum -a 256 "$f"; done ) | shasum -a 256 | cut -c1-64
}

# Where Kiro reads skills for this arm. Arm c: the base of the CAO agent's skill:// glob.
kiro_skill_dir() {
  if [ "$1" = c ]; then
    local a="$HOME/.kiro/agents/developer.json"
    [ -f "$a" ] || { echo none; return; }
    jq -r '[.resources[]? | select(startswith("skill://"))][0] // "none" | sub("^skill://";"") | sub("/\\*.*$";"")' "$a"
  else
    echo "$HOME/.kiro/skills"
  fi
}

# match / nomatch. Remove leg: match means no package skill is left in the seat.
seat_match() {
  local dir=$1 pkg=$2 leg=$3 s n
  if [ "$leg" = remove ]; then
    [ "$dir" = none ] && { echo match; return; }
    for s in "$pkg"/skills/*/; do n=$(basename "$s"); [ -e "$dir/$n" ] && { echo nomatch; return; }; done
    echo match; return
  fi
  [ "$dir" = none ] && { echo nomatch; return; }
  for s in "$pkg"/skills/*/; do
    n=$(basename "$s")
    [ "$(tree_hash "$dir/$n")" = "$(tree_hash "$s")" ] || { echo nomatch; return; }
  done
  echo match
}

kiro_mcp_state() {
  local arm=$1 f j
  if [ "$arm" = c ]; then f="$HOME/.kiro/agents/developer.json"; else f="$HOME/.kiro/settings/mcp.json"; fi
  [ -f "$f" ] || { echo absent; return; }
  j=$(jq -r ".mcpServers[\"$srv\"].args // [] | join(\" \")" "$f" 2>/dev/null)
  case "$j" in *"$v_new"*) echo 2.5.5 ;; *"$v_old"*) echo 2.5.4 ;; "") echo absent ;; *) echo other ;; esac
}

claude_mcp_file_state() {
  local f="$CLAUDE_CONFIG_DIR/.claude.json" j
  [ -f "$f" ] || { echo absent; return; }
  j=$(jq -r ".mcpServers[\"$srv\"].args // [] | join(\" \")" "$f" 2>/dev/null)
  case "$j" in *"$v_new"*) echo 2.5.5 ;; *"$v_old"*) echo 2.5.4 ;; "") echo absent ;; *) echo other ;; esac
}

# `claude mcp list` health-checks servers by spawning them; bounded by a PID watchdog.
claude_mcp_list_line() {
  local out=$1/claude-mcp-list.txt pid w
  claude mcp list >"$out" 2>&1 & pid=$!
  ( sleep 90; kill "$pid" 2>/dev/null ) >/dev/null 2>&1 & w=$!
  wait "$pid" 2>/dev/null
  kill "$w" 2>/dev/null; wait "$w" 2>/dev/null
  grep "^$srv" "$out" | head -1 | tr -d '\r' || true
}

# Commands for an arm's timed step, one shell line each. $P is the package dir.
arm_lines() {
  local arm=$1 op=$2 P=$3 ch=$4
  local k='$HOME/.kiro/settings/mcp.json'
  case "$arm/$op" in
    a/install)
      echo "mkdir -p \"\$HOME/.claude/skills\" && cp -R \"$P\"/skills/. \"\$HOME/.claude/skills/\""
      echo "claude mcp add --scope user $srv -- uvx --from $v_new cao-ops-mcp-server"
      echo "mkdir -p \"\$HOME/.kiro/skills\" && cp -R \"$P\"/skills/. \"\$HOME/.kiro/skills/\""
      echo "mkdir -p \"\$HOME/.kiro/settings\" && { [ -f \"$k\" ] || echo '{\"mcpServers\":{}}' >\"$k\"; } && jq '.mcpServers[\"$srv\"]={\"command\":\"uvx\",\"args\":[\"--from\",\"$v_new\",\"cao-ops-mcp-server\"]}' \"$k\" >\"$k.tmp\" && mv \"$k.tmp\" \"$k\""
      ;;
    a/update)
      echo "cp -R \"$P\"/skills/$ch/. \"\$HOME/.claude/skills/$ch/\""
      echo "cp -R \"$P\"/skills/$ch/. \"\$HOME/.kiro/skills/$ch/\""
      ;;
    a/remove)
      echo "for s in \"$P\"/skills/*/; do rm -rf \"\$HOME/.claude/skills/\$(basename \"\$s\")\"; done"
      echo "claude mcp remove --scope user $srv"
      echo "for s in \"$P\"/skills/*/; do rm -rf \"\$HOME/.kiro/skills/\$(basename \"\$s\")\"; done"
      echo "jq 'del(.mcpServers[\"$srv\"])' \"$k\" >\"$k.tmp\" && mv \"$k.tmp\" \"$k\""
      ;;
    b/install|b/update) echo "bash \"$BENCH/arms/b.sh\" install \"$P\"" ;;
    b/remove) echo "bash \"$BENCH/arms/b.sh\" remove \"$P\"" ;;
    c/install)
      echo "cao plugin add \"$P\""
      echo "cao install developer --provider kiro_cli"
      ;;
    c/update) echo "cao plugin add --force \"$P\"" ;;
    c/remove) echo "cao plugin remove cao --yes" ;;
  esac
}

# Runs the lines on stdin; prints "ms commands failed". Output goes to $1.
run_lines() {
  local log=$1 n=0 f=0 t0 t1 line rc
  local lines; lines=$(cat)
  t0=$(now_ms)
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    n=$((n+1))
    eval "$line" >>"$log" 2>&1; rc=$?
    echo "[rc=$rc] $line" >>"$log"
    [ $rc -eq 0 ] || f=$((f+1))
  done <<EOF
$lines
EOF
  t1=$(now_ms)
  echo "$((t1-t0)) $n $f"
}

# Conflict pre-state, identical for every arm.
seed_conflict() {
  local s
  for s in "$HOME/.claude/skills" "$HOME/.kiro/skills" "$CAO_HOME_DIR/skills"; do
    mkdir -p "$s/cao-agent-routing"
    printf -- '---\nname: cao-agent-routing\ndescription: Local hand-written skill that shares a name with a package skill.\n---\n\nLocal content.\n' >"$s/cao-agent-routing/SKILL.md"
    printf 'local notes\n' >"$s/cao-agent-routing/notes.md"
  done
  claude mcp add --scope user $srv -- uvx --from $v_old cao-ops-mcp-server >/dev/null 2>&1
  mkdir -p "$HOME/.kiro/settings" "$HOME/.kiro/agents"
  printf '{"mcpServers":{"%s":{"command":"uvx","args":["--from","%s","cao-ops-mcp-server"]}}}\n' "$srv" "$v_old" >"$HOME/.kiro/settings/mcp.json"
  printf '{"name":"developer","description":"Hand-written Kiro agent.","prompt":"You are a developer.","tools":["*"],"resources":[]}\n' >"$HOME/.kiro/agents/developer.json"
}
