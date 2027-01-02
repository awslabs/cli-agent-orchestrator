# Workflows

## What exists

The [cao-workflow skill](../../skills/cao-workflow/SKILL.md) turns an outcome into a
Python [workflow](../workflows.md). During authoring it looks up installed profiles,
checks each choice and writes literal `provider` and `agent` names into `step()` calls.
The user reviews the validated script and the reasons for those choices before any run.

A `step()` or `run_step()` call can name the files that it has to write, with `produces=[...]`.
The server then completes the step only if each one is not empty and
[new or changed](../workflow-scripts-authoring-guide.md#declaring-the-files-a-step-writes).

A script can stop for a person with [`gate()`](../workflow-scripts-authoring-guide.md#stopping-for-a-person-with-gate).
The run is then `awaiting_approval` until someone approves the gate and resumes the run, or someone cancels the run.

For YAML and script runs, inspection reports a committed terminal result while
the live run is still finishing. The result is readable at that point.

## How a user reaches it

Ask an authoring agent to “build a workflow to implement a parser, then review the diff”.
It can use `find_profiles` or `cao profile find` to discover workers. The following CLI
check covers authoring and static validation.

## How to drive it

Start the [scratch server](README.md#conventions). This check exercises authoring
without calling a provider or admitting a run.

```bash
(
set -eo pipefail
if ! declare -F fmap_ready >/dev/null || ! fmap_ready; then
    echo "Run the feature-map scratch setup in this same Bash shell first." >&2
    exit 1
fi
fmap_run cao profile find --json -- "implement Python API pytest tests"
fmap_run cao profile preview --provider mock_cli -- developer
cat > "$fmap_root/cao/draft.py" <<'PYTHON'
from cao_workflow import step

step(provider="mock_cli", agent="developer", prompt="Check the draft",
     step_id="check", recovery="manual")
PYTHON
fmap_run cao workflow create map_draft --from-file "$fmap_root/cao/draft.py"
fmap_run cao workflow validate "$fmap_root/cao/workflows/map_draft.py"
)
```

Expect `created map_draft` and `valid`. Preview the profile and its policy before
asking a person to review a plan. For `cao workflow run`, status, results and
recovery, see [workflows](../workflows.md). Script admission requires a person's
approval of the specific plan by default. A real worker also needs its
provider installed and signed in.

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
- **Symptom:** a step's grants differ from the profile preview. **Cause:** the
  step or role supplies tool settings. **Fix:** preview the actual step grants
  and delegation ceiling as shown in [worker preview](../agent-profile.md#preview-a-workflow-worker).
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
