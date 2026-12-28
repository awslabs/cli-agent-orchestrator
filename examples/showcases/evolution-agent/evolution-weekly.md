---
name: evolution-weekly
schedule: "0 3 * * sun"
agent_profile: developer
provider: claude_code
script: ./evolution_schedule_guard.py
---

This is a scheduled run of the evolution agent. It writes local patch files
only: it never pushes, commits to the source repo, or opens a pull request.

Run exactly this command, and do not change, omit or add arguments:

```bash
cao workflow run evolution_workflow --run-id [[run_id]] --wait --json \
  --working-directory "$HOME/evo/weekly" \
  --input kit_dir="$HOME/cli-agent-orchestrator/examples/showcases/evolution-agent" \
  --input repo_dir="$HOME/src/target" \
  --input work_base="$HOME/evo/weekly/run/worktrees" \
  --input state_path="[[state_path]]" \
  --input target_file=target.py \
  --input public_eval_cmd="python3 -I eval_public.py" \
  --input holdout_eval_cmd="python3 -I $HOME/evo/judges/eval_holdout.py" \
  --input max_usd=5.00 \
  --input attempt_hold_usd=0.25
```

The working directory is part of the plan that a person approved for this
command. If CAO refuses the run because its plan needs approval (HTTP 403, with
a `plan_id` such as `plan-v2:<digest>`), report the refusal and that
`plan_id` to the operator, and stop. Never run `cao workflow approve`, and do
not retry: only a person approves a plan.

With `--wait --json`, the command blocks until the run ends and prints the run
result as JSON. Report that complete JSON result. If your shell returns before
the command ends, do not start the run again. Wait for the command to end, and
then report its JSON. If that output is lost, run `cao workflow wait [[run_id]]`
and then `cao workflow result [[run_id]] --json`, and say that the run summary
is missing.

The accepted patches stay in `[[state_path]].patches/` for a person to review.
Do not apply, commit or push them, and do not open a pull request. If the run ID
already exists, inspect it with `cao workflow status [[run_id]]` instead of
starting a duplicate run.
