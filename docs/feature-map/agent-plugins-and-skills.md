# Agent plugins and skills

CAO delivers reusable instructions to agents as **skills** (`SKILL.md` folders) and
bundles portable skills and MCP servers as **agent plugins** conforming to Agent Plugins
1.0.0 and 1.1.0. Do not confuse agent plugins with CAO's
[event plugins](../plugins.md), which run inside `cao-server` and react to lifecycle
events.

Code citations in this entry were checked against commit `a463d90a`.

## What exists

- **Skills store and resolution** (`src/cli_agent_orchestrator/utils/skills.py`):
  - Global store: `SKILLS_DIR` (`$CAO_HOME_DIR/skills`, default
    `~/.aws/cli-agent-orchestrator/skills`; `constants.py:483`).
  - Extra directories: `skills.extra_dirs` in `settings.json`, scanned one level deep
    after `SKILLS_DIR` (`_skill_search_dirs`, `utils/skills.py:75-87`). First valid
    match wins across `list_skills` (`utils/skills.py:134-163`) and `_resolve_skill`.
  - Validation checks that the folder exists and contains `SKILL.md` with non-empty
    `name` and `description` frontmatter (`models/skill.py:6-19`) matching the folder
    name (`validate_skill_folder()` / `_load_skill_folder()`, `utils/skills.py:55-72`,
    `213-216`), and separately rejects empty names or `/`, `\`, `..`
    (`validate_skill_name()`, `utils/skills.py:28-37`, called in
    `cli/commands/skills.py:134`, `272`).
  - `cao init` (and `cao-server` startup) seeds built-in skills via
    `seed_default_skills()` (`cli/commands/init.py:177-209`).
- **Prompt baking and delivery** (`src/cli_agent_orchestrator/utils/skill_injection.py`):
  - `build_skill_catalog()` (`utils/skills.py:166`) formats the lazy-loaded catalog
    instructing agents to call `mcp__cao-mcp-server__load_skill`.
  - `refresh_all_cao_managed_agents()` (`utils/skill_injection.py:112`) rewrites
    installed Copilot `.agent.md` files (`COPILOT_AGENTS_DIR`, `constants.py:529`) that
    have a matching context file in `AGENT_CONTEXT_DIR`. Kiro CLI and OpenCode read
    `SKILLS_DIR` directly from disk (`agent_plugins/projection.py:1-31`).
- **Agent plugins** (`src/cli_agent_orchestrator/agent_plugins/`):
  - `store.py`: `InstalledPluginStore` manages `AGENT_PLUGINS_DIR` (`agent-plugins/`,
    `constants.py:493`), install records in `agent-plugins/.state/<name>.json`, and
    persistent `AGENT_PLUGIN_DATA_DIR` (`agent-plugin-data/`, `constants.py:499`).
  - `installer.py`: `install()` (`installer.py:99`), `uninstall()` (`installer.py:222`),
    `affected_sessions()` (`installer.py:278`), and `_refresh_agent_artifacts()`
    (`installer.py:468`). Uses `_lifecycle()` (`installer.py:83`) to serialize
    lifecycle operations via `.lifecycle.lock`.
  - `projection.py`: Projects valid plugin skills into `SKILLS_DIR/<skill-name>`
    (symlink mode by default, copy mode fallback with `.cao-projection.json` marker,
    `projection.py:73`). Collision winners are decided deterministically: pre-existing
    built-in or user-added skills win over plugins; between plugins, the
    lexicographically smallest manifest name wins (`_elect_winners`,
    `projection.py:484`).
  - `gate.py`: `CAO_AGENT_PLUGINS_ENABLED` (`gate.py:33`, truthy values `1`, `true`,
    `yes`) gates the `cao plugin` CLI group and the four `/plugins` HTTP routes.
- **CLI commands**:
  - `src/cli_agent_orchestrator/cli/commands/skills.py`: `cao skills list`,
    `cao skills add <folder_path> [--force]`, `cao skills remove <name>`.
  - `src/cli_agent_orchestrator/cli/commands/agent_plugin.py`: `cao plugin add`,
    `cao plugin list`, `cao plugin validate`, `cao plugin remove` (registered with
    `hidden=True` in `cli/main.py:75-81` and `cli/commands/agent_plugin.py:141`).
- **Depth:** [Skills](../skills.md) and [Agent Plugins](../agent-plugins.md).

## How a user reaches it

- **Skills CLI** (no server required):
  - `cao skills list`
  - `cao skills add <folder_path> [--force]`
  - `cao skills remove <name>` (acts immediately, no confirmation prompt)
- **Agent Plugins CLI** (hidden from `cao --help`; requires `CAO_AGENT_PLUGINS_ENABLED=1`):
  - `cao plugin validate <path> [--json]`
  - `cao plugin add <source> [--ref REF] [--subdir SUBDIR] [--force] [--dry-run] [--json]`
  - `cao plugin list [--json]`
  - `cao plugin remove <name> [--purge-data] [--yes]`
- **HTTP API** (also gated on `CAO_AGENT_PLUGINS_ENABLED`; returns 404 when off;
  `api/main.py:4864-4866`):
  - `GET /plugins` (`api/main.py:4917`)
  - `POST /plugins` (`api/main.py:4964`)
  - `POST /plugins/validate` (`api/main.py:5011`)
  - `DELETE /plugins/{name}` (`api/main.py:5042`)

## How to drive it

CAO does not run on native Windows (it requires POSIX `fcntl`/`termios` and `tmux`).
This walkthrough ran in WSL2 Ubuntu against a scratch `HOME` and `CAO_HOME_DIR` on
commit `a463d90a` so the real user store is never modified. No `cao-server` or model
credentials are required for these file-based checks.

```bash
export SCRATCH="$(mktemp -d /tmp/cao-fm-verify.XXXXXX)"
export HOME="$SCRATCH/home"
export CAO_HOME_DIR="$SCRATCH/cao-home"
mkdir -p "$HOME" "$CAO_HOME_DIR"
```

### Skills lifecycle

```bash
cao skills --help
cao skills list

