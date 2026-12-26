# Workflows

## What exists

The [cao-workflow skill](../../skills/cao-workflow/SKILL.md) turns an outcome into a
Python [workflow](../workflows.md). During authoring it looks up installed profiles,
checks each choice and writes literal `provider` and `agent` names into `step()` calls.
The user reviews the validated script and the reasons for those choices before any run.

## How a user reaches it

Ask an authoring agent to “build a workflow to implement a parser, then review the diff”.
It can use `find_profiles` or `cao profile find` to discover workers. The following CLI
check covers authoring up to the approval summary, with no provider calls.

## How to drive it

Start a [scratch server](README.md#conventions) with `cao init` and `cao-server`.
Use the same installation, `CAO_HOME_DIR` and `CAO_API_PORT` in a second shell.
Check the top matches before inspecting them. Stop if a command fails.

```bash
cao profile find --json -- "implement Python API pytest tests"
cao profile find --json -- "review code security correctness"
```

```text
[{"name": "developer", …}]
[{"name": "reviewer", …}]
```

Preview each [worker's policy](../agent-profile.md#preview-a-workflow-worker)
with the step provider you plan to use.

```bash
cao profile preview --provider mock_cli -- developer
cao profile preview --provider mock_cli -- reviewer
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

Present both choices, their permissions, limits and recovery policy. Stop here and
shut down the scratch server. Even an attempt to run can execute an approved plan.

## What usually lies

Paths refer to [`src/cli_agent_orchestrator/` at `734fd94`](https://github.com/awslabs/cli-agent-orchestrator/tree/734fd94c34f16aa067be55e88da4328dc58d1943/src/cli_agent_orchestrator).

- Old authoring instructions after an upgrade can mean `cao init` kept an existing
  skill (`cli/commands/init.py:177-190`). Compare and back up local edits first.
  To replace that copy, run `cao skills add --force skills/cao-workflow` from the
  trusted checkout matching your CAO version (`cli/commands/skills.py:157-165`).
- `find_profiles` can return `[]` on a search error
  ([`mcp_server/server.py:1976-1980`](https://github.com/awslabs/cli-agent-orchestrator/blob/734fd94c34f16aa067be55e88da4328dc58d1943/src/cli_agent_orchestrator/mcp_server/server.py#L1976-L1980)).
  Cross-check with the CLI and broaden the query before reporting a missing worker.
- `valid` means the script passed static checks (`api/main.py:7973-7974`). A profile can
  still be missing. Preview each lookup key in the server's environment. Launch
  reads the installed profile again (`utils/agent_profiles.py:676-684`).
- Omitting `allowedTools` can grant role defaults. An explicit `[]` grants no tools
  (`utils/tool_mapping.py:264-316`). Check delegation separately, especially for
  supervisors (`utils/delegation.py:184-207`). A step's explicit `allowed_tools`
  replaces the profile allowlist and feeds the delegation check
  (`services/terminal_service.py:3043-3050,3162-3169,3187-3191`). The preview
  merges the worker's own grants into its delegation ceiling. For an existing
  override, pass the actual list using `--step-tools-json` to recompute both. For
  example, a reviewer with `allowedTools: [fs_read]` has the same default
  preview whether it declares `delegateTools: [fs_read]` or omits it. Under
  `allowed_tools=[]`, only the explicit declaration retains that grant.
