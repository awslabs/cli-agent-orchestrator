#!/usr/bin/env bash
#
# Agent Plugins dog-food — the feature installing CAO's own `cao` package
# through CAO's own new agent-plugin pipeline, asserting each step and exiting
# non-zero on ANY drift. This script IS the shift-left test that
# tools/record-dogfood-demo.mjs gates the recording on: a broken pipeline
# cannot print the PASS marker, so it cannot produce a green GIF.
#
# Two modes (per the handoff's offline-by-default / live-behind-a-flag rule):
#
#   OFFLINE (default): steps 1-5 run with NO provider binary, network, or
#     secrets. This is what CI records. Step 5's OpenCode half asserts the
#     written config shape (cao-ops -> enabled:false) — it proves CAO's OWN
#     write, per docs/issues/573-agent-plugins/opencode-verification.md.
#
#   LIVE (CAO_DOGFOOD_LIVE=1, needs the `opencode` binary): adds the
#     OBSERVATIONAL step 5 proof §2a demands — `opencode mcp list` reports the
#     removed server as `disabled` (○) and a sentinel wrapper confirms NO
#     subprocess is spawned for it, with a positive control that DOES spawn so
#     "no spawn" is observed, not assumed. `opencode` is not on CI, so this is
#     gated; the README states which assertion runs where.
#
# Everything runs under a scratch HOME + CAO_HOME_DIR + CAO_AGENTS_DIR so the
# operator's real ~/.aws/opencode/opencode.json, real Kiro agents dir, and real
# CAO home are never read or written. The scratch path is anonymous (a mktemp
# dir), so the PLUGIN_ROOT deliberately shown in step 3 carries no real home
# path — see CONTRIBUTING.md § "Recording test fixtures safely" (incident #436).
#
# Usage:
#   ./examples/integrations/agent-plugins/agent-plugins-dogfood/run.sh                 # offline
#   CAO_DOGFOOD_LIVE=1 ./examples/integrations/agent-plugins/agent-plugins-dogfood/run.sh  # + live OpenCode

set -uo pipefail

MARK="[agent-plugins-dogfood]"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
LIVE_MODE="${CAO_DOGFOOD_LIVE:-0}"

# THIS branch's code, not the installed cao (which predates the feature).
CAO=(uv run --project "$REPO_ROOT" cao)
# Plain Python for the JSON assertions (no CAO import). Through uv, like CAO above, so
# the job does not depend on a python3 on PATH. CAO_DOGFOOD_PYTHON overrides it.
if [ -n "${CAO_DOGFOOD_PYTHON:-}" ]; then
  PY=("$CAO_DOGFOOD_PYTHON")
else
  PY=(uv run --project "$REPO_ROOT" python)
fi

# ── isolation ───────────────────────────────────────────────────────────────
SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/cao-dogfood.XXXXXX")"
# Canonicalize to the physical path (macOS /tmp -> /private/tmp) so the paths we
# print match what CAO writes after its own Path.resolve(), keeping the display
# consistent and the `rel()` collapse exact.
SCRATCH="$(cd "$SCRATCH" && pwd -P)"
export HOME="$SCRATCH/home"              # COPILOT_AGENTS_DIR + OpenCode config derive from here
export CAO_HOME_DIR="$SCRATCH/cao-home"  # relocates the whole CAO tree (skills, plugins, store, db)
export CAO_AGENTS_DIR="$SCRATCH/kiro-agents"  # KIRO_AGENTS_DIR reads this env var
# Requirement 16.5's ship gate. The management surface is default-off and refuses
# to execute without this — the CLI group errors out and the HTTP routes 404 —
# because hiding a verb from `cao --help` was never an execution gate. A recorder
# that drives the surface must open the gate explicitly, which also makes the GIF
# an honest demonstration of how an operator reaches it before it graduates (#1244).
export CAO_AGENT_PLUGINS_ENABLED=1
KIRO_JSON="$CAO_AGENTS_DIR/dogfood-agent.json"
OPTIN_JSON="$CAO_AGENTS_DIR/dogfood-optin.json"
OPENCODE_JSON="$HOME/.aws/opencode/opencode.json"
CAP="$SCRATCH/capture"
mkdir -p "$HOME" "$CAO_HOME_DIR" "$CAO_AGENTS_DIR" "$CAP"

