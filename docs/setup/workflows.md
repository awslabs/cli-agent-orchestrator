---
feature: workflows
title: Set up a first workflow and approve its plan
applies_to: cao workflow create, run, approve, result and setup list
user_steps: [5]
consent_before: [3, 4, 5, 6, 7]
touches: [workflow spec, workflow approval, workflow run, local draft]
undo: false
---

# Set up a first workflow: a runbook an agent can follow

Ask your agent to "set up a two-step workflow for me" and follow along. For the
workflow language and lifecycle, see [Workflows](../workflows.md).

**Why a runbook.** With approval enforcement on, CAO refuses unapproved plans. A changed profile,
memory setting or working directory can change the plan, and a read-only reviewer asked to
write can hang a whole step. A completed run retains its step output. By default the
result endpoint is unauthenticated: do not put secrets in prompts or outputs, and ask
the operator about server authentication before using sensitive data.

## Before you start

- Choose a provider that can run headlessly in your environment (for example
  `claude_code`). Skip Kiro because it can stop at an interactive prompt in a workflow step.
  See the [Kiro setup guide](providers.md#kiro-cli-v2-kiro_cli).
- Follow [the provider setup guide](providers.md) first. Login and any provider
  charges need the user's consent. An offline rehearsal may instead use
  `mock_cli`; its responses are synthetic (see [mock provider](../mock-cli-provider.md)).
- Have a running server. If its origin or interpreter is uncertain, use
  [Find the server's Python](snippets.md#find-the-servers-python) and stop if
  the paths disagree. macOS and Linux only; otherwise stop and ask.

### Rules for the agent

Stop at the first failed check. Ask the user's OK before creating the spec,
running discovery, approving the plan, starting the approved run or deleting the spec
(steps 3–7). Approval itself is **only the user's action**. Never approve for them, retry an
unapproved run in a loop, print credentials, or use `cao env list`. Keep the
provider, profiles, settings and working directory unchanged between discovery
and the approved run. Ask one question at a time.

> **User step.** This marker hands the approval command to the user; wait for
> them to confirm it completed.

## The steps at a glance

1. Pick the provider and working directory.
2. Probe this CAO build.
3. Create a two-step workflow from a local draft.
4. Discover its plan identifier from the expected refusal.
5. The user approves the reviewed plan.
6. Run the same plan and inspect its retained result.
7. Undo, if needed.

## 1. Pick the provider and working directory

Use a project directory the user chose, and keep using that **same** directory
for both runs. Choose `claude_code` only if the provider is installed and the
user has already logged in; substitute `mock_cli` for an offline rehearsal.

```bash
cao setup list
cao profile show developer
cao profile show reviewer
```

**What you should see:** `workflows` in the setup list and both profiles shown.
The developer writes a note. The read-only reviewer has only `fs_read` and
`fs_list`, and its profile asks it to write its output to a file; the step 3
prompt ("...without editing files") overrides that, so it **reads and returns**
a critique. Stop if either profile is missing.

## 2. Probe the build

```bash
cao workflow --help
cao workflow create --help
cao workflow run --help
cao workflow approve --help
cao workflow result --help
```

**What you should see:** all exit 0. `create --help` includes `--from-file`;
`run --help` includes `--run-id`, `--working-directory`, `--wait` and `--json`;
`result --help` includes `--json`. A version number
alone does not establish these capabilities. Stop on any missing option.

## 3. Create a draft

With the user's OK, write `./first-workflow.py` in the chosen project directory.
If that file already exists, stop and ask; do not overwrite it.
Select the already-prepared provider by replacing `claude_code` in *both* calls
if needed. Never write directly into CAO's workflow store.

```python
from cao_workflow import run_step, emit_output

note = run_step("claude_code", "developer", "Return a one-line hello note; do not edit files.", step_id="note")
review = run_step("claude_code", "reviewer", f"Critique this note in one line without editing files: {note.output}", step_id="review")
emit_output({"note": note.output, "review": review.output})
```

```bash
cao workflow create first-workflow --from-file ./first-workflow.py
```

**What you should see**

```text
created first-workflow
  path: <stored spec path>
  hash: <content hash>
```

The `hash:` value is the `content_hash`. Record the created name and the `hash:`
value. If the name already exists, stop. `create` refuses to overwrite an
existing spec. Use a new name or review the existing spec with
`cao workflow get first-workflow` and ask the user before changing it. If you
choose a new name, replace `first-workflow` consistently in the commands below.

## 4. Discover the plan

Use an unused run ID: `cao workflow status first-workflow-1 --json` must fail
with `unknown run 'first-workflow-1'` (HTTP 404). If a run exists, choose a new
ID and use it consistently in both commands. Keep the same absolute working
directory in both runs.
Get the user's OK before running the command below. It can start the workflow
if approval enforcement is off or the plan is already approved.

```bash
cao workflow run first-workflow --run-id first-workflow-1 --working-directory "$PWD" --json
```

**What you should see:** nonzero exit and JSON containing `"class":
"approval_required"` and a nonempty `"plan_id"` beginning `plan-v2:`.
The server's 403 body has `detail.kind=approval_required` and `detail.plan_id`;
the CLI translates it to `class` and `plan_id`. Present the exact plan ID,
draft, resolved profiles and intended work to the user. No run record is
written for a refused start. If `class` is `plan_identity_unavailable`, there
is **no** plan ID to approve: fix the reported freeze problem instead.

If CAO accepts the run (the JSON contains a `run_id`) or the command exits 0,
stop and report without running the next steps. Check whether the server
requires workflow approval and whether the plan was already approved.

## 5. The user approves

> **User step.** After reviewing the draft, profiles, target directory and
> provider, the user runs this at their own terminal (replace the placeholder
> with the *exact* plan ID from step 4):
>
> ```bash
> cao workflow approve '<plan_id from step 4, copied exactly>'
> ```

**What you should see:** `approved <plan_id>` (or `<plan_id> was already
approved (no change)`). IDs look like `plan-v2:…`. The ID after `approved`
(or before `was already approved`) must be byte-identical to step 4's
`plan_id`; if not, stop. This needs the
`cao:admin` scope when server auth is
on. Approval is durable and cannot be revoked. Stop until the user confirms.

## 6. Run and inspect

With the user's OK, run **unchanged** inputs and working directory. The
blocking mode captures the emitted run-level output; separately read the
retained step outputs. Do not put secrets in the note.

```bash
cao workflow run first-workflow --run-id first-workflow-1 --working-directory "$PWD" --wait --json
cao workflow result first-workflow-1 --json
```

**What you should see:** a completed blocking run with its final emitted
output, and a retained result with two completed steps (`note` and `review`)
and their `output`. The retained result does **not** carry run-level output;
compare the blocking run's emitted `note`/`review` to the retained step outputs.
If the run fails, use `cao workflow status first-workflow-1 --json` and inspect
the result; never grant a new plan automatically.

- If the blocking result has `"state": "failed"`, `"kind": "error"` and
  `run-step returned HTTP 409 (plan_inputs_changed): <message>` in `warnings`,
  inspect the profile, settings and working folder. Restore the agreed inputs
  or start over with discovery and a **new** user approval.
- A run ID collision prints `Error: "run_id 'first-workflow-1' already exists"`
  even with `--json`. Concurrent submissions can print
  `Error: run id 'first-workflow-1' already exists`. Choose a confirmed-unused ID.
  Among server refusals, `cao workflow run --json` prints a JSON `class` only
  for `approval_required` and `plan_identity_unavailable`.
- `approval_required` (HTTP 403) after a change names a different plan. Stop
  and repeat steps 4–5, rather than reusing the old approval.
- If a read-only `reviewer` is told to write, change the prompt to ask for a
  returned critique, not a file edit. A hung step is not proof of approval.

## 7. Undo

To undo step 3, delete the stored workflow spec and leave the local
`./first-workflow.py` draft with the user.

First run `cao workflow get <the name used in step 3>` and compare its `Name:`
and `Hash:` values with the name and `hash:` value recorded in step 3. Stop and
ask the user if either check fails or the deletion command targets a different
name. Once both checks pass, get the user's OK as confirmation before running
the command below. Without `--yes`, the prompt aborts if stdin is closed in a
non-interactive shell.

```bash
cao workflow delete first-workflow --yes
```

**What you should see**

`deleted 'first-workflow'` and exit status 0. Approval and retained run records
are **not** revoked by deleting the spec. There is no approval revocation command.
Keep the run ID for audit and tell the user.

## Symptom → fix

| Symptom | Cause | Fix |
| --- | --- | --- |
| `approval_required`, 403 | First or changed plan | Give the user step 5, never approve on their behalf |
| `plan_identity_unavailable`, 503 | No plan identity to approve | Fix the freeze failure; repeat step 4 |
| `"state": "failed"` with `run-step returned HTTP 409 (plan_inputs_changed)` in `warnings` | Frozen inputs changed | Restore the agreed inputs or seek approval for the new plan |
| `Error: "run_id 'first-workflow-1' already exists"` | Run ID collision | Choose a confirmed-unused ID |
| A reviewer waits while asked to edit | Read-only profile lacks write | Use a read-and-return prompt in step 3 |

## FAQ

**Can the agent do the whole thing?** No: the approval is always the user's step.

**What leaves this machine?** Prompts go to the chosen provider; run inputs and
outputs are stored by CAO, and result reads are unauthenticated by default.

## Report to the user

Report the build probes, reviewed plan ID, user approval, run ID and result
checks, plus any provider charges or unauthenticated-result warning.