mkdir -p "$SCRATCH/src/demo-skill"
cat > "$SCRATCH/src/demo-skill/SKILL.md" <<'EOF'
---
name: demo-skill
description: Temporary demo skill for feature-map verification.
---

# Demo Skill
EOF

cao skills add "$SCRATCH/src/demo-skill"
cao skills list
cao skills add "$SCRATCH/src/demo-skill"           # expected failure without --force
cao skills add "$SCRATCH/src/demo-skill" --force
cao skills remove demo-skill
```

Recorded output (abbreviated):

```text
No skills found

Skill 'demo-skill' installed successfully

Name                             Description
----------------------------------------------------------------------------------------------------
demo-skill                       Temporary demo skill for feature-map verification.

Error: Skill 'demo-skill' already exists. Use --force to overwrite it.   # exit 1

Skill 'demo-skill' installed successfully

Skill 'demo-skill' removed successfully
```

### Agent plugin gate, projection, ownership refusal, and transfer

```bash
cao plugin list                                    # gate off: exit 1

export CAO_AGENT_PLUGINS_ENABLED=1
cao plugin --help

mkdir -p "$SCRATCH/src/demo-plugin/skills/plugin-skill"
cat > "$SCRATCH/src/demo-plugin/plugin.json" <<'EOF'
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "demo-plugin",
  "version": "1.0.0",
  "description": "Temporary demo plugin for feature-map verification."
}
EOF
cat > "$SCRATCH/src/demo-plugin/skills/plugin-skill/SKILL.md" <<'EOF'
---
name: plugin-skill
description: Skill provided by demo-plugin.
---

# Plugin Skill
EOF

cao plugin validate "$SCRATCH/src/demo-plugin"
cao plugin add "$SCRATCH/src/demo-plugin"
cao plugin list
cao skills remove plugin-skill                     # expected refusal: plugin-owned

mkdir -p "$SCRATCH/src/plugin-skill"
cat > "$SCRATCH/src/plugin-skill/SKILL.md" <<'EOF'
---
name: plugin-skill
description: User-owned override of plugin-skill.
---

# User Override
EOF

cao skills add "$SCRATCH/src/plugin-skill" --force # transfers ownership to user
cao plugin list
cao plugin remove demo-plugin --yes
cao skills list                                    # user-owned override survives
cao skills remove plugin-skill