cleanup() {
    local code=$?
    rm -rf "$SCRATCH" >/dev/null 2>&1 || true
    exit "${code}"
}
trap cleanup EXIT INT TERM

# ── output helpers ───────────────────────────────────────────────────────────
# The recorder renders THIS script's stdout. Raw `cao` output goes to capture
# files (it carries a benign "no such table: terminals" warning without a DB,
# and `ls -l` would leak the OS username in its owner column — #436's class of
# leak). Only curated, identity-free lines are echoed for the GIF.
hdr()  { echo "$*"; }
ok()   { echo "    $*"; }
pass() { echo "    PASS: $*"; }
fail() { echo "$MARK FAIL: $*" >&2; exit 1; }
# Collapse the scratch/home prefix to a short token so long paths stay readable
# AND provably synthetic in the GIF.
rel()  { printf '%s' "${1/$CAO_HOME_DIR/\$CAO_HOME}"; }

hdr "=== CAO Agent Plugins — dog-food $([ "$LIVE_MODE" = 1 ] && echo '(live)' || echo '(offline)') ==="
hdr "Note: the 'cao plugin' surface is gated off by default (maintainer gate M1):"
hdr "      absent from 'cao --help', and it refuses to run without"
hdr "      CAO_AGENT_PLUGINS_ENABLED=1, which this run exports."
hdr "Isolated scratch (no real home, no secrets): $SCRATCH"

# ── step 1: validate ─────────────────────────────────────────────────────────
hdr ""
hdr "[1] cao plugin validate ./agent-plugin/cao"
"${CAO[@]}" plugin validate "$REPO_ROOT/agent-plugin/cao" --json >"$CAP/validate.json" 2>"$CAP/validate.err" \
    || fail "validate exited non-zero"
"${PY[@]}" - "$CAP/validate.json" <<'PY' >"$CAP/validate.summary" 2>&1 || fail "validate assertions failed (see below)$(cat "$CAP/validate.summary" 2>/dev/null)"
import json, sys
r = json.load(open(sys.argv[1]))
want = {"cao-agent-routing", "cao-session-management", "cao-supervisor-protocols", "cao-worker-protocols"}
got = {s["name"] for s in r.get("skills", [])}
assert r.get("loadable") is True, f"loadable != true: {r.get('loadable')!r}"
assert r.get("mcp_present") is True, f"mcp_present != true: {r.get('mcp_present')!r}"
assert want <= got, f"missing skills: {sorted(want - got)}"
srv = {s["name"] for s in r.get("mcp_servers", [])}
assert "cao-ops" in srv, f"cao-ops not in mcp_servers: {sorted(srv)}"
print(",".join(sorted(got)))
PY
ok "loadable=true   mcp_present=true"
ok "skills: $(cat "$CAP/validate.summary")"
pass "manifest loadable, 4 shipped skills named, MCP server 'cao-ops' present"

# ── step 2: add (skills projected as symlinks into the plugin store) ─────────
hdr ""
hdr "[2] cao plugin add ./agent-plugin/cao"
"${CAO[@]}" plugin add "$REPO_ROOT/agent-plugin/cao" >"$CAP/add.out" 2>"$CAP/add.err" \
    || fail "plugin add exited non-zero"
grep -q "installed" "$CAP/add.out" || fail "add did not report an install"
ok "$(grep -m1 'installed' "$CAP/add.out")"
ok "skills projected into the skill store as symlinks -> the plugin store:"
store_ok=1
for skill in cao-agent-routing cao-session-management cao-supervisor-protocols cao-worker-protocols; do
    link="$CAO_HOME_DIR/skills/$skill"
    [ -L "$link" ] || { store_ok=0; break; }
    target="$(readlink "$link")"
    case "$target" in
        */agent-plugins/cao/skills/"$skill") : ;;   # resolves into the plugin store
        *) store_ok=0; break ;;
    esac
