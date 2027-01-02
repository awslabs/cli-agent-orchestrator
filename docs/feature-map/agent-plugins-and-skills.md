# Agent plugins and skills

CAO delivers reusable instructions to agents as **skills** (`SKILL.md` folders) and
bundles portable skills and MCP servers as **agent plugins** conforming to Agent Plugins
1.0.0 and 1.1.0. Do not confuse agent plugins with CAO's
[event plugins](../plugins.md), which run inside `cao-server` and react to lifecycle
events.

Code citations were checked against commit `a463d90a`.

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

Use an installed CAO CLI. This checks a local plugin fixture and its projected
skill, with no server or provider login.

```bash
(
    set -eu
    fmap_plugin_root=$(mktemp -d) || exit 1
    trap 'rm -r -- "$fmap_plugin_root"' EXIT
    export CAO_HOME_DIR="$fmap_plugin_root/cao"
    export CAO_AGENT_PLUGINS_ENABLED=1
    fmap_plugin="$fmap_plugin_root/demo-plugin"
    mkdir -p "$fmap_plugin/skills/demo-skill"
    cat > "$fmap_plugin/plugin.json" <<'JSON'
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "demo-plugin",
  "version": "1.0.0",
  "description": "Local feature map check."
}
JSON
    cat > "$fmap_plugin/skills/demo-skill/SKILL.md" <<'SKILL'
---
name: demo-skill
description: Local feature map check.
---
# Demo skill
SKILL
    cao plugin validate "$fmap_plugin"
    cao plugin add "$fmap_plugin"
    cao skills list
    cao plugin remove demo-plugin --yes
    cao skills list
)
```

Expect the skill to appear after installation and the last list to say
`No skills found`. See [plugin skill projection](../agent-plugins.md#how-plugin-skills-reach-your-agents)
for collision and ownership rules.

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
- **A mount blocks skill removal or replacement.** `cao skills remove <name>` and
  `cao skills add <folder> --force` stop before deleting files when a mount is at or below
  the installed skill (`_require_no_mount()` in `cli/commands/skills.py`). If CAO says
  `Cannot remove a skill with a mount in it`, unmount the path in the message and retry.
- **A sticky folder can block skill removal.** `cao skills remove <name>`, or
  `cao skills add <folder> --force` when the store is its own mount, checks for entries
  protected by the sticky bit before removing files (`_require_not_sticky()` in
  `cli/commands/skills.py`). If CAO says `Cannot remove what another user owns in a sticky
  folder`, ask the owner of the entry or folder to remove or replace the skill.
- **A projected skill refuses direct removal.** Uninstall its plugin, or use
  `cao skills add <folder> --force` to replace the projection with your own
  copy. See [projection and collisions](../agent-plugins.md#how-plugin-skills-reach-your-agents).
- **A skill replacement may ask you to retry.** Adding, replacing or removing a skill
  waits up to 60 s for a concurrent plugin or skill operation (`_lifecycle_guard()`
  in `cli/commands/skills.py`). If CAO says `Refusing to change the skill store`,
  nothing changed. Retry after the concurrent operation finishes.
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
