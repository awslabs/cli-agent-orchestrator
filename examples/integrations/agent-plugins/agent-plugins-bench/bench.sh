#!/bin/bash
# Agent Plugins three-way measurement: arm a (each CLI's documented steps), arm b (arms/b.sh),
# arm c (cao plugin add). Usage: BENCH_PKG=<checkout>/agent-plugin/cao bash bench.sh
set -u
BENCH=$(cd "$(dirname "$0")" && pwd)
PKG=${BENCH_PKG:?set BENCH_PKG to agent-plugin/cao from a CAO checkout}
PKG=$(cd "$PKG" && pwd)
RUNS=$BENCH/runs
REAL_HOME=$HOME
REAL_UV_CACHE=$(uv cache dir)
REAL_UV_PYTHON=$(uv python dir)
CHANGED=cao-worker-protocols
REPS=${BENCH_UV_REPS:-3}
. "$BENCH/arms/lib.sh"

rm -rf "$RUNS"; mkdir -p "$RUNS"
OUT=$BENCH/results.jsonl; : >"$OUT"
UVOUT=$RUNS/uv-install.jsonl; : >"$UVOUT"
FP_BEFORE=$(real_fingerprint)

# Package identity.
PKG_HEAD=$(git -C "$PKG" rev-parse HEAD 2>/dev/null || echo unknown)
PKG_TREE=$(cd "$PKG" && git rev-parse HEAD:./ 2>/dev/null || echo unknown)
PKG_DIRTY=$(git -C "$PKG" status --porcelain . 2>/dev/null | wc -l | tr -d ' ')

# Update-leg package: one skill's body changed.
PKG2=$RUNS/pkg-v2/cao
mkdir -p "$RUNS/pkg-v2"; cp -R "$PKG" "$PKG2"
printf '\n<!-- bench: update leg -->\n' >>"$PKG2/skills/$CHANGED/SKILL.md"

# Timer overhead: an empty one-command step.
set_env "$RUNS/overhead"; assert_env
OH=""; for i in 1 2 3 4 5; do OH="$OH $(echo ':' | run_lines /dev/null | cut -d' ' -f1)"; done

# CAO install timing (not counted in legs). Cold = fresh UV_CACHE_DIR; warm = the shared uv cache.
for mode in prime cold cold cold warm warm warm; do
  d=$RUNS/uvinstall-$mode-$RANDOM; set_env "$d"; assert_env
  [ "$mode" = cold ] && export UV_CACHE_DIR=$d/uvcache
  t0=$(now_ms); uv tool install --quiet 'cli-agent-orchestrator[agui]==2.5.5' >"$d/log.txt" 2>&1; rc=$?; t1=$(now_ms)
  v=$("$UV_TOOL_BIN_DIR/cao" --version 2>/dev/null | awk '{print $NF}')
  [ "$mode" = prime ] || jq -nc --arg m "$mode" --argjson ms $((t1-t0)) --argjson rc $rc --arg v "$v" '{mode:$m,ms:$ms,rc:$rc,cao:$v}' >>"$UVOUT"
  rm -rf "$d/uvcache" "$d/uv"
done

