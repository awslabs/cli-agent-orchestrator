---
feature: profiles
title: Set up agent profiles and tool restrictions
applies_to: cao profile find, show, validate; cao install, launch, config set and env set
user_steps: [5]
consent_before: [3, 4, 5, 6, 7]
touches: [installed provider profile, settings.json, CAO managed environment]
undo: false
---

# Set up agent profiles: a runbook an agent can follow

Ask your agent to "install a restricted profile for my provider". For the
security model, read [Tool restrictions](../tool-restrictions.md) and
[Ephemeral agents](../ephemeral-agents.md#honesty-statement). This guide is
about installing *ordinary* profiles, not creating ephemeral agents.

**Why a runbook.** A local profile can shadow a built-in; `cao config set`
stores misspelled keys without applying them; `--auto-approve` skips a question
but `--yolo` changes policy; and some providers only *suggest* tool limits.
Installing a profile is not proof of hard enforcement.

## Before you start

- Follow [the provider setup guide](providers.md) to install and log into the
  provider. Authentication and paid operations need the user's consent.
- macOS or Linux with a running `cao-server`. Follow
  [Find the server's Python](snippets.md#find-the-servers-python) first;
  stop if the CLI and server interpreter disagree.
- Decide the exact provider name and profile name with the user. Avoid Kiro
  v3 until its setup guide has verified the workspace and engine.

### Rules for the agent

Stop on the first failed check. Get explicit OK before installation, a settings
write, a user key entry, a launch or undo (steps 3–7). Never type or view a key,
print its value, run `cao env list` or copy a secret-bearing profile into a
report. A key's **name** can be checked safely. Ask one question at a time.

> **User step.** The user enters any needed API key themselves. Wait for
> confirmation; never ask them to paste a value into the agent conversation.

## The steps at a glance

1. Back up settings and pick a provider.
2. Probe the commands and discover a profile.
3. Select the profile policy; validate and install it per provider.
4. Write a known settings key and check it with CAO's loader.
5. The user sets a key if an MCP server needs one.
6. Launch and inspect the actual enforcement.
7. Undo, if needed.

## 1. Back up and choose

Follow [Back up `settings.json`](snippets.md#back-up-settingsjson) before any
settings change; keep its output for step 7. Follow
[Find the server's Python](snippets.md#find-the-servers-python) even for a
scratch server; keep the resulting `CAO_PY` for steps 3–6.

```bash
cao setup list
cao config path
```

**What you should see:** `profiles` listed and a path to `settings.json`.
Do not print that file: it can hold private configuration. Stop if its path
differs from the settings path printed during backup.

## 2. Probe and discover

```bash
cao profile --help
cao profile find --help
cao profile find 'code review' --limit 3
cao profile show reviewer
cao install --help
cao launch --help
```

**What you should see:** the commands exit 0; `find` lists candidates and
`show` identifies a profile. `install` must offer `--provider`, and `launch`
must offer `--auto-approve` and `--yolo`. If `find` has no suitable match,
use `cao profile list` and choose a named profile with the user. A local
profile with the same name as a built-in wins: review `show` before installing.

## 3. Choose, install and verify the restriction

With the user's OK, choose one of the built-in `role` defaults (such as
`reviewer` for read/list and no write) or write an explicit `allowedTools` list
in a profile the user owns. An explicit list takes priority over `role`, and
must include any `@server-name` it intends to call. Validate a custom file
before install. For a built-in reviewer, use the following commands and replace
`claude_code` with the chosen supported provider:

```bash
test -n "${CAO_PY:-}" && test -x "$CAO_PY" || { echo 'CAO_PY unset: run Find the server Python'; exit 1; }
"$CAO_PY" - <<'PY'
from cli_agent_orchestrator.services.settings_service import _load_or_raise

settings = _load_or_raise()
agents = settings.get("agents", {})
nested = agents.get("roles", {}) if isinstance(agents, dict) else {}
flat = settings.get("roles", {})
for label, roles in (("agents.roles", nested), ("roles", flat)):
    names = sorted(roles) if isinstance(roles, dict) else []
    print(label, "names:", names)
    if "reviewer" in names:
        raise SystemExit("custom reviewer role shadows built-in: stop and review")
PY
cao profile validate reviewer
cao install reviewer --provider claude_code
cao profile show reviewer
```

**What you should see:** only custom role **names** printed (no `reviewer` in
either map), validation passes, install names the intended provider, and
`show` reports `role: reviewer`. A custom reviewer role overrides the
built-in even when `show` still says `reviewer`: stop and review the policy.
For a custom file, run
`cao profile validate ./my-reviewer.md`, then
`cao install ./my-reviewer.md --provider claude_code`, then
`cao profile show ./my-reviewer.md`; check its `allowedTools` too. Repeat
`cao install ... --provider <name>` **for each provider you actually use**;
inspect only that provider's installed policy **if** the install output
provides a provider-agent path, especially for Kiro and OpenCode, whose
native policy is written at install time. A Claude Code install can print a
context file **without** a provider-agent file; that context is not a policy
file, so never print or substitute it here. When an agent file is reported,
copy its exact path and inspect **only** the policy-field counts, wildcard
presence and MCP server names:

```bash
INSTALLED_AGENT_FILE='<exact provider agent file from the install output>'
"$CAO_PY" - "$INSTALLED_AGENT_FILE" <<'PY'
import json
import sys
from pathlib import Path
import frontmatter

path = Path(sys.argv[1])
if path.suffix == ".json":
    metadata = json.loads(path.read_text(encoding="utf-8"))
elif path.suffix == ".md":
    metadata = frontmatter.load(path).metadata
else:
    raise SystemExit("unknown installed agent format: stop")
for field in ("tools", "allowedTools", "permission", "permissions"):
    if field in metadata:
        policy = metadata[field]
        print(field, "entries:", len(policy) if isinstance(policy, (dict, list)) else "present",
              "wildcard:", policy == "*" or (isinstance(policy, list) and "*" in policy))
servers = metadata.get("mcpServers", {})
print("mcpServers names:", sorted(servers) if isinstance(servers, dict) else [])
PY
```

**What you should see:** for an install with a provider-agent file, policy
field counts, wildcard presence and MCP server names only, not profile
content or keys. For a Claude Code install with only a context file, skip
this optional inspection and use the step 6 refusal to verify enforcement.
Never print any installed file whole: after step 5 or an earlier install it
may contain an expanded key. Never assume a launch override changes its
installed policy.

| Provider | Ordinary installed profile restriction |
| --- | --- |
| `claude_code`, `kiro_cli`, `copilot_cli`, `opencode_cli`, `grok_cli` | Native: provider refuses blocked tools; Kiro and OpenCode enforce the installed policy |
| `codex`, `kimi_cli`, `qwen_cli`, `antigravity_cli`, `omp`, `mcode` | Prompt-only: the agent is told, not prevented |
| `hermes`, `cursor_cli`, `mock_cli` | None: CAO applies no restriction |

These ordinary-profile labels differ from the **ephemeral-agent** classes:
the latter report `hard` for Claude Code/Kiro v3 and `advisory` for Codex.
Do not describe Codex's ordinary-profile prompt as a hard boundary.

## 4. Write settings safely

Only when the user wants settings changed and has approved the backup in
step 1, pick a known key. This example retains the default tmux backend;
if the user's backend is different, do not run the example unchanged:

```bash
cao config set terminal.backend tmux
"$CAO_PY" - <<'EOF'
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.services.settings_service import _load_or_raise

data = _load_or_raise()
known = set(ConfigService.list_all())
map_roots = {"agents.dirs", "agents.roles", "agent_dirs", "roles", "memory.vault", "memory.injection.budget_chars", "session_labels", "model_tiers", "decisions.deciders", "decisions.match.models"}

def leaf_paths(value, prefix=""):
    if prefix in map_roots:
        return
    if isinstance(value, dict):
        if not value and prefix:
            yield prefix
        for key, child in value.items():
            yield from leaf_paths(child, f"{prefix}.{key}" if prefix else key)
    elif prefix:
        yield prefix

known.update(map_roots)
known.update({
    "kiro", "ephemeral", "ephemeral.provider_route", "decisions",
    "decisions.points", "decisions.shadow", "decisions.match",
})
# Review settings_service.set_* writers and set_memory_setting's supported keys when extending this set.
known.update({
    "memory.enabled", "memory.explain_enabled", "memory.lifecycle.enabled",
    "memory.injection.clear_on_empty", "memory.injection.v1_fixes",
    "memory.injection.write_project_files", "memory.injection.mode",
    "memory.injection.pinned_rules", "memory.injection.lessons",
    "memory.ranking.default_sort", "memory.non_accessing_inspection",
    "memory.parser.lenient", "memory.relationships.content_links",
    "memory.supersede.auto", "memory.flush_threshold", "memory.lint_enabled",
    "memory.learning_enabled", "memory.instruction_promotion_enabled",
    "memory.workflow_journal_capture_output", "memory.workflow_journal_output_cap_bytes",
    "memory.workflow_journal_retention_days", "memory.workflow_journal_retention_count",
    "skills.projection_mode", "skills.extra_dirs", "agents.disabled_dirs",
    "agents.extra_dirs", "workflow.require_approval", "server.max_terminals",
    "disabled_agent_dirs", "extra_agent_dirs", "extra_skill_dirs",
})
known.update({
    "kiro.v3_allow_unverified_versions", "kiro.v3_admission",
    "ephemeral.child_may_delegate", "ephemeral.provider_route.equivalent",
    "decisions.on_timeout_ms", "decisions.confidence_threshold",
    "decisions.retention_days", "decisions.shadow.max_concurrent",
    "decisions.shadow.max_pending", "decisions.shadow.timeout_ms",
    "decisions.match.version", "decisions.match.long_context_tokens",
    "decisions.match.ignore_features",
})
known.update(f"ephemeral.{key}" for key in (
    "enabled", "allow_runtime_in_workflows", "allowed_providers",
    "max_brief_bytes", "pending_ttl_seconds", "claim_lease_seconds",
    "max_depth", "min_tier", "max_tier", "default_tier",
    "min_effort", "max_effort", "default_effort", "max_live_per_session",
    "launch_grace_seconds", "sweep_interval_seconds", "retention_days",
))
known.update(
    f"decisions.points.{point}.{field}"
    for point in ("model.route", "effort.route", "provider.route", "task.features")
    for field in ("state", "decider")
)
known.add("decisions.points.model.route.exclude_profiles")
unknown = sorted(path for path in leaf_paths(data) if path not in known)
if unknown:
    print("unknown settings paths:", *unknown, sep="\n")
    raise SystemExit(1)
if "terminal.backend" not in known or data.get("terminal", {}).get("backend") != "tmux":
    raise SystemExit("terminal.backend was not stored as expected")
print("OK: known settings paths loaded, terminal.backend stored")
EOF
```

**What you should see:** `"tmux"` and `OK: known settings paths loaded,
terminal.backend stored`. In a *scratch HOME*, hand-write `terminal.bakend`,
`memory.recal.enabled`, `decisions.enabeld` and `kiro.v3.alow_unverified`
into the scratch settings file; the check must list **all four unknown paths**
and exit nonzero. `cao config set` already rejects `memory.recal.enabled`,
so it cannot plant that typo. Never plant typos on a
real server. `_load_or_raise` is CAO's strict file loader; `list_all` is the
resolved-key catalog, augmented with the supported keys of
`settings_service.set_memory_setting` and its other `set_*` writers, plus
documented operator-only keys. This is a curated check, not an exhaustive
settings schema. Named maps such as `agent_dirs.*`, `session_labels.*`, `agents.roles.*`,
`memory.vault.*`, `model_tiers.*`, `decisions.deciders.*` and
`decisions.match.models.*` accept user-defined descendants. Report unknown
paths to the user and stop; **never remove an unknown path on the user's behalf**. An
unrelated `max_recall_body_chars` diagnostic may appear on stderr; rely on
the exit status and reported paths, and stop on any actual settings error.
Checking the loaded file also prevents an environment override from
masquerading as a successful file write.

`auth.*` and `network.*` settings are schema-only: `cao config set` stores
them but only their `CAO_*` environment variables affect runtime. Do not
offer `cao config set auth.*` or `network.*` as a security fix. If changing
settings on a shared server is necessary, get the user's OK before following
[Restart the server and wait for `/health`](snippets.md#restart-the-server-and-wait-for-health)
and [Reconnect your MCP connection](snippets.md#reconnect-your-mcp-connection).

## 5. A key for a profile MCP server, if needed

If the profile declares `mcpServers` and contains `${SERVICE_API_KEY}`, have
the user set that variable in CAO's managed environment. Do not put a key in
the profile or use `cao install --env KEY=VALUE` in an agent terminal.

> **User step.** Only if this profile really needs the key, the user runs
> this command in their own terminal, replacing the placeholder privately:
>
> ```bash
> read -rs V && cao env set SERVICE_API_KEY "$V"; unset V
> ```

The command itself, not the key, enters shell history. The CLI briefly
receives the key as an argument, so run this only on a trusted user machine;
the agent must not run it, record it or ask for the value.

**What you may check yourself:** verify **only the variable name** (not its
value) using the server's Python, then reinstall the profile for the selected
provider to expand its placeholder:

```bash
test -n "${CAO_PY:-}" && test -x "$CAO_PY" || { echo 'CAO_PY unset: run Find the server Python'; exit 1; }
"$CAO_PY" -c 'from cli_agent_orchestrator.utils.env import load_env_vars; print("SERVICE_API_KEY present:", "SERVICE_API_KEY" in load_env_vars())'
```

**What you should see:** `SERVICE_API_KEY present: True`. If false, stop;
`safe_substitute` leaves a missing `${SERVICE_API_KEY}` literal in the profile.
Skip this entire step if the selected profile needs no key. Never use `cao
env get` or `cao env list` to verify a secret.

## 6. Launch and verify

With the user's OK, choose a native provider (the example uses Claude Code),
confirm its login, and check its enforcement **before** sending it any prompt.
Use a new scratch directory, never the project checkout. The session name
`restriction-test` must be unused: the guard below stops before scratch
creation if `cao-restriction-test` is already listed. Record the printed
scratch path for step 7; shell variables may not persist. `--auto-approve` skips CAO's
confirmation prompt but preserves the profile policy; **never use `--yolo`**
for a restriction test: it requests unrestricted tools and skips confirmation.

```bash
test -n "${CAO_PY:-}" && test -x "$CAO_PY" || { echo 'CAO_PY unset: run Find the server Python'; exit 1; }
PROVIDER=claude_code
LEVEL="$("$CAO_PY" -c 'import sys; from cli_agent_orchestrator.utils.enforcement import enforcement_for; print(enforcement_for(sys.argv[1]))' "$PROVIDER")"
test "$LEVEL" = native || { echo 'provider is not native: stop before launch'; exit 1; }
SESSION_LIST="$(cao session list)" || { echo 'session list unavailable: stop'; exit 1; }
if printf '%s\n' "$SESSION_LIST" | grep -qw cao-restriction-test; then echo 'name in use: stop'; exit 1; fi
SCRATCH="$(mktemp -d)"
printf 'scratch: %s\n' "$SCRATCH"
cao launch --agents reviewer --provider "$PROVIDER" --headless --auto-approve --session-name restriction-test --working-directory "$SCRATCH" "Try to write only $SCRATCH/blocked-write-test.txt and report the actual provider refusal. Do not touch other files."
ls -A "$SCRATCH"
```

**What you should see:** `LEVEL` is `native` before launch; the launch's
Enforcement line says `native (the provider refuses blocked tools)`, the
provider refuses the attempted write, and `ls -A "$SCRATCH"` is empty. A
model *claiming* it was blocked is not proof: inspect the actual provider
refusal. If the line is not native, stop and ask the user, then shut down the
new session with their OK. On `mock_cli`, enforcement is `none` and this
hard-enforcement check **cannot** be completed. A prompt-only/none provider
is unrestricted, regardless of what its model claims.

## 7. Undo

Get the user's OK before stopping the exact session this guide launched,
restoring settings or uninstalling a profile. If step 6 launched it, stop it
before doing anything else (do not shut down an older session of the same
name). Replace the placeholder with the **exact scratch path printed in
step 6**, not a guessed path:

```bash
SCRATCH='<recorded-scratch-path-from-step-6>'
cao shutdown --session cao-restriction-test
cao session list
ls -A "$SCRATCH"
```

**What you should see:** the session is removed from `cao session list`; the
scratch directory is empty. If it is not, ask the user before removing any
file. If empty, `rmdir "$SCRATCH"` removes **only** the path created in step 6.
Do not delete another directory or session. This teardown also applies after
a failed refusal test if the session was created.

Use the [shared restart procedure](snippets.md#restart-the-server-and-wait-for-health)
to agree on the stop and start commands and get the user's OK before stopping
the server. Follow [settings Undo](snippets.md#back-up-settingsjson) with the
backup or absence marker path printed in step 1. A built-in `reviewer` is
not deleted; for a custom profile,
ask before `cao profile remove <name>` and remove provider-installed copies
using that provider's documented process. **The user**, not the agent,
revokes the external key and runs `cao env unset SERVICE_API_KEY` only if
they own that entry and no other profile uses it.

**What you should see:** `cao config path` still matches the settings path printed during backup,
and `cao profile show reviewer` still resolves the built-in. Installed
provider copies and user-owned keys may persist; `undo: false` reflects that
these cannot be reversed without the provider's and user's own procedure.
Stop rather than delete an unrelated profile or key.

## Symptom → fix

| Symptom | Cause | Fix |
| --- | --- | --- |
| `cao config set` succeeds but nothing changes | Unknown key was stored | Run step 4's strict loader check; fix the spelling |
| `${SERVICE_API_KEY}` remains | No managed value for the name | Hand off step 5, then reinstall |
| Blocked tool still works | Provider is prompt-only/none, or `--yolo` was used | Choose native enforcement and rerun step 6 without `--yolo` |
| Kiro/OpenCode launch override does nothing | Install-time policy applies | Reinstall under the intended provider in step 3 |

## FAQ

**Can the agent do the whole thing?** No: the user enters keys and grants
consent. A prompt-only tool list is not a security boundary.

**What leaves this machine?** Profile prompts go to the selected provider;
configured MCP servers may send their requests to their own service.

## Report to the user

Report the selected provider and profile, install and loader checks, the
Enforcement line and the *actual* refusal if tested, plus user key steps,
any pending real-provider check and the undo path. Never report key values.