done
[ "$store_ok" = 1 ] || fail "a projected skill is not a symlink into the plugin store"
# readlink (NOT `ls -l`) so no OS-username owner column reaches the GIF.
ok "cao-session-management -> $(rel "$(readlink "$CAO_HOME_DIR/skills/cao-session-management")")"
pass "all 4 skills are symlinks whose target resolves into …/agent-plugins/cao/skills/"

# ── synthetic profile: minimal, no real content, plugin-derived MCP only ─────
cat >"$SCRATCH/dogfood-agent.md" <<'MD'
---
name: dogfood-agent
description: Synthetic profile for the agent-plugins dog-food recording.
role: developer
---
Synthetic agent used only to prove plugin MCP + skill delivery end to end.
MD

# ── step 3: install for Kiro — the R1 fix, end to end ────────────────────────
hdr ""
hdr "[3] cao install dogfood-agent --provider kiro_cli    (R1 fix, end to end)"
"${CAO[@]}" install "$SCRATCH/dogfood-agent.md" --provider kiro_cli >"$CAP/inst-kiro.out" 2>"$CAP/inst-kiro.err" \
    || fail "kiro install exited non-zero"
[ -f "$KIRO_JSON" ] || fail "kiro agent JSON not written: $KIRO_JSON"
PLUGIN_ROOT="$("${PY[@]}" - "$KIRO_JSON" <<'PY' 2>"$CAP/kiro.err" || true
import json, sys
d = json.load(open(sys.argv[1]))
res = d.get("resources", [])
assert any(str(r).startswith("skill://") for r in res), "no skill:// glob in resources"
mcp = d.get("mcpServers", {})
assert "cao-ops" in mcp, "cao-ops not delivered into the agent profile"
env = mcp["cao-ops"].get("env", {})
root = env.get("PLUGIN_ROOT"); data = env.get("PLUGIN_DATA")
assert root and root.startswith("/"), f"PLUGIN_ROOT not an absolute path: {root!r}"
assert data and data.startswith("/"), f"PLUGIN_DATA not an absolute path: {data!r}"
assert root.rstrip("/").endswith("/agent-plugins/cao"), f"PLUGIN_ROOT not in plugin store: {root!r}"
# The x-cao-pre-expanded marker is CAO-internal and must never reach a provider file.
assert "x-cao-pre-expanded" not in json.dumps(d), "x-cao-pre-expanded marker leaked into provider config"
# R1 / AC7, FAIL-CLOSED: delivery is not authorisation. This profile declares no
# allowedTools, so it never named `cao-ops` — the server must be CONFIGURED (the
# mcpServers assertions above) and NOT granted. The exact field is asserted here,
# where the JSON is already parsed; a whole-file grep below catches the token
# leaking anywhere else.
allowed = d.get("allowedTools", [])
assert "@cao-ops" not in allowed, f"@cao-ops auto-granted to a profile that never named it: {allowed!r}"
print(root)
PY
)"
[ -n "$PLUGIN_ROOT" ] || fail "kiro R1 assertions failed: $(cat "$CAP/kiro.err" 2>/dev/null)"
# Inverted deliberately (was: `|| fail "@cao-ops not granted"`). The auto-grant was
# the G0 defect: a `cao plugin add` silently widened every managed agent's
# allowlist, including roles whose defaults exist to DENY. Reinstating it must
# fail the recording, so this asserts the token is nowhere in the emitted file.
! grep -q '"@cao-ops"' "$KIRO_JSON" \
    || fail "@cao-ops appears in the emitted agent JSON for a profile that never named it (G0 auto-grant regression)"
KIRO_ALLOWED="$("${PY[@]}" -c 'import json,sys;print(json.dumps(json.load(open(sys.argv[1])).get("allowedTools")))' "$KIRO_JSON")"
ok "resources: skill:// globs present"
ok "mcpServers.cao-ops.env.PLUGIN_ROOT = $PLUGIN_ROOT"
ok "PLUGIN_DATA present; the server is DELIVERED (configured, reachable by name)"
ok "allowedTools = $KIRO_ALLOWED"
ok "  -> @cao-ops NOT granted: the profile never named it, so it is fail-closed"
ok "x-cao-pre-expanded marker: absent (stripped before write)"
pass "cao-ops delivered with expanded PLUGIN_ROOT/PLUGIN_DATA and NOT auto-granted; no marker leak"