LOADS=""
ORDER="a b c c b a b a c"
for leg in fresh update remove conflict; do
  load=$(sysctl -n vm.loadavg | awk '{print $2}'); LOADS="$LOADS $leg=$load"
  ra=0; rb=0; rc_=0
  for arm in $ORDER; do
    case $arm in a) ra=$((ra+1)); rep=$ra ;; b) rb=$((rb+1)); rep=$rb ;; c) rc_=$((rc_+1)); rep=$rc_ ;; esac
    d=$RUNS/$leg-$arm-$rep; set_env "$d"; assert_env
    log=$d/commands.log; : >"$log"
    # Pre-state (untimed).
    case $leg in
      update|remove) arm_lines "$arm" install "$PKG" "$CHANGED" | run_lines "$d/setup.log" >/dev/null ;;
      conflict) seed_conflict ;;
    esac
    case $leg in fresh|conflict) op=install; P=$PKG ;; update) op=update; P=$PKG2 ;; remove) op=remove; P=$PKG ;; esac
    snapshot >"$d/before.tsv"
    set -- $(arm_lines "$arm" "$op" "$P" "$CHANGED" | run_lines "$log"); ms=$1 ncmd=$2 nfail=$3
    snapshot >"$d/after.tsv"
    set -- $(diff_snap "$d/before.tsv" "$d/after.tsv"); fa=$1 fm=$2 fr=$3
    [ "$leg" = update ] && exp=$PKG2 || exp=$PKG
    cm=$(seat_match "$HOME/.claude/skills" "$exp" "$leg")
    kd=$(kiro_skill_dir "$arm"); km=$(seat_match "$kd" "$exp" "$leg")
    kmcp=$(kiro_mcp_state "$arm"); cmcp=$(claude_mcp_file_state)
    cml=$(claude_mcp_list_line "$d")
    jq -nc --arg leg "$leg" --arg arm "$arm" --argjson rep "$rep" --argjson ms "$ms" --argjson cmds "$ncmd" --argjson failed "$nfail" \
      --argjson added "$fa" --argjson modified "$fm" --argjson removed "$fr" --arg claude_match "$cm" --arg kiro_match "$km" \
      --arg kiro_skill_dir "${kd#$d/}" --arg kiro_mcp "$kmcp" --arg claude_mcp_config "$cmcp" --arg claude_mcp_list "$cml" --arg load1 "$load" \
      '{leg:$leg,arm:$arm,rep:$rep,ms:$ms,commands:$cmds,failed:$failed,added:$added,modified:$modified,removed:$removed,
        claude_match:$claude_match,kiro_match:$kiro_match,kiro_skill_dir:$kiro_skill_dir,kiro_mcp:$kiro_mcp,
        claude_mcp_config:$claude_mcp_config,claude_mcp_list:$claude_mcp_list,leg_load1:($load1|tonumber)}' >>"$OUT"
    echo "$leg $arm $rep ${ms}ms cmds=$ncmd failed=$nfail files=$fa/$fm/$fr claude=$cm kiro=$km" >&2
  done
done

export HOME=$REAL_HOME
FP_AFTER=$(real_fingerprint)
if [ "$FP_BEFORE" != "$FP_AFTER" ]; then
  printf 'REAL INSTALL CHANGED\n--- before\n%s\n--- after\n%s\n' "$FP_BEFORE" "$FP_AFTER" >"$BENCH/INTERFERENCE.txt"
  echo "ABORT: real install fingerprint changed, see INTERFERENCE.txt" >&2; exit 3
fi

# results.md
jq -rs --arg pkg_tree "$PKG_TREE" '
  def med: sort | .[(length-1)/2|floor];
  def span: (unique) as $u | if ($u|length)==1 then ($u[0]|tostring) else ($u|map(tostring)|join("–")) end;
  "| Leg | Arm | Median ms (min–max) | Commands | Failed | Files added/modified/removed | Claude Code matches | Kiro matches |",
  "|---|---|---|---|---|---|---|---|",
  ( ["fresh","update","remove","conflict"][] as $leg | ["a","b","c"][] as $arm
    | [ .[] | select(.leg==$leg and .arm==$arm) ] as $r
    | "| \($leg) | \($arm) | \($r|map(.ms)|med) (\($r|map(.ms)|min)–\($r|map(.ms)|max)) | \($r|map(.commands)|span) | \($r|map(.failed)|span) | \($r|map("\(.added)/\(.modified)/\(.removed)")|unique|join(", ")) | \($r|map(select(.claude_match=="match"))|length)/\($r|length) | \($r|map(select(.kiro_match=="match"))|length)/\($r|length) |" )
' "$OUT" >"$RUNS/table.md"

jq -rs '
  "| Leg | Arm | Claude Code MCP in config | Claude Code `claude mcp list` | Kiro MCP entry |",
  "|---|---|---|---|---|",
  ( ["fresh","update","remove","conflict"][] as $leg | ["a","b","c"][] as $arm
    | [ .[] | select(.leg==$leg and .arm==$arm) ] as $r
    | "| \($leg) | \($arm) | \($r|map(.claude_mcp_config)|unique|join(", ")) | \($r|map(.claude_mcp_list|if .=="" then "not listed" else . end)|unique|join("; ")) | \($r|map(.kiro_mcp)|unique|join(", ")) |" )
' "$OUT" >"$RUNS/mcp-table.md"

