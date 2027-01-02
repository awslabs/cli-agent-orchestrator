# Workflows

## What exists

The [cao-workflow skill](../../skills/cao-workflow/SKILL.md) turns an outcome into a
Python [workflow](../workflows.md). During authoring it looks up installed profiles,
checks each choice and writes literal `provider` and `agent` names into `step()` calls.
The user reviews the validated script and the reasons for those choices before any run.

A `step()` or `run_step()` call can name the files that it has to write, with `produces=[...]`.
The server then completes the step only if each one is not empty and
[new or changed](../workflow-scripts-authoring-guide.md#declaring-the-files-a-step-writes).
On replay it checks the files against the last recorded writer of each one.
Rerunning an earlier writer invalidates a later edit even if a previous attempt to
rerun failed before a terminal started. Use
`cao workflow status <run-id>` to see the paths and sizes at completion.

For YAML and script runs, inspection reports a committed terminal result while
the live run is still finishing. The result is readable at that point.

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

Line numbers refer to [`src/cli_agent_orchestrator/` at `734fd94`](https://github.com/awslabs/cli-agent-orchestrator/tree/734fd94c34f16aa067be55e88da4328dc58d1943/src/cli_agent_orchestrator).

- **Symptom:** the author still follows old instructions after an upgrade.
  **Cause:** `cao init` keeps existing skills (`cli/commands/init.py:177-190`).
  **Fix:** compare and back up local edits. To replace the copy, run
  `cao skills add --force skills/cao-workflow` from a trusted checkout matching
  your CAO version (`cli/commands/skills.py:157-165`).
- **Symptom:** `find_profiles` returns `[]` for a known worker.
  **Cause:** a search error also returns an empty list
  ([`mcp_server/server.py:1976-1980`](https://github.com/awslabs/cli-agent-orchestrator/blob/734fd94c34f16aa067be55e88da4328dc58d1943/src/cli_agent_orchestrator/mcp_server/server.py#L1976-L1980)).
  **Fix:** cross-check with `cao profile find` and broaden the query.
- **Symptom:** validation prints `valid`, but launch cannot find the worker.
  **Cause:** validation checks the script statically (`api/main.py:7973-7974`).
  Launch reads the profile again (`utils/agent_profiles.py:676-684`).
  **Fix:** preview each lookup name in the server's environment before approval.
- **Symptom:** a worker has tools the profile never listed.
  **Cause:** omitting `allowedTools` can grant role defaults
  (`utils/tool_mapping.py:264-316`).
  **Fix:** set `allowedTools: []` for a profile that should grant no tools by
  default. Preview the profile again.
- **Symptom:** a step's grants differ from the default preview.
  **Cause:** an explicit `allowed_tools` replaces the profile allowlist and
  feeds the delegation check (`services/terminal_service.py:3043-3050,3162-3169,3187-3191`).
  **Fix:** pass the step's actual list to `--step-tools-json` and check both
  `allowedTools` and `delegateTools`.
- **Symptom:** a worker with `allowed_tools=[]` can still delegate a tool.
  **Cause:** the worker's grants are combined with its declared or role-based
  delegation ceiling (`utils/delegation.py:184-207`). A reviewer with explicit
  `delegateTools: [fs_read]` retains that ceiling even with no tools of its own.
  **Fix:** check `delegateTools` separately, especially for supervisors.
  To prevent delegation when the worker has no tools, also set `delegateTools: []`.
- **Symptom:** a step with `produces` is `completed`, but the agent never wrote the file.
  **Cause:** a `cao-server` from before this option ignores it without an error: its
  `RunStepRequest` has no such field (`api/main.py:727-971`,
  [authoring guide](../workflow-scripts-authoring-guide.md#declaring-the-files-a-step-writes)).
  **Fix:** restart `cao-server` after an update, then rerun the step.
- **Symptom:** replay of `draft` stops with `produces_changed` and names `edit`.
  **Cause:** both steps wrote the file. CAO checks the last writer's version
  ([authoring guide](../workflow-scripts-authoring-guide.md#declaring-the-files-a-step-writes)).
  **Fix:** restore the edited file and resume. To rerun `edit` alone, restore its input first.
- **Symptom:** a replay still stops with `produces_unverifiable` after `skip`.
  **Cause:** a retry began while the original attempt was still running. A successful
  result from either terminal cannot establish which attempt wrote the final file.
  **Fix:** confirm that both attempts have stopped, restore the inputs and authorize a rerun.
- **Symptom:** a rerun fails with `unchanged since the step began`, but the file is right.
  **Cause:** an earlier attempt already wrote the file. In `services/agent_step.py`,
  `_snapshot_produces` records the state of each file at the start of each attempt.
  `_failed_produces` compares the files with that snapshot after the agent answers.
  **Fix:** if the terminal of the earlier attempt is still open, close it. Then delete the
  file, or restore it if the attempt only edited it, and rerun.
- **Symptom:** with API authentication on, a script's step call gets `401` with
  `run token is not valid`. **Cause:** the run token in `CAO_WORKFLOW_RUN_TOKEN` is
  revoked when the script exits or reaches its time limit, when the run is cancelled
  or resumed, and it is lost when `cao-server` restarts (`security/run_tokens.py`,
  `services/script_runner.py`). The caller is the script after a restart, or a process
  that an earlier script of the run left behind.
  **Fix:** after a restart, or for a failed or cancelled run, `cao workflow resume`
  starts the script again with a new token. A completed run cannot be resumed
  (`409`): stop the process it left behind. See
  [Servers with API authentication](../workflow-scripts-authoring-guide.md#servers-with-api-authentication).
- **Symptom:** with API authentication on, a script that calls run-step without the
  `cao_workflow` package gets `401 missing bearer token`. **Cause:** the package sends
  the run token; raw HTTP has to send it itself. **Fix:** send
  `CAO_WORKFLOW_RUN_TOKEN` as the bearer, as
  [`loop_raw_http_example.py`](../examples/loop_raw_http_example.py) does.
- **Symptom:** a cancel just after a script exits returns `409` while the run still
  reads as running. **Cause:** the script has exited, but its output and journal row
  may still be on their way ([api.md](../api.md#workflows)).
  **Fix:** read the final run result instead of retrying the cancel.
- **Symptom:** a failed script's error says `output truncated: exceeded 262144 bytes; nothing
  shown`, or a completed run has no `output` and its response warns that the
  `CAO_WORKFLOW_OUTPUT:` line was dropped.
  **Cause:** only the last 256 KiB of stdout and of stderr are kept, from a line start where
  the cut does not split a match of a credential pattern (`redactable_tail` in
  `services/secret_gate.py`). A last line longer than that is dropped whole.
  **Fix:** print the result line last, and keep lines short. Put a large result in a file and
  print its path.
- **Symptom:** a script or step prints a list of secret names, one per line, and its error or
  answer shows only the start of the first name and one `[REDACTED:bearer_token]`.
  **Cause:** a name of 16 or more characters after a line that ends in `token`, `bearer`,
  `api_key`, `api-key` or `apikey`, in upper or lower case, reads as that keyword's value. If it
  ends in a keyword too, so does the next line
  (`_matches_from_later_lines` in `services/secret_gate.py`). When the text is cut inside such a
  list, the rest of the list is dropped (`redactable_tail`).
  **Fix:** put another word on each line, for example `name: <name> ok`.
- **Symptom:** a step's live screen or transcript in the run view starts a line or more later
  than the terminal does. **Cause:** what CAO reads can start inside a credential, or just
  after a keyword such as `token:`. So it drops the first line, and more if a value may
  follow, before it redacts (`redactable_tail`, used in `services/workflow_step_view.py`).
  **Fix:** none needed. The full scrollback, not redacted, is in
  `logs/terminal/<terminal-id>.scrollback` after the step's terminal ends.
