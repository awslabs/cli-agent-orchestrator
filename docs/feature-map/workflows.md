# Workflows

## What exists

The [cao-workflow skill](../../skills/cao-workflow/SKILL.md) turns an outcome into a
Python [workflow](../workflows.md). During authoring it looks up installed profiles,
checks each choice and writes literal `provider` and `agent` names into `step()` calls.
The user reviews the validated script and the reasons for those choices before any run.

## How a user reaches it

Ask an authoring agent to “build a workflow to implement a parser, then review the diff”.
It can use `find_profiles` or `cao profile find` to discover workers. The following CLI
check covers authoring up to the approval preview, with no provider calls.

## How to drive it

Start a [scratch server](README.md#conventions) with `cao init` and `cao-server`.
In a shell with the same `CAO_HOME_DIR` and `CAO_API_PORT`, check the top matches
before inspecting them. This example uses the
[`uv tool install` instructions in the root README](../../README.md#install-cao).
Stop if a command fails. Keep the scratch environment active while you diagnose it.

```bash
cao profile find --json -- "implement Python API pytest tests"
cao profile find --json -- "review code security correctness"
```

```text
[{"name": "developer", …}]
[{"name": "reviewer", …}]
```

```bash
(
  tools="$(uv tool dir)" || exit 1
  py="$tools/cli-agent-orchestrator/bin/python"
  test -x "$py" || exit 1
  skills="$("$py" -I -c 'from cli_agent_orchestrator.constants import SKILLS_DIR; print(SKILLS_DIR)')" || exit 1
  helper="$skills/cao-workflow/scripts/inspect_worker.py"
  test -f "$helper" || exit 1
  for name in developer reviewer; do
    "$py" -I "$helper" -- "$name" mock_cli || exit 1
  done
)
```

```text
{"step_args": "provider='mock_cli', agent='developer'", "allowedTools": ["@builtin", "fs_*", "execute_bash", "web_fetch", "@cao-mcp-server"], "delegateTools": ["@builtin", "fs_*", "execute_bash", "web_fetch", "@cao-mcp-server"], "permissionMode": null, "profile_provider": null}
{"step_args": "provider='mock_cli', agent='reviewer'", "allowedTools": ["@builtin", "fs_read", "fs_list", "@cao-mcp-server"], "delegateTools": ["@builtin", "fs_read", "fs_list", "@cao-mcp-server"], "permissionMode": null, "profile_provider": null}
```

Review both [tool grants](../tool-restrictions.md), including the developer's `web_fetch`.
Use only the decoded `step_args` in Python.

```bash
cat > "$CAO_HOME_DIR/draft.py" <<'PY'
from cao_workflow import step
step(provider='mock_cli', agent='developer', prompt='Implement a parser',
     step_id='build', recovery='manual')
step(provider='mock_cli', agent='reviewer', prompt='Review the diff and report findings inline',
     step_id='review', recovery='manual')
PY
cao workflow create parser_review --from-file "$CAO_HOME_DIR/draft.py"
cao workflow validate "$CAO_HOME_DIR/workflows/parser_review.py"
```

```text
created parser_review
  path: …/workflows/parser_review.py
  hash: 26a238729e100ee98c46d82963e55f46e6acf413424b2ac2f2281b43d732d641
valid
```

Preview both choices, their permissions, limits and recovery policy. Stop here and
shut down the scratch server. Even an attempt to run can execute an approved plan.

## What usually lies

Paths refer to `src/cli_agent_orchestrator/` at `4de6c14`.

- A missing helper after an upgrade can mean `cao init` kept an existing skill
  (`cli/commands/init.py:177-190`). Compare and back up local edits first. To
  replace that copy, run `cao skills add --force skills/cao-workflow` from the
  trusted checkout matching your CAO version (`cli/commands/skills.py:157-165`).
- `find_profiles` can return `[]` on a search error (`mcp_server/server.py:1746-1749`).
  Cross-check with the CLI and broaden the query before reporting a missing worker.
- `valid` means the script passed static checks (`api/main.py:7875`). A profile can
  still be missing. Inspect each name in the server's environment with the same
  loader CAO uses (`utils/agent_profiles.py:676-684`).
- Empty tool fields can inherit role defaults (`utils/tool_mapping.py:264-301`,
  `utils/delegation.py:184-207`). A step's explicit `allowed_tools` replaces
  the profile allowlist and feeds the delegation check
  (`services/terminal_service.py:3042-3049,3161-3168,3186-3190`). Review both
  lists against the override.