UVT=$(jq -rs '
  def med: sort | .[(length-1)/2|floor];
  ["cold","warm"][] as $m | [ .[] | select(.mode==$m) ] as $r
  | "- \($m): median \($r|map(.ms)|med) ms (\($r|map(.ms)|min)–\($r|map(.ms)|max)), exits \($r|map(.rc)|unique|map(tostring)|join(",")), installed cao \($r|map(.cao)|unique|join(","))"' "$UVOUT")

{
  echo "# Agent Plugins three-way measurement on CAO $(cao --version | awk '{print $NF}')"
  echo
  echo "Generated by bench.sh from results.jsonl. Package tree $PKG_TREE at $PKG_HEAD (dirty files under the package: $PKG_DIRTY)."
  echo
  cat "$RUNS/table.md"
  echo
  echo "- Each cell covers 3 runs in rotated order a b c c b a b a c. Commands and Failed are per run (a range if runs differed); files are counted under the temp HOME and CAO home, symlinks included, with every distinct per-run result listed."
  echo "- Matches: every package skill present in the seat's skill directory with an identical sha256 tree (SKILL.md and any other file). Remove leg: match means no package skill is left. Update leg: compared against the package with $CHANGED's body changed."
  echo "- Kiro, arms a and b: \$HOME/.kiro/skills. Kiro, arm c: the directory under the skill:// glob in the CAO-installed developer agent (CAO's skill store, symlinks followed). If that agent is hand-written and has no glob, Kiro counts as no match (remove: as no package skill left)."
  echo "- Claude Code, arm c: CAO delivers skills to Claude Code when it launches a session, not at install. No session was launched, so nothing is on disk under \$HOME/.claude/skills."
  echo "- Timer overhead of an empty one-command step: $(echo $OH | tr ' ' '\n' | sort -n | sed -n 3p) ms median (samples:$OH)."
  echo
  echo "## MCP entry per seat"
  echo
  cat "$RUNS/mcp-table.md"
  echo
  echo "Claude Code's column comes from \`claude mcp list\` under the temp HOME after the run, which spawns the server to check it; with no cao-server on the port it may show not connected. Kiro's \`mcp\` commands need a login, so its entry is read from \$HOME/.kiro/settings/mcp.json (arms a, b) or the CAO-installed agent file (arm c)."
  echo
  echo "## Installing CAO (not counted in legs)"
  echo
  echo "$UVT"
  echo "- cold: a fresh, empty UV_CACHE_DIR per run (downloads everything); warm: the machine's existing uv cache after one untimed priming install. Each run used a fresh UV_TOOL_DIR under runs/. Python came from the existing uv Python directory in both modes."
} >"$BENCH/results.md"

{
  echo "# Environment"
  echo
  echo "- Date (UTC): $(date -u +%FT%TZ)"
  echo "- OS: $(sw_vers -productName) $(sw_vers -productVersion) ($(sw_vers -buildVersion)), $(uname -m)"
  echo "- Chip: $(sysctl -n machdep.cpu.brand_string), $(sysctl -n hw.ncpu) cores, $(( $(sysctl -n hw.memsize) / 1073741824 )) GB"
  echo "- cao: $(cao --version)"
  echo "- claude: $(claude --version)"
  echo "- kiro-cli: $(kiro-cli --version)"
  echo "- uv: $(uv --version)"
  echo "- jq: $(jq --version)"
  echo "- bash: $(bash --version | head -1)"
  echo "- One-minute load average at the start of each leg:$LOADS"
  echo "- Package: $PKG"
  echo "- Package commit: $PKG_HEAD; git tree hash of the package directory: $PKG_TREE; files changed against the commit: $PKG_DIRTY"
  echo "- Isolation: every run set HOME, CAO_HOME_DIR, CLAUDE_CONFIG_DIR, XDG_CONFIG_HOME, XDG_DATA_HOME, XDG_STATE_HOME, XDG_CACHE_HOME, UV_TOOL_DIR, UV_TOOL_BIN_DIR and TMUX_TMPDIR under runs/, unset TMUX and TMUX_PANE, and set CAO_API_PORT=9, asserted before each step. UV_CACHE_DIR and UV_PYTHON_INSTALL_DIR stayed on the machine's own uv directories (cold CAO installs used a fresh cache)."
  echo "- Real install fingerprint (~/.claude/skills, ~/.kiro/agents, ~/.kiro/settings/mcp.json, ~/.claude.json mcpServers, CAO skills and agent-plugins, the installed cao tool excluding __pycache__) was identical before and after the run."
  echo "- Scripts:"
  echo '```'
  ( cd "$BENCH" && shasum -a 256 bench.sh arms/* )
  echo '```'
} >"$BENCH/env.md"

( cd "$BENCH" && shasum -a 256 bench.sh arms/* >SHA256SUMS )
echo "done: $BENCH/results.md" >&2
