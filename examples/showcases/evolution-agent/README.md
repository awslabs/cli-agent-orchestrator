# Evolution agent

An evolution agent as a CAO workflow: coding agents propose changes to one file,
a public evaluator scores them, and a hidden holdout gate keeps only real
improvements. The safety core holds the guards that keep such a loop honest; the
search decides what to try next. The tests use real git repos, files and
subprocesses. They stub the agent steps and the CAO run view.

**Point `repo_dir` at a throwaway clone, not at the repo you work in.** Every
candidate checkout is a git worktree of `repo_dir` and shares its `.git` folder,
so an agent can change refs, hooks and config there (see [Limits](#limits)):

```bash
git clone --no-hardlinks ~/src/my-project ~/evo/my-project
git -C ~/evo/my-project remote remove origin  # leaves no remote to push to
```

| Module | What it guarantees |
|--------|--------------------|
| `state.py` | Run state with a schema version and exactly its fields, written atomically; a budget ledger in exact decimal USD (at most 12 decimal places) with an eval-call cap, a USD cap, holds for running attempts, and billing for failed, cancelled or misreported ones |
| `worktree.py` | Each candidate gets a detached, locked git worktree of a given commit inside one base folder. The manager makes and removes it only while that folder is still the one it opened, and it never deletes a folder that took a checkout's place. A candidate's diff holds the target file alone, and a change to any other tracked file is refused. Git runs with a time limit, without hooks or filter drivers, and with only `PATH`, `HOME`, `LANG` and `LC_ALL` from your environment, so each checkout holds its files as git stores them |
| `integrity.py` | SHA-256 digests of the evaluator files, taken from a trusted tree, such as a clean checkout of the source commit, and checked in each candidate's checkout, without following any symlink |
| `evaluator.py` | The evaluator runs in its own session without the listed credential variables, with a time limit, an output cap, an optional memory limit and a strict JSON result. A hidden holdout gate accepts a candidate only if every run passed and the gain is larger than noise |
| `strict_json.py` | Strict JSON for the state file and evaluator results: no repeated keys, no NaN or infinities. Files are written atomically |
| `archive.py` | Candidates on islands. Every candidate added, with any status, is registered by a fingerprint of its target's path, mode and content, with the line endings of text made equal, so the same change is evaluated once. Trimming keeps the Pareto elites, and ring migration copies the best accepted candidate of each island to the next one. A checkpoint loads only if it is exactly what `to_dict` writes |
| `controller.py` | AB-MCTS by Thompson sampling. On each island, a GEN arm (a new candidate from the baseline) competes with a CONT arm for each accepted candidate (refine it). The Beta posteriors start at the Jeffreys prior, and one seeded random generator draws, so a seed and a checkpoint repeat the choices. GigaEvo-style stoppers: wall clock, generations, plateau and budget |
| `evolution_workflow.py` | The CAO script workflow that joins the parts. It pins the source commit, scores each target diff alone on a clean checkout, and keeps one checkpoint per run. `cao workflow validate` passes it with one warning, `nondeterminism`, for the clock that the wall-clock stopper reads |
| `distiller.py` | Reduces an accepted patch, counts changed lines and tests the target diff again on a clean checkout |
| `sift.py` | Ranks targets with sparse Bradley-Terry comparisons and breaks ties among passing patches within the holdout noise margin |
| `evolution_judge.md` and `evolution_judge_codex.md` | Ask Claude Code and Codex to compare two files against one objective and submit a structured verdict through `workflow_return` |
| `review_gate.py` | Builds and checks local review evidence and requires a clean approval from every reviewer in the current workflow generation |
| `evolution_reviewer.md` and `evolution_reviewer_codex.md` | Forward the workflow run and step IDs to `cao-mcp-server` for Claude Code and Codex, respectively |
| `evolution_schedule_guard.py` | Allows a weekly run only on a due date with no checkpoint, staged diff or leftover patches |

Terms used above:

- A Pareto elite is an accepted candidate that no other accepted candidate of
  its island dominates, that is, none is at least as good on every objective
  and better on one; trimming uses the score as the only objective.
- Ring migration copies the best accepted candidate of each island to the next
  island, and that of the last island to the first, every `migrate_every`
  generations.
- AB-MCTS, adaptive branching Monte Carlo tree search
  ([arXiv:2503.04412](https://arxiv.org/abs/2503.04412)), decides at each step
  whether to make a new candidate (go wider) or to refine a good one (go deeper).
- Thompson sampling keeps a distribution of the possible reward of each choice,
  draws one value from each, and takes the choice with the highest draw.
- Each of these distributions is a Beta distribution that starts at the
  Jeffreys prior, Beta(0.5, 0.5), which assumes almost nothing about a choice.
- Inspirations, as in ShinkaEvolve, are up to two other accepted candidates of
  the island that the mutator prompt shows: the best one, and one from further
  down the ranking.
- GigaEvo-style stoppers end the run at the first limit that it reaches: wall
  clock, generations, a plateau without a better holdout score, or the budget.

`tests/fixture_target/` is a synthetic target. Its judges send only the inputs,
through a pipe, to the candidate's code, which runs in a child process and
returns answers. The judges compute the verdict themselves, so candidate code
cannot print it. Whether candidate code can read the judge files, and so the
expected answers, depends on your isolation: run as your user, it can (see
Limits). A candidate that memorises the public answers scores 1.0 on the public
evaluator but fails the hidden holdout. A real fix passes both. A candidate
that prints its own verdict scores 0.

The folder name has a hyphen, so it is not a Python package: put the folder on
`sys.path` and import the modules by name (`from state import BudgetLedger`).

## What it needs

- Python 3.11 or later, Git 2.36 or later (for `git worktree list --porcelain -z`), and [uv](https://docs.astral.sh/uv/) (set up as in [DEVELOPMENT.md](../../../DEVELOPMENT.md))
- Linux or macOS (the memory-limit test runs on Linux only)
- For the workflow: a running `cao-server`, and the profiles and providers that
  the inputs name (by default `reviewer` on `claude_code`, and `developer` on
  `claude_code` and `codex`)
- For the default review gate, install both reviewer profiles from the
  repository root. CAO must be able to launch its bundled `cao-mcp-server`.
  It looks next to its interpreter, then on `PATH`, and falls back to the
  Python module. The default reader must be able to fetch the CAO run view
  without authentication headers. Read [Limits](#limits) before using Codex.

  ```bash
  cao install examples/showcases/evolution-agent/evolution_reviewer.md --provider claude_code
  cao install examples/showcases/evolution-agent/evolution_reviewer_codex.md --provider codex
  ```

## How to run it

From the repository root:

```bash
uv run pytest examples/showcases/evolution-agent/tests -q --no-cov
```

A passing run ends with `N passed` and no failures or errors. Among the tests:

- the overfit candidate scores 1.0 on the public evaluator, and the holdout gate rejects it
- a candidate that prints a verdict of its own and exits scores 0
- a folder that takes a candidate's place is left in place, not deleted
- a workflow run skips a repeated diff without an eval call, bills a failed
  agent step its hold, rejects the overfit candidate and accepts the real fix
- a halt from CAO stops the run and bills the halted step nothing; after a
  crash, the resumed run bills the open hold once and sends the same prompt again
- a change to a judge or to a file beside the target fails the candidate, and
  the target diff is scored alone on a clean checkout of the pinned commit

## Run it as a CAO workflow

1. Start `cao-server`, and check that the profiles and providers that the
   inputs name exist. By default, the preflight agent is `reviewer` on
   `claude_code`, and the mutators are `developer` on `claude_code` and
   `codex`. Each provider must be a CAO `ProviderType`: one that is not, such
   as `mistral_vibe`, must be registered with CAO before a run can name it.
2. Make the source repo, and commit the target and the public judge in it. The
   run pins the commit at `HEAD` when it starts and works on that commit alone,
   so uncommitted edits in `repo_dir` do not count. For the fixture target, from
   the repository root:

   ```bash
   fixture="$PWD/examples/showcases/evolution-agent/tests/fixture_target"
   git init -q ~/src/target
   cp "$fixture/target.py" "$fixture/eval_public.py" ~/src/target/
   git -C ~/src/target add target.py eval_public.py
   git -C ~/src/target commit -qm "Add the target and its public judge"
   ```

   Do not put `eval_holdout.py` in the repo.
3. Put the holdout judge outside `repo_dir`. The run refuses a
   `holdout_eval_cmd` with an argument that names a path in `repo_dir` or in
   the pinned commit. The fixture's holdout judge loads the public judge from
   its own folder, so copy both:

   ```bash
   mkdir -p ~/evo/judges
   cp "$fixture/eval_holdout.py" "$fixture/eval_public.py" ~/evo/judges/
   ```
4. Install and check the script:

   ```bash
   mkdir -p ~/.aws/cli-agent-orchestrator/workflows
   install -m 0644 examples/showcases/evolution-agent/evolution_workflow.py \
     ~/.aws/cli-agent-orchestrator/workflows/evolution_workflow.py
   cao workflow validate ~/.aws/cli-agent-orchestrator/workflows/evolution_workflow.py
   ```

5. Start the run from the repository root. CAO runs a copy of the script from a
   scratch folder, so `kit_dir` names this folder, where the modules that the
   script imports are:

   ```bash
   cao workflow run evolution_workflow --run-id evo-1 --wait --json \
     --input kit_dir="$PWD/examples/showcases/evolution-agent" \
     --input repo_dir="$HOME/src/target" \
     --input work_base="$HOME/evo/evo-1/worktrees" \
     --input state_path="$HOME/evo/evo-1/state.json" \
     --input target_file=target.py \
     --input public_eval_cmd="python3 -I eval_public.py" \
     --input holdout_eval_cmd="python3 -I $HOME/evo/judges/eval_holdout.py" \
     --input max_usd=5.00 \
     --input attempt_hold_usd=0.25
   ```

   With `--wait --json`, the command prints the run result as JSON when the run
   ends. Its `output` field holds the run's summary; the plain result does not
   show it.
6. If CAO refuses the run because its plan needs approval, the message names a
   `plan_id`. CAO refuses a new or changed plan once. Approve it with
   `cao workflow approve <plan_id>`, and then start the run again.

The agents:

- The preflight agent, `preflight_agent` on `preflight_provider`, reads the
  target and the public evaluator in `repo_dir`, changes no file, and writes a
  brief. Its step is `idempotent`.
- The mutators, `mutator_agents` on `mutator_providers`, take turns by
  generation. Each works in its own checkout of the pinned commit. Its prompt
  holds the brief, the candidate that it refines (CONT), and up to two accepted
  candidates as inspirations. Its step is `manual`, because its checkout is
  gone after a crash.

How the run scores a candidate:

1. It checks the judge files in the mutator's checkout, and takes the diff of
   `target_file` alone. A change to a judge or to any other tracked file fails
   the candidate. Untracked and ignored files are left out.
2. It applies that diff to a clean checkout of the pinned commit. If the
   archive already holds the same target (path, mode and content, whatever its
   line endings), the candidate is a skipped repeat, with no eval call. A
   candidate that changes nothing is skipped too.
3. The public evaluator scores the clean checkout. If it passes, the holdout
   gate compares it with another clean checkout of the pinned commit.

The inputs:

- Lists are comma-separated strings. Write USD amounts with a decimal point:
  `--input` turns `5` into an integer, and these inputs are strings.
- `target_file` is a path in the repo, such as `target.py` or `pkg/mod.py`. The
  run removes `./` parts and repeated slashes, and refuses an empty, absolute
  or `..` path, or a folder, before any step.
- The run protects each file that `public_eval_cmd` names by a relative path
  that exists in the pinned commit, except `target_file`. It takes their
  digests from a clean checkout of that commit, and checks each checkout before
  it scores it. If the command names no such file, as `python3 -m judge` does,
  the run refuses to start: name the judge script, such as `eval_public.py`.
- The public score should lie in [0, 1]. It is the reward of the Thompson
  sampling, which clamps a score outside that range; the prompt tells the
  mutators the range.
- The run hashes each absolute file that `holdout_eval_cmd` names, such as the
  judge script, when it starts. The checkpoint keeps one digest of the command
  and those files, not their paths, so a resume refuses a changed judge. The
  run checks them again once per gate comparison, which runs the holdout judge
  6 times, 3 on each side: each argument must still resolve to the same file,
  with the same content.
- Each attempt is billed its whole `attempt_hold_usd`, as agent steps report no
  spend. A step that CAO replays, or refuses with a 409, is billed nothing.
  `max_usd` and `spent_usd` cover these mutator holds only: the one preflight
  step is not billed. `max_eval_calls` caps the public evaluator runs; a
  skipped repeat uses none.
- `wall_clock_s` is a soft limit: the run checks it before each generation, so
  a generation that started runs to its end. CAO stops a workflow script after
  8700 seconds (`WORKFLOW_SCRIPT_TIMEOUT`), whatever `wall_clock_s` says. Keep
  `wall_clock_s`, plus one generation, below that, so that the run ends with
  its summary.

The run keeps its files next to `state_path`:

- `state.json`: one checkpoint. It holds the run's identity (the CAO run id,
  the repo, the pinned commit, the target and the evaluators), the generation,
  the best holdout score, the budget ledger, the archive, the controller's
  posteriors and random state, the plateau count, and the accepted candidate
  whose diff waits to move to the patch folder. The run writes it atomically
  before each agent step, after each eval charge, and after each generation.
- `state.json.staged`: the diff of the candidate in scoring. Only an accepted
  diff moves to the patch folder, once the checkpoint of its generation names
  it, so a resume finishes a move that a crash cut off.
- `state.json.patches/<candidate>.diff`: the diff of `target_file` of each
  accepted candidate against the pinned commit. The run never deletes a file
  there. Apply one with `git -C <repo> apply <file>`.

A first run, one without `state.json`, refuses to start if
`state.json.patches` holds files or `state.json.staged` exists, as they may
belong to another run. Move them away, or use a new `state_path`.

The run's output is a summary: `stop_reason`, `generations`, `accepted_count`,
`skipped_dups`, `failed_count`, `best_score`, `eval_calls`, `spent_usd`,
`archive_size`, `providers_used` and `failure_causes`. `failure_causes` counts
the failed candidates by error type, such as `IntegrityError`. Each failed
candidate also keeps its error in the archive, and the run prints it to stderr.
The counts cover one drive of the workflow; the generations, eval calls, spend
and best score cover the whole run.

To go on after a crash:

1. Remove the checkouts that the crash left under `work_base`, locked. List
   them with `git -C <repo_dir> worktree list`, and remove each one with
   `git -C <repo_dir> worktree remove -f -f <work_base>/<name>`. A leftover
   candidate checkout fails the resumed attempt of that name, and a leftover
   `manifest` checkout stops the run before its first step.
2. Run `cao workflow resume evo-1`. The resumed run refuses a checkpoint of
   another CAO run, pinned commit, target or evaluator. It bills a hold that the
   crash left open, in full and once, and then makes the same choices again, so
   CAO replays the steps that ended.
3. If the mutator step of the interrupted generation had started, CAO halts at
   it. Decide with `--decide mutate_g<N>_i<K>=rerun` or `=skip`:
   - `rerun` if you want that attempt: the mutator works again in a new
     checkout, and the run bills it a new hold.
   - `skip` if the step ended before the crash and you do not want to pay
     again: CAO hands back the stored reply, the run bills nothing more, and it
     records the attempt as skipped, as its changes are gone.

The budget caps and islands come from the checkpoint. If the source repo's
`HEAD` moves during a run, the run stops: start a new run with a new
`state_path`.

## Optional SIFT triage and holdout tie-break

Use `sift.py` inside a CAO workflow. Install both judges from the repo root.

```bash
cao install examples/showcases/evolution-agent/evolution_judge.md --provider claude_code
cao install examples/showcases/evolution-agent/evolution_judge_codex.md --provider codex
```

Before search, rank 2–10 files. After search, use the decision that
`HoldoutGate.compare` returns for each patch. Pass `GateDecision.candidate_mean`
as its `holdout_mean` and `GateDecision.accepted` as its `passed` flag.
Use `GateDecision.baseline_mean` and `GateDecision.noise_margin` for
`baseline_mean` and `noise_margin`. The example assumes both decisions
share those two values.

```python
from pathlib import Path
from sift import tie_break, triage_targets

targets = [Path("parser.py"), Path("cache.py")]
rank = triage_targets(targets, "Where can we reduce allocations?")
target = targets[rank.order[0]] if rank.complete else None
patches = [(Path("a.diff"), 0.90, True), (Path("b.diff"), 0.89, True)]
winner = tie_break(
    baseline_mean=0.60,
    candidates=patches,
    noise_margin=0.02,
    objective="Prefer the simpler patch.",
)
```

Different providers judge each sampled pair in opposite orders. Each call uses
at most `max_queries` steps (default 30). At the default `900s` per step,
30 sequential steps can take `27000s`, exceeding CAO's `8700s` workflow
script timeout. Set `max_queries` and `timeout_s` together so that
`max_queries * timeout_s` leaves time for the rest of the workflow.

Bradley-Terry ranks valid reports. SIFT never replaces the holdout gate.
Only passing patches within the noise margin of the best passing mean
qualify. If none qualify or more than ten do, `tie_break` raises `ValueError`.
One qualifier or an incomplete panel keeps the mechanical winner.
Tied rankings favor the higher holdout mean, then the earlier input.
Codex runs with `--yolo`, so read-only access is prompt-only. No live judge
run has been verified.

## Distill, review, and schedule

The kit prepares local patches for a person to review and publish. The
reviewers run with their providers' permissions. `distill_patch` and
`run_review_gate` dispatch agent steps through the `cao_workflow` shim, so call
them from a CAO workflow script.

- `distiller.py`: `distill_patch` asks an agent (`developer` on `claude_code`,
  a `manual` step) to cut an accepted patch down to what its gain needs, in a
  checkout of the pinned commit. The diff of the target alone is replayed on a
  clean checkout and judged again. `passed_holdout` is true only if the public
  judge passes and the holdout gate accepts the diff as it accepts candidates:
  every holdout run passes, and the mean beats the pinned commit's by more than
  the noise margin. Use absolute paths for holdout files outside the repo.
  The distiller hashes them before the agent step and checks them before
  scoring the holdout. It refuses files inside the repo and relative paths
  that lead outside a checkout, such as `../../judges/eval_holdout.py`. `within_cap`
  tells whether the diff has at most `max_changed_lines` (400) changed lines,
  as `count_changed_code_lines` counts them. A change to another tracked file,
  or no change, fails closed. So does a replayed step, as after a `skip`
  decision on a resume: no agent edited the new checkout, so rerun
  `distill_patch`. CAO's 409 comes out even if a checkout's cleanup fails
  meanwhile. `repo_dir` does not change.
- `review_gate.py`:
  - **Evidence**: `build_local_review_evidence` writes `pr.json`,
    `changed_files.json` and `diff.patch` in the layout that
    [`pr_review.py`](../../../.github/pr-review/pr_review.py) loads. It commits
    the patch on the pinned commit into the source repo's object store, with no
    ref, so you can make a checkout of `head_sha` for the reviewers; `git gc`
    prunes that commit later. `html_url` only has the form that `pr_review.py`
    checks. The three files are staged beside the evidence folder and published
    with one rename, so a reader or a second writer finds the whole bundle
    or none.
  - **Reviewer setup**: `run_review_gate` runs `evolution_reviewer` on
    `claude_code` and `evolution_reviewer_codex` on `codex` as `idempotent`
    steps. [Install both profiles](#what-it-needs) so each provider forwards
    `CAO_WORKFLOW_RUN_ID` and `CAO_WORKFLOW_STEP_ID` to `cao-mcp-server`.
    Claude Code expands references in `env`. Codex inherits the variables named in
    `env_vars`. Reviewers submit the verdict only through `workflow_return` and
    reply in the terminal with only `done`. Each report must contain exactly
    `verdict`, `blocking_findings` and `summary` (up to 2,000 characters). Both
    profiles tell reviewers to leave all files unchanged. **On Codex this is a
    Soft, prompt-only restriction.** CAO starts Codex with `--yolo` for this
    profile. See [Limits](#limits). Before dispatch, the gate checks the PR
    metadata and requires a valid, non-empty file list and a non-empty diff.
    Each prompt includes `head_sha` and all three file digests.
  - **Step IDs and resume**: Each step ID includes a digest of the bundle path
    and contents so one run can review multiple patches. CAO stores each
    `workflow_return` report by run ID and step ID alone. A reviewer can submit
    an approval and then fail. Reusing its step ID on resume could give the next
    attempt that old approval. The gate includes `CAO_WORKFLOW_GENERATION` in
    each step ID. CAO advances the generation on every resume, so reviewers run
    again with new IDs. Within one generation the same bundle keeps its IDs for
    replay. Use a different `step_id_prefix` for another pass. If you set
    `attempt` explicitly, use the current generation (1 to 12 ASCII digits) and
    change it on every resume. The complete step ID must fit within
    64 characters.
  - **Verdict rules**: If the evidence changes or becomes unreadable during
    review, the gate raises `IntegrityError`. The prompt directs reviewers to
    treat the source and evidence as untrusted data. After all steps finish and
    the evidence passes the final check, the gate reads the CAO run view once.
    It matches each reviewer by step ID and checks the `workflow_return` report
    stored in `output_json`, even on replay. It ignores terminal text. If the
    run view cannot be read, the error stops the review. Only steps in
    `completed` or `completed_unvalidated` can supply a report. An incomplete
    step or a missing, dropped or invalid report counts as 1 blocking finding. A
    valid `changes_requested` report keeps its count, even 0. The gate requires
    at least one reviewer and approves only if every reviewer reports
    `"approve"` with 0 blocking findings. The gate refuses a `code-coach`
    reviewer or an empty provider or agent name before any step runs.
- `evolution-weekly.md` and `evolution_schedule_guard.py`: a CAO flow that runs
  the workflow every Sunday at 03:00, server local time, for local patches
  only. The schedule is `0 3 * * sun`, because CAO's APScheduler reads weekday
  `0` as Monday. The guard runs on dates 7 days apart from `ANCHOR`, by the
  local date. The guard skips a run if it finds a checkpoint, a staged diff,
  a non-empty patch folder or a failed lookup. It uses `EVOLUTION_STATE_PATH`
  in the `cao-server` environment or defaults to `~/evo/weekly/run/state.json`.
  It resolves relative overrides from `~/evo/weekly` and passes the same
  absolute path to the workflow. CAO drops the guard's stderr when it exits
  0, and logs only `Flow evolution-weekly: skipped (execute=false)`. To see
  why a due Sunday was skipped, run the guard by hand, with the server's
  `EVOLUTION_STATE_PATH` if it sets one. On any day, its stderr names what
  blocks the next due date:

  ```bash
  ~/.cao/flows/evolution_schedule_guard.py
  ```

### Review an accepted patch

Use this fragment inside a CAO workflow with the kit on `sys.path`. It uses
the fixture paths from `evo-1` above. Verify the checkpoint and judges first.
Replace `g0-i0.diff` with your accepted patch and use a fresh evidence folder.

```python
import os
import sys
from pathlib import Path

import strict_json
from cao_workflow import emit_output
from distiller import distill_patch
from evaluator import BoundedEvaluator, HoldoutGate
from integrity import EvaluatorManifest
from review_gate import build_local_review_evidence, run_review_gate
from worktree import WorktreeManager

root = Path.home() / "evo"
folder = root / "evo-1"
run = strict_json.loads((folder / "state.json").read_bytes())["run"]
repo, head, target = Path(run["repo"]), run["head"], run["target_file"]
work = folder / "worktrees"
winner = folder / "state.json.patches" / "g0-i0.diff"
public = BoundedEvaluator([sys.executable, "-I", "eval_public.py"], 30)
judge = root / "judges" / "eval_holdout.py"
gate = HoldoutGate(BoundedEvaluator([sys.executable, "-I", str(judge)], 30))

with WorktreeManager(repo, work) as trees:
    with trees.candidate("manifest", head) as clean:
        manifest = EvaluatorManifest(clean, ["eval_public.py"])
    result = distill_patch(repo, work, head, target, winner, public, gate, manifest)
    if not (result.within_cap and result.passed_holdout):
        raise RuntimeError(result.notes)
    patch = folder / "distilled.diff"
    patch.write_bytes(os.fsencode(result.distilled_diff))
    evidence = build_local_review_evidence(repo, head, patch, target, folder / "review")
    head_sha = strict_json.loads((evidence / "pr.json").read_bytes())["head_sha"]
    with trees.candidate("review", head_sha) as source:
        review = run_review_gate(evidence, source)
emit_output({"approved": review.approved, "blocking_findings": review.blocking_findings})
```

### Set up the weekly schedule

The flow's agent may start the command, but CAO refuses a workflow plan that has
no approval. CAO does not check who approved it: by default, only text tells the
agent not to approve a plan (see [Limits](#limits)). The plan covers the main
script, its inputs, the working directory and the installed agent profiles. For
an input path such as `kit_dir`, it covers only the path, not the files there.
So approve the exact weekly plan once, before the first Sunday:

1. Edit the paths in the command of `evolution-weekly.md` for your setup, and
   `ANCHOR` or `STATE_PATH` in the guard if you need to. Install the agent
   profiles you use before approval, including [both reviewer profiles](#what-it-needs)
   if you use the default review gate. Changing the installed profiles
   changes every plan.
2. Make the working directory of the command, and keep it. CAO identifies a
   folder outside git by its path, device and inode, so a moved or new folder
   can make a new plan:

   ```bash
   mkdir -p ~/evo/weekly
   ```

3. Run the weekly command once by hand, exactly as the flow runs it, with a
   new run ID and the guard's state path:

   ```bash
   cao workflow run evolution_workflow --run-id weekly-setup --wait --json \
     --working-directory "$HOME/evo/weekly" \
     --input kit_dir="$HOME/cli-agent-orchestrator/examples/showcases/evolution-agent" \
     --input repo_dir="$HOME/src/target" \
     --input work_base="$HOME/evo/weekly/run/worktrees" \
     --input state_path="$HOME/evo/weekly/run/state.json" \
     --input target_file=target.py \
     --input public_eval_cmd="python3 -I eval_public.py" \
     --input holdout_eval_cmd="python3 -I $HOME/evo/judges/eval_holdout.py" \
     --input max_usd=5.00 \
     --input attempt_hold_usd=0.25
   ```

   CAO refuses the new plan and prints its `plan_id` (`plan-v2:<digest>`).
   If CAO starts the run instead, as when approval is off, let it end, and do
   step 6 before the next Sunday.
4. Approve the plan: `cao workflow approve <plan_id>`.
5. Copy both flow files to one folder, and register the flow. CAO runs
   `./evolution_schedule_guard.py` from the folder of the flow file, so the
   guard must be there and executable:

   ```bash
   mkdir -p ~/.cao/flows
   install -m 0755 examples/showcases/evolution-agent/evolution_schedule_guard.py \
     ~/.cao/flows/evolution_schedule_guard.py
   install -m 0644 examples/showcases/evolution-agent/evolution-weekly.md \
     ~/.cao/flows/evolution-weekly.md
   cao schedule add ~/.cao/flows/evolution-weekly.md
   ```

   `cao flow add` is a deprecated alias of `cao schedule add`. `cao-server` must
   run for the flow to fire. If CAO refuses a scheduled run, the flow's agent
   reports the `plan_id` and stops. Approve it as in step 4 only if you expect
   the change.
6. Check `cao workflow status <run-id>` first. A run that is still going can show
   no open hold between steps, so the guard cannot tell whether it ended. After
   it ends, review the patches. Remove any checkout that the run left: see
   step 1 of "To go on after a crash" in
   [Run it as a CAO workflow](#run-it-as-a-cao-workflow). Then move the whole
   `~/evo/weekly/run/` folder, but keep `~/evo/weekly` itself. The next due
   Sunday then starts a fresh run.

## What the caller must do

- Take an `EvaluatorManifest` from a trusted tree, such as a clean checkout of
  the source commit, before any candidate runs, and call `verify(checkout)`
  right before each run that scores a candidate.
- Use `WorktreeManager` in a `with` block, or call `close()` once every candidate
  is removed. The manager holds its base folder open until then.
- Write each evaluator as the fixture judges are written: the verdict comes from
  the evaluator's own process, never from candidate code.
- Give candidate code no storage that outlives a run. It sees the holdout inputs
  while it is judged, and could fit later answers to them.
- Treat a `WorktreeError` from `candidate()` as a failed candidate. The check of
  the source repo's branch, `HEAD` and remotes reports a change. It does not undo
  it: refs and config are shared with every candidate.

## Limits

- The supplied `evolution_reviewer_codex` profile sets no `codexProfile`. CAO
  launches Codex with `--yolo`, which bypasses sandboxing and approvals.
  Its read-only rule is [Soft](../../../docs/tool-restrictions.md) and
  prompt-only. Codex can run commands and write files as your user. If you
  need enforcement, isolate the reviewer or use a provider with hard tool
  restrictions, for example `reviewers=(("claude_code", "evolution_reviewer"),)`.
- Plan approval does not stop the flow's agent from approving a plan itself.
  With API authentication off, which is the default, any local process can run
  `cao workflow approve`. Only the prompt and CAO's refusal message forbid it. A
  shared `CAO_AUTH_LOCAL_TOKEN` does not stop the flow's agent, because the
  agent needs that token to start the run, and the token grants every scope. To
  refuse such an approval at the API, use an identity provider and an agent
  token without `cao:admin`. See
  [What an approval does not cover](../../../docs/workflows.md#what-an-approval-does-not-cover).
- This is not a sandbox. Candidate code runs as your user, so it can read your
  files, the hidden holdout's answers included, and signal your processes. For
  real isolation, run candidates as another user or in a container.
- The evaluator's environment drops the listed credential variables only. Other
  secrets in the environment or in files stay readable.
- Candidates share the source repo's `.git` folder, and a candidate can add hooks
  or config there. The manager's git commands run no hooks, fsmonitor, pager, ssh
  command or filter driver, and get only `PATH`, `HOME`, `LANG` and `LC_ALL` from
  your environment. Git commands that you run in that repo yourself run all of it,
  with your whole environment.
- Filter drivers of your own, such as Git LFS, do not run in candidate checkouts
  either. Such files stay as git stores them, for example as LFS pointer files.
- Agents run as your user, so they can read the checkpoint, the holdout scores
  of past candidates included, and could use them to fit later candidates to
  the holdout.
- The run hashes only the files that `holdout_eval_cmd` names, and checks them
  once per gate comparison, not before each of its 6 judge runs. A file that
  the judge loads itself, such as the `eval_public.py` next to the fixture's
  holdout judge, is not checked.
- The preflight agent reads `repo_dir` as it is, uncommitted edits included.
  The mutators and the judges see only the pinned commit.
- After a hard crash (the process killed), checkouts stay under `work_base`,
  locked. Remove them before you resume, as step 1 of the resume says.
- A resume never restores an agent's changes. CAO replays the reply of a mutator
  step that ended, but the changes were in a checkout that is gone, so the run
  records that attempt as skipped.

## Clean up

The tests work in pytest's temporary folders. A workflow run removes each
candidate checkout when its attempt ends. Delete the folders of `state_path` and
`work_base` when you no longer need the run's state and patches.