# ── step 3b: the escape hatch — a profile that NAMES the server ──────────────
# Without this leg the recording would prove only half of R1: that an unnamed
# profile is not widened. The rule is not "plugin servers are never granted", it
# is "the operator's allowlist decides", so the opt-in must be demonstrated too.
cat >"$SCRATCH/dogfood-optin.md" <<'MD'
---
name: dogfood-optin
description: Synthetic profile that OPTS IN to the plugin MCP server by naming it.
role: developer
allowedTools:
  - "@builtin"
  - fs_read
  - "@cao-ops"
  - "@cao-ops-mcp-server"
---
Synthetic agent proving the fail-closed rule's escape hatch: naming @cao-ops in
allowedTools is how an operator authorises a plugin-provided MCP server. The
second entry is the grant the operations server's own gate asks a CAO terminal
for (#1062): it reads the fixed selector, not the key the server is declared under.
MD
hdr ""
hdr "[3b] cao install dogfood-optin --provider kiro_cli    (escape hatch: opt in by naming it)"
"${CAO[@]}" install "$SCRATCH/dogfood-optin.md" --provider kiro_cli \
    >"$CAP/inst-optin.out" 2>"$CAP/inst-optin.err" || fail "optin kiro install exited non-zero"
[ -f "$OPTIN_JSON" ] || fail "optin agent JSON not written: $OPTIN_JSON"
"${PY[@]}" - "$OPTIN_JSON" <<'PY' 2>"$CAP/optin.err" || fail "escape-hatch assertions failed: $(cat "$CAP/optin.err" 2>/dev/null)"
import json, sys
d = json.load(open(sys.argv[1]))
mcp = d.get("mcpServers", {})
assert "cao-ops" in mcp, "cao-ops not delivered into the opt-in profile"
allowed = d.get("allowedTools", [])
assert "@cao-ops" in allowed, f"@cao-ops NOT granted to a profile that named it: {allowed!r}"
# #1062: inside a CAO terminal the operations server gates every tool on the fixed
# selector @cao-ops-mcp-server, whatever key the server is declared under. The
# operator's entry must survive into the emitted list, because launch records the
# same resolved list and the gate reads that record.
assert "@cao-ops-mcp-server" in allowed, f"the operations gate's grant was dropped: {allowed!r}"
assert "x-cao-pre-expanded" not in json.dumps(d), "x-cao-pre-expanded marker leaked into provider config"
PY
OPTIN_ALLOWED="$("${PY[@]}" -c 'import json,sys;print(json.dumps(json.load(open(sys.argv[1])).get("allowedTools")))' "$OPTIN_JSON")"
ok "profile frontmatter declared: allowedTools: [\"@builtin\", fs_read, \"@cao-ops\", \"@cao-ops-mcp-server\"]"
ok "allowedTools = $OPTIN_ALLOWED"
ok "  -> @cao-ops GRANTED: the operator named it, so the grant honours that"
ok "  -> @cao-ops-mcp-server kept: the grant the operations gate reads in a CAO terminal"
pass "the escape hatch works: naming the server is how an operator opts in"

# ── step 4: install for OpenCode + Finding 2 (isolated) ──────────────────────
hdr ""
hdr "[4] cao install dogfood-agent --provider opencode_cli"
"${CAO[@]}" install "$SCRATCH/dogfood-agent.md" --provider opencode_cli >"$CAP/inst-oc.out" 2>"$CAP/inst-oc.err" \
    || fail "opencode install exited non-zero"
[ -f "$OPENCODE_JSON" ] || fail "opencode.json not written: $OPENCODE_JSON"
"${PY[@]}" - "$OPENCODE_JSON" <<'PY' 2>"$CAP/oc.err" || fail "opencode enabled:true assertion failed: $(cat "$CAP/oc.err" 2>/dev/null)"
import json, sys
d = json.load(open(sys.argv[1]))
e = d["mcp"]["cao-ops"]["enabled"]
assert e is True, f'enabled must be a JSON boolean true, got {e!r} ({type(e).__name__})'
PY
ok "opencode.json  mcp.cao-ops.enabled = true   (real JSON boolean)"

# Finding 2 (the more serious defect) in a SEPARATE HOME so the collision demo
# cannot corrupt the main config that step 5 removes from. Same installed
# plugin (CAO_HOME_DIR unchanged); only OpenCode's config location moves.
OC2_HOME="$SCRATCH/oc-collision-home"
mkdir -p "$OC2_HOME/.aws/opencode"
"${PY[@]}" - "$OC2_HOME/.aws/opencode/opencode.json" <<'PY'
import json, sys
json.dump({"$schema": "https://opencode.ai/config.json",
           "mcp": {"cao-ops": {"type": "local",
                               "command": ["/usr/local/bin/user-own-cao-ops"],
                               "enabled": True}}},
          open(sys.argv[1], "w"), indent=2)
PY
HOME="$OC2_HOME" "${CAO[@]}" install "$SCRATCH/dogfood-agent.md" --provider opencode_cli \
    >"$CAP/inst-oc2.out" 2>"$CAP/inst-oc2.err" || fail "opencode collision reinstall exited non-zero"
grep -q "was not written to opencode.json" "$CAP/inst-oc2.err" \
    || fail "Finding 2 collision was not reported"
"${PY[@]}" - "$OC2_HOME/.aws/opencode/opencode.json" <<'PY' 2>"$CAP/oc2.err" || fail "Finding 2: user entry NOT preserved: $(cat "$CAP/oc2.err" 2>/dev/null)"
import json, sys
d = json.load(open(sys.argv[1]))
cmd = d["mcp"]["cao-ops"]["command"]
assert cmd == ["/usr/local/bin/user-own-cao-ops"], f"user command overwritten: {cmd!r}"
PY
ok "Finding 2 (isolated): install over a user's own 'cao-ops' entry ->"
ok "  user entry PRESERVED; finding emitted:"
ok "  \"…was not written to opencode.json … would destroy user configuration\""
pass "enabled:true written; a user's hand-written config is never clobbered"

# ── step 5: remove — cross-provider, per §2a ─────────────────────────────────
hdr ""
hdr "[5] cao plugin remove cao    (cross-provider removal, per handoff §2a)"
"${CAO[@]}" plugin remove cao --yes >"$CAP/remove.out" 2>"$CAP/remove.err" \
    || fail "plugin remove exited non-zero"

# Kiro / Copilot: wholesale rewrite -> the server is ABSENT.
#
# The `@cao-ops` half of this assertion changed meaning under R1 and is split in
# two accordingly. It used to read "the grant was withdrawn", which only made
# sense while the install had auto-granted it; for the unnamed profile no grant
# was ever written, so that wording asserted a withdrawal that never happened and
# would have passed vacuously forever. What is worth pinning now is that removal
# does not somehow ADD the token — and, on the opt-in profile, that removal does
# NOT delete the operator's own declaration, because CAO did not write it.
"${PY[@]}" - "$KIRO_JSON" <<'PY' 2>"$CAP/kiro5.err" || fail "Kiro removal assertion failed: $(cat "$CAP/kiro5.err" 2>/dev/null)"
import json, sys
d = json.load(open(sys.argv[1]))
assert "cao-ops" not in d.get("mcpServers", {}), "cao-ops still present in Kiro config after removal"
allowed = d.get("allowedTools", [])
assert "@cao-ops" not in allowed, f"@cao-ops present after removal on a profile that never named it: {allowed!r}"
PY
ok "Kiro:     cao-ops ABSENT from the rewritten agent JSON; @cao-ops still not granted"

# The opt-in profile: the server is withdrawn, the operator's declaration is not.
"${PY[@]}" - "$OPTIN_JSON" <<'PY' 2>"$CAP/optin5.err" || fail "opt-in removal assertion failed: $(cat "$CAP/optin5.err" 2>/dev/null)"
import json, sys
d = json.load(open(sys.argv[1]))
assert "cao-ops" not in d.get("mcpServers", {}), "cao-ops still present in the opt-in Kiro config after removal"
allowed = d.get("allowedTools", [])
assert "@cao-ops" in allowed, (
    f"removal deleted the operator's own allowedTools entry: {allowed!r}"
)
assert "@cao-ops-mcp-server" in allowed, (
    f"removal deleted the operator's own operations-gate grant: {allowed!r}"
)
PY
ok "Kiro (opt-in): cao-ops ABSENT; the operator's own \"@cao-ops\" entry PRESERVED"
ok "               (CAO withdraws what it configured, never what the operator wrote)"

# OpenCode: no delete exists, so removal sets enabled:false (offline substitute
# — proves CAO's own write; the live step below proves the behaviour it buys).
"${PY[@]}" - "$OPENCODE_JSON" <<'PY' 2>"$CAP/oc5.err" || fail "OpenCode removal assertion failed: $(cat "$CAP/oc5.err" 2>/dev/null)"
import json, sys
d = json.load(open(sys.argv[1]))
e = d["mcp"]["cao-ops"]["enabled"]
assert e is False, f"cao-ops must be disabled (JSON false) after removal, got {e!r} ({type(e).__name__})"
PY
ok "OpenCode: cao-ops enabled:false  (offline substitute — proves CAO's write)"

# ── step 5 (LIVE): observational no-spawn proof, per §2a + findings file ─────
if [ "$LIVE_MODE" = 1 ]; then
    if ! command -v opencode >/dev/null 2>&1; then
        fail "CAO_DOGFOOD_LIVE=1 but the 'opencode' binary is not on PATH"
    fi
    PROBE="$SCRATCH/oc-probe"
    mkdir -p "$PROBE/home" "$PROBE/xdg/config/opencode" "$PROBE/xdg/data" \
             "$PROBE/xdg/state" "$PROBE/xdg/cache" "$PROBE/sentinels"
    for kind in disabled enabled; do
        cat >"$PROBE/wrap_$kind.sh" <<EOF
#!/usr/bin/env bash
echo "spawn $kind pid=\$\$" >> "$PROBE/sentinels/$kind.spawned"
exit 0
EOF
        chmod +x "$PROBE/wrap_$kind.sh"
    done
    # Mirror CAO's post-removal shape (cao-ops enabled:false) but point the
    # command at a sentinel wrapper so "no spawn" is OBSERVED, plus a positive
    # control (enabled:true) that MUST spawn so the harness is proven able to see one.
    cat >"$PROBE/xdg/config/opencode/opencode.json" <<EOF
{
  "\$schema": "https://opencode.ai/config.json",
  "mcp": {
    "cao-ops":          { "type": "local", "command": ["$PROBE/wrap_disabled.sh", "cao-ops"], "enabled": false },
    "positive-control": { "type": "local", "command": ["$PROBE/wrap_enabled.sh", "pc"], "enabled": true }
  }
}
EOF
    # Inline env additions (not `env -i`) — matches the verified isolation recipe
    # in docs/issues/573-agent-plugins/opencode-verification.md. `--pure` disables external plugins.
    HOME="$PROBE/home" OPENCODE_TEST_HOME="$PROBE/home" \
        XDG_CONFIG_HOME="$PROBE/xdg/config" XDG_DATA_HOME="$PROBE/xdg/data" \
        XDG_STATE_HOME="$PROBE/xdg/state" XDG_CACHE_HOME="$PROBE/xdg/cache" \
        OPENCODE_DISABLE_PROJECT_CONFIG=1 OPENCODE_DISABLE_AUTOUPDATE=1 OPENCODE_DISABLE_MODELS_FETCH=1 \
        opencode mcp list --pure --print-logs --log-level INFO >"$CAP/mcp-list.out" 2>&1 || true
    # cao-ops reported disabled (○), and NO sentinel written for it.
    grep -Eq 'cao-ops.*disabled' "$CAP/mcp-list.out" || fail "opencode mcp list did not report cao-ops as disabled"
    [ ! -f "$PROBE/sentinels/disabled.spawned" ] || fail "disabled cao-ops WAS spawned — enabled:false did not stop it"
    [ -f "$PROBE/sentinels/enabled.spawned" ] || fail "positive control did NOT spawn — the harness cannot observe a spawn"
    ok "LIVE: opencode mcp list -> cao-ops shows '○ disabled'"
    ok "LIVE: no subprocess spawned for cao-ops (sentinel absent)"
    ok "LIVE: positive control DID spawn (harness proven to observe spawns)"
    pass "removal is ABSENT on Kiro/Copilot, DISABLED + observed no-spawn on OpenCode"
else
    ok "LIVE observational proof (opencode mcp list -> '○ disabled' + sentinel no-spawn):"
    ok "  skipped offline; runs under CAO_DOGFOOD_LIVE=1. See README + the report."
    pass "removal is ABSENT on Kiro/Copilot, DISABLED on OpenCode (config-shape substitute)"
fi

# ── step 6: every other package CAO ships (#1154) ────────────────────────────
# Steps 1-5 exercise `cao` in depth. This step runs validate, add and remove over
# every OTHER package in scripts/build_agent_plugin.py's PACKAGES, so a package
# added there is dog-fooded without editing this script. The allowlist is the
# authority for which skills must load: reading the names back from the package
# tree would only prove the tree agrees with itself. Output is one line per
# package, because the recorder renders only the last 60 lines.
hdr ""
hdr "[6] validate, add, remove: every other package in PACKAGES"
uv run --project "$REPO_ROOT" python - "$REPO_ROOT/scripts/build_agent_plugin.py" \
    >"$CAP/packages.txt" 2>"$CAP/packages.err" <<'PY' || fail "could not read PACKAGES: $(cat "$CAP/packages.err")"
import importlib.util, sys
spec = importlib.util.spec_from_file_location("build_agent_plugin", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod  # dataclasses resolve their module through sys.modules
spec.loader.exec_module(mod)
for package in mod.PACKAGES:
    if package.name != "cao":
        print(package.name, ",".join(package.skills))
PY
[ -s "$CAP/packages.txt" ] || fail "PACKAGES lists no package besides cao"
while read -r pkg skills; do
    dir="$REPO_ROOT/agent-plugin/$pkg"
    "${CAO[@]}" </dev/null plugin validate "$dir" --json >"$CAP/v-$pkg.json" 2>"$CAP/v-$pkg.err" \
        || fail "$pkg: validate exited non-zero"
    "${PY[@]}" - "$CAP/v-$pkg.json" "$pkg" "$skills" <<'PY' 2>"$CAP/v-$pkg.chk" || fail "$pkg: validate assertions failed: $(cat "$CAP/v-$pkg.chk")"
import json, sys
r, name, want = json.load(open(sys.argv[1])), sys.argv[2], set(sys.argv[3].split(","))
assert r.get("loadable") is True, f"loadable != true: {r.get('loadable')!r}"
assert r.get("name") == name, f"manifest name is {r.get('name')!r}"
got = {s["name"] for s in r.get("skills", [])}
assert got == want, f"skills {sorted(got)} != allowlist {sorted(want)}"
assert r.get("findings") == [], f"findings: {[f['code'] for f in r['findings']]}"
PY
    "${CAO[@]}" </dev/null plugin add "$dir" >"$CAP/a-$pkg.out" 2>"$CAP/a-$pkg.err" || fail "$pkg: plugin add exited non-zero"
    for skill in ${skills//,/ }; do
        link="$CAO_HOME_DIR/skills/$skill"
        [ -L "$link" ] || fail "$pkg: $skill was not projected as a symlink"
        case "$(readlink "$link")" in
            */agent-plugins/"$pkg"/skills/"$skill") : ;;
            *) fail "$pkg: $skill does not resolve into the plugin store" ;;
        esac
    done
    "${CAO[@]}" </dev/null plugin remove "$pkg" --yes >"$CAP/r-$pkg.out" 2>"$CAP/r-$pkg.err" || fail "$pkg: plugin remove exited non-zero"
    for skill in ${skills//,/ }; do
        [ ! -e "$CAO_HOME_DIR/skills/$skill" ] && [ ! -L "$CAO_HOME_DIR/skills/$skill" ] \
            || fail "$pkg: $skill is still projected after removal"
    done
    ok "$pkg: loadable, no findings, skills = allowlist (${skills//,/, }); added, then removed"
done <"$CAP/packages.txt"
pass "every package in PACKAGES validates clean, installs and removes"

hdr ""
hdr "$MARK PASS: dog-food pipeline asserted end to end (validate, add, install x3, remove; every package)."
exit 0
