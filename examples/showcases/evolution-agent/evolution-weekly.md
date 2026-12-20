---
name: evolution-weekly
schedule: "0 3 * * sun"
agent_profile: developer
provider: claude_code
script: ./evolution_schedule_guard.py
---

This is a pre-authorized scheduled run of the evolution agent. It writes local
patch files only: it never pushes, commits to the source repo, or opens a pull
request.

Run exactly this command, and do not change, omit or add arguments:

```bash
cao workflow run evolution_workflow --run-id [[run_id]] --wait --json \
  --input kit_dir="$HOME/cli-agent-orchestrator/examples/showcases/evolution-agent" \
  --input repo_dir="$HOME/src/target" \
  --input work_base="$HOME/evo/weekly/worktrees" \
  --input state_path="[[state_path]]" \
  --input target_file=target.py \
  --input public_eval_cmd="python3 -I eval_public.py" \
  --input holdout_eval_cmd="python3 -I $HOME/evo/judges/eval_holdout.py" \
  --input max_usd=5.00 \
  --input attempt_hold_usd=0.25
```

With `--wait --json`, the command blocks until the run ends and prints the run
result as JSON. Report that complete JSON result. The accepted patches stay in
`[[state_path]].patches/` for a person to review. Do not apply, commit or push
them, and do not open a pull request. If the run ID already exists, inspect it
with `cao workflow status [[run_id]]` instead of starting a duplicate run.