rm -rf "$SCRATCH"
```

Recorded output (abbreviated):

```text
Error: The agent plugin surface is not released yet (pending graduation, #1393; the verb is decision M1, recorded by the issue author in #573). Set CAO_AGENT_PLUGINS_ENABLED=1 to enable it.   # exit 1

demo-plugin: loadable
  skills: plugin-skill

Warning: Installing an agent plugin runs untrusted code and content from that source: its skills become instructions injected into your agents' prompts. CAO implements no trust model, signing, or provenance verification for agent plugins — the Agent Plugins specification defers all three.
Agent plugin 'demo-plugin' installed (1 skill(s) projected)

Name                             Version      Skills
----------------------------------------------------------------------------------------------------
demo-plugin                      1.0.0        plugin-skill

Error: Skill 'plugin-skill' is provided by agent plugin 'demo-plugin', so it is not yours to remove. Nothing was changed. Run `cao plugin remove demo-plugin` to uninstall the plugin, or `cao skills add <folder> --force` to replace the skill with your own copy and take ownership of the name.   # exit 1

Skill 'plugin-skill' was provided by agent plugin 'demo-plugin'; it is now user-owned and will win future collisions.
Skill 'plugin-skill' installed successfully

Name                             Version      Skills
----------------------------------------------------------------------------------------------------
demo-plugin                      1.0.0        -
                                              not projected: plugin-skill

Agent plugin 'demo-plugin' removed

Name                             Description
----------------------------------------------------------------------------------------------------
plugin-skill                     User-owned override of plugin-skill.

Skill 'plugin-skill' removed successfully
```

**Unverified live checks:** HTTP `/plugins` routes against a running `cao-server`,
`affected_sessions()` prompting during live Kiro/OpenCode sessions, and copy-mode
fallback on a filesystem without symlink support were inspected in source and tests
rather than executed live here.

## What usually lies

- **Symptom:** `cao plugin` does not appear in `cao --help`, or its subcommands fail
  even though the code exists. **Cause:** the group is registered with `hidden=True`
  (`cli/main.py:75-81`, `cli/commands/agent_plugin.py:141`) and gated by
  `agent_plugins_surface_enabled()` (`cli/commands/agent_plugin.py:152`,
  `agent_plugins/gate.py:33-38`); the `/plugins` routes return 404 when off
  (`api/main.py:4864-4866`). **Fix:** export `CAO_AGENT_PLUGINS_ENABLED=1` (or `true` /
  `yes`) in the shell running the CLI or server to enable the `cao plugin` subcommands
  and `/plugins` HTTP routes. The `cao plugin` group still remains hidden from
  `cao --help` until graduation (#1393).
- **Symptom:** `cao plugin validate` fails with `manifest.schema_unsupported` on
  `plugin.json`. **Cause:** `_check_schema_declaration()`
  (`agent_plugins/validation.py:511-549`) matches `$schema` against the locally pinned
  identifiers via `rules_for_schema_id()` (`agent_plugins/validation.py:126-139`) with
  `PLUGIN_SCHEMA_FILENAME = "plugin.schema.json"` (`agent_plugins/validation.py:70`)
  and performs no network fetch. Any other value (for example ending in `plugin.json`
  instead of `plugin.schema.json`) fails as `FATAL` with `unsupported_version_hint()`
  (`agent_plugins/validation.py:142-145`). **Fix:** set `$schema` in `plugin.json` to
  `https://agent-plugins.org/schemas/1.0.0/plugin.schema.json` or
  `https://agent-plugins.org/schemas/1.1.0/plugin.schema.json`.
- **Symptom:** `cao skills add <folder>` fails with `Skill '<name>' already exists`.
  **Cause:** `_install_skill_folder()` refuses to overwrite any existing entry or
  symlink at `SKILLS_DIR/<name>` unless `--force` is passed
  (`cli/commands/skills.py:146-148`). **Fix:** pass `--force` if you intend to replace
  the installed skill (and take ownership if a plugin previously projected it).
- **Symptom:** `cao skills add <folder> --force` or `cao skills remove <name>` fails with
  `Cannot remove a skill with a mount in it`. **Cause:** `_require_no_mount()`
  (`cli/commands/skills.py`) found a mount point on or below the installed skill, and the
  removal would delete the mounted files. **Fix:** unmount the path in the message.
- **Symptom:** `cao skills remove <name>`, or `cao skills add <folder> --force` in a store
  that is its own mount, fails with `Cannot remove what another user owns in a sticky
  folder`. **Cause:** `_require_not_sticky()` (`cli/commands/skills.py`) found an entry
  that only its owner or the owner of the folder can remove. **Fix:** let the owner of the
  path in the message remove or replace the skill.
- **Symptom:** `cao skills remove <name>` refuses to delete a skill that appears in
  `cao skills list`. **Cause:** `projection_owner()` (`cli/commands/skills.py:288`,
  `agent_plugins/projection.py:188-254`) identifies a skill as plugin-owned through
  two routes: (1) a readable install record claim **plus** structural proof from
  `_is_managed_projection()` (`agent_plugins/projection.py:1037-1087` — a symlink
  resolving into `AGENT_PLUGINS_DIR`, a directory with a verified
  `.cao-projection.json` marker, or a directory byte-identical to the plugin's
  source), or (2) conclusive structural proof alone via `_structural_owner()`
  (`agent_plugins/projection.py:257-302`) when no readable record claims the name (a
  live symlink resolving into `AGENT_PLUGINS_DIR`, or a directory with a verified
  `.cao-projection.json` marker). A readable record claim alone does not qualify, and
  byte-identity adoption is not reachable without a record. **Fix:** run
  `cao plugin remove <owner>` to uninstall the plugin, or
  `cao skills add <folder> --force` to replace it with a user-owned copy.
- **Symptom:** adding a copy of a plugin's projected skill folder via `cao skills add`
  might be expected to carry over plugin ownership. **Cause:** `_copy_skill_folder()`
  explicitly ignores `.cao-projection.json` (`MARKER_FILENAME`) so the copied skill is
  unambiguously user-owned (`cli/commands/skills.py:72-80`,
  `agent_plugins/projection.py:73`). Replacing a plugin-projected skill with `--force`
  also releases the plugin's claim via `release_projection_claim()`
  (`cli/commands/skills.py:188`, `agent_plugins/projection.py:118`), so the user copy
  survives later `cao plugin remove` and rebuilds. **Fix:** check `cao plugin list` to
  confirm the released skill appears under `not projected:`.
- **Symptom:** `cao skills add <folder>` or `cao skills remove <name>` aborts with
  `Refusing to change the skill store: another plugin or skill operation is in progress.
  Nothing was changed; retry when it finishes.` **Cause:** `_lifecycle_guard()` waits up to
  `_LIFECYCLE_LOCK_TIMEOUT_SECONDS` (60 s) on `.lifecycle.lock` via
  `installer._lifecycle()` (`cli/commands/skills.py:31-69`,
  `agent_plugins/installer.py:83-96`). Note that `store.PluginBusyError` and
  `installer.PluginBusyError` are sibling classes (`agent_plugins/store.py:55`,
  `agent_plugins/installer.py:71`), so routing through `installer._lifecycle()` is
  required for the retry message. **Fix:** wait for the concurrent operation to
  finish and retry.
- **Symptom:** `cao skills add` / `remove` succeeds, or prints
  `Warning: failed to refresh installed agent prompts: ...`, yet an existing Copilot
  agent still has an old skill catalog. **Cause:** `_refresh_installed_agents()` is
  best-effort and never fails the skill mutation (`cli/commands/skills.py:234-242`).
  Plugin installs behave the same way inside `_refresh_agent_artifacts()`
  (`agent_plugins/installer.py:468`). **Fix:** inspect the warning and re-install or
  refresh the affected Copilot agent profile.
- **Symptom:** a built-in skill stays on old instructions after upgrading CAO and
  running `cao init`. **Cause:** `seed_default_skills()` skips any skill whose
  destination directory already exists (`cli/commands/init.py:177-189`). **Fix:** back
  up any local edits, then remove the unmodified copy (`cao skills remove <name>`) and
  run `cao init`, or replace it with `cao skills add <folder> --force`.
- **Symptom:** a skill passes `cao skills add` validation, but another Agent Skills
  client rejects it. **Cause:** `validate_skill_folder()` (`utils/skills.py:213-216`)
  delegates to `_load_skill_folder()` (`utils/skills.py:55-72`), which checks only that
  the folder exists, contains `SKILL.md`, has valid required frontmatter, and has a
  folder name matching `metadata.name`; path-traversal checks (rejecting empty names,
  `/`, `\`, and `..`) are done separately by `validate_skill_name()`
  (`utils/skills.py:28-37`, called by `_install_skill_folder()` at
  `cli/commands/skills.py:134`). Neither enforces Agent Skills pattern/length limits
  (`^[a-z0-9]+(-[a-z0-9]+)*$`, 64 char name, 1024 char description, 500 line body).
  Those are checked separately by `agent_skills_limit_violations()`
  (`utils/skills.py:232-273`). **Fix:** run the `cao-agent-plugin-audit` skill
  validator or check against those limits before sharing. In package mode that
  validator reads Agent Plugins 1.0.0 and 1.1.0 manifests, chosen by `$schema`.
