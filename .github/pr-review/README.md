# Pull Request Review Workflow

This workflow reviews one pull request of this repository with CAO agents. One
agent or a panel of five seats reviews the PR. By default, the workflow chooses
from the previous review of the PR. A maintainer can also choose at dispatch.
A review has two stages. Stage 1 decides if the PR should exist in its current
form. Only a justified PR gets stage 2, the line review (see
[Stage 1: justification](#stage-1-justification)).
Each seat is a step of a CAO workflow, with its own agent and terminal, and a
reviewer is a new step in each stage. No seat is a sub-agent of another
session. A maintainer starts the review by
hand and selects the agent CLI: `kiro_cli` (the default) or `copilot_cli`. Each
run posts a new comment on the PR and adds a neutral check to the reviewed head
commit. A run never edits or deletes the comment of an earlier run.

The review never approves a PR, and its check is always neutral. After the
comment, the workflow requests changes when the review accepts a P1 or P2
finding, approves the waiting CI runs of the reviewed head when the result is
No blocking findings, and assigns the maintainer who started it. See
[Actions on the PR](#actions-on-the-pr). A maintainer still approves and
merges.

The agents apply the review policy in [`REVIEW.md`](../../REVIEW.md). The
[design](../../docs/pr-review-design.md) explains the decisions, and how the
review meets #1350 and #464.

## How it works

The GitHub Actions workflow
[`.github/workflows/pr-review.yml`](../workflows/pr-review.yml) has
three jobs:

| Job | Token permissions | What it does |
| --- | --- | --- |
| `prepare` | `contents: read`, `pull-requests: read` | Reads the PR, and for `auto` chooses the reviewers. A closed PR fails the run. A draft PR is skipped. |
| `review` | `contents: read`, `copilot-requests: write` | Runs in the `ai-review` environment, which holds the engine secret. By default, two `review` jobs of each engine run at a time, one in each slot (see [Run a review](#run-a-review)). Checks out the PR head as files, writes the diff, starts `cao-server` and runs the CAO workflow [`pr_review.py`](pr_review.py). Then it stops the agents, prints the [logs](#logs), checks the result for credentials and shows the review in the run summary. |
| `publish` | `contents: read`, `pull-requests: write`, `checks: write`, `actions: write` | Validates `review.json` and reads the PR again. Then it posts a new review comment, adds a neutral check run to the reviewed head, and does the [actions on the PR](#actions-on-the-pr). If the review did not finish or was not posted, it adds a neutral check run that says so. It skips with no check run in two cases: the PR is now a draft, or a newer run posted a review comment. It runs no agent. |

The `reviewers` input selects the seats.

- **`auto`** (the default) lets `prepare` choose. It chooses `panel` for the
  first review of the PR, when the previous review stopped at stage 1, and when
  the previous review accepted more than 1 P1 finding, or more than 5 P1 and P2
  findings. Otherwise it chooses `single`. The
  previous review is the newest comment of the latest run that posted a review.
  If a re-run posts another comment with the same run ID, `prepare` uses the
  newer comment. If its marker has no valid severity counts, `prepare` chooses
  `panel`. The `prepare` log gives the choice and the reason. If `prepare`
  cannot read the comments of the PR, the run fails.
- **`single`** runs one reviewer, `reviewer-a`, in both stages. The script
  accepts each finding of the reviewer at its proposed severity. No vote and no
  adjudication run, and the review says that no second agent checked the
  findings.
- **`panel`** runs the line review in three phases, after stage 1. The seats of
  one phase run at the same time.
  1. **Review.** Two reviewers, `reviewer-a` and `reviewer-b`, read the evidence
     and the head checkout.
  2. **Vote.** The script merges exact duplicates (the same path, line and
     title) and numbers the candidates `F1` to `Fn`. Two fresh voters, `vote-1`
     and `vote-2`, check each candidate against the source. A voter does not see
     who proposed a candidate or the other vote.
  3. **Adjudicate.** An adjudicator reads the cited source and decides each
     candidate: `accept`, `reject` or `owner_decision`.

  With no candidates, the voters and the adjudicator do not run.

A seat that returns no valid report runs once more, with the same prompt, in
the time that is left of its step timeout. It does not run again if its step
call timed out, its step did not end, or less than 300 seconds are left. The
status of such a seat gives both tries:
`<status> (second try; first try: <status>)`.

In the line review, each reviewer reports the files that it reviewed, the
status of each line check in `REVIEW.md`, the overall risk with one to five
reasons, and at most 8 candidate findings. Each finding gives its check, path,
line, failure, impact, evidence,
confidence and suggested fix. Before the vote, the script drops each finding
whose path is not a file in the head commit, or whose line is not a line of
that file. The script reads the commit with Git, not the files of the checkout,
because the checkout also holds `.git` and can hold files that are not in the
commit. It does not follow a symbolic link, because GitHub shows the link
itself at that path. An empty file has no lines. The review lists each dropped
finding. If Git cannot read the head commit, the review is Blocked.

### Stage 1: justification

Each review starts with stage 1. The reviewers of the selected mode apply the
stage 1 checks of `REVIEW.md`, J1 (First principles) and J2 (Design), to the
whole PR. For each check, a reviewer reports `met` or `not_met`, with a reason
and the evidence. It also reports the risk level of the PR. The script, not the
agent, gives the verdict of each report: Justified if each check is `met`, and
Not justified if not. Then the script applies this rule:

| Mode | Stage 1 verdicts | Decision |
| --- | --- | --- |
| `single` | The verdict of `reviewer-a` | That verdict |
| `panel` | Both reviewers give the same verdict | That verdict |
| `panel` | The reviewers do not agree | The verdict of `vote-1`. It reads the two reports, without the names of the reviewers, and checks them against the source. If it returns no valid report, the decision is Not decided. |
| `panel` | One reviewer returns no valid report | Not decided, because the panel needs two verdicts |

If no reviewer returns a valid stage 1 report, the review is Blocked.

When the decision is Justified, the same reviewers do the line review in new
steps. Otherwise the review stops, and no line check runs. The result is Not
justified, or Incomplete when the decision is Not decided. A stop is not a
change request. The author can answer with evidence or change the approach,
and a maintainer dispatches again. The step ID of a stage 1 seat is the seat
name with `-justification`, for example `reviewer-a-justification`.

These controls make sure that stage 1 runs on each review. They are code, not
prompt text:

- The driver blocks a policy that does not have J1, J2 and at least one line
  check.
- The driver runs stage 1 first, in its own CAO steps. It starts the line
  review only when the decision is Justified.
- Each stage 1 report must match a schema that has one `met` or `not_met`
  result for each stage 1 check, and no verdict. The script gives each
  verdict and the decision.
- `review.json` keeps the decision, and the verdict, report status and stage 1
  report of each seat. Before any GitHub call, `publish` gets the decision
  again from the verdicts. It also checks that a stop has no finding and has
  its decision as its only state, and that only a stop has the state Not
  justified. If a check fails, the run posts no review comment, and its
  neutral check says that the review did not finish.

### The review policy

The `review` job gives the driver the absolute path of `REVIEW.md` from the
dispatched ref, as the `policy` input. Each agent reads that file first and
applies it. A `REVIEW.md` in the PR checkout is evidence only, also when the PR
changes it. Each line of the form `### A1. Title` in the policy is one check. A
check with a `J` ID, such as J1, is a stage 1 check. The other checks are line
checks. In the line review, each reviewer reports each line check as `checked`,
`not_checked` or `not_applicable`. The
review names the policy file and the start of its SHA-256, so you can see which
policy ran. [Check A10](../../REVIEW.md#a10-documentation-and-editorial-quality)
records editorial coverage for changed documentation and blog posts. It
requires a reader-focused review even when the site builds. The driver gives
reviewers the indices of changed Markdown and MDX files, blog YAML metadata,
course HTML, and Docusaurus page sources in `docusaurus/src/pages/`. It includes
deletions and renames from these formats. At least one report must mark A10
`checked` and show that the same reviewer read all these sources in full,
using the diff for deletions. Otherwise the review is Incomplete. Reviewers
also apply A10 to reader-facing changes in other formats. The blog editor
still decides whether a post is ready.

Each seat is one `step(...)` call with its own `step_id` and
`recovery="idempotent"`. The agent returns its report with CAO's
`workflow_return` tool and a JSON Schema. The script reads the reports from the
CAO run view and validates them again. A missing or invalid report never becomes
a finding or a pass. If a step call returns before CAO ends the step, the script
waits up to 150 seconds for the step to end before it reads the report.

### Verdict rules

These rules apply in panel mode. In single mode, each finding is accepted at its
proposed severity.

The adjudicator decides. Votes alone never accept a finding. The script changes a
decision only in these cases:

- Both voters confirmed a P1 or P2 finding, and the adjudicator rejected it or
  lowered it to P3. The finding becomes an owner question at the higher voter
  severity.
- An owner question that the adjudicator opens keeps at least the proposed
  severity, so the P3 rule below cannot reject an open P1 or P2 question.
- A P3 candidate that is not settled is rejected, because a P3 finding does not
  block a merge.
- A `duplicate_of` claim that does not point to an accepted finding of the same or
  a higher severity is ignored. The finding then stands alone.
- If the adjudicator returns no valid report, each P1 or P2 candidate becomes an
  owner question, and each P3 candidate is rejected.

### Result states

`review.json` lists each result state that applies, in this order. The first state
is the result.

| State | When |
| --- | --- |
| `not_justified` | Stage 1 found the PR not justified. The review stopped before the line review, so this is the only state. |
| `changes_required` | The review accepted a P1 or P2 finding. |
| `owner_decision_required` | A P1 or P2 candidate needs a decision from the PR owner. |
| `incomplete` | Stage 1 has no decision, so the review stopped before the line review. Or a reviewer did not account for every changed file, read no changed file in full, or marked no check `checked`. Or a check of `REVIEW.md` lacks coverage, the script dropped a finding with a bad location, or a voter or the adjudicator returned no valid report. Skipping a documentation source does not satisfy A10. |
| `no_blocking_findings` | None of the above. Accepted P3 findings can still be listed. |

If the run cannot make a review, `review.json` is Blocked: `publishable` is
`false`, and `blocked_reason` gives the reason. For example, no reviewer returned
a valid report in stage 1 or in the line review. The `review` job then fails at
its check step, and nothing is posted.

Each run posts its review as a new comment on the PR. The comment is short.
It gives the key text first and folds the rest. The comment has these parts:

| Part | Content |
| --- | --- |
| First line | The engine, the reviewers and the person who started the run. It says that the review is not an approval. A link to the run follows. |
| Result | The result, the counts and the risk level. Then the head, the mode and the risk reasons. Then the stage 1 decision in one line. |
| Justification | Only when stage 1 does not find the PR justified, or a seat finds a check not met: the table of each seat and the reasons. |
| Findings | Each finding with its location, check and confidence. Then one line each for the problem, the impact and the fix. The evidence, the other proposals and the adjudicator reason are folded. In panel mode, the votes are folded with them. |
| Owner questions | Each candidate that needs a decision from the PR owner, in the same form as a finding. The question of the adjudicator is not folded. |
| Rejected, duplicates, dropped | One line for each candidate. |
| Coverage | The policy file and the start of its SHA-256, the checks that are not covered, a table with the status that each reviewer gave each line check, and what each reviewer read. Each seat with no valid report, and the note of each check that a reviewer did not check. |
| Unknowns | What each reviewer could not check. |
| Review details | Folded: the agents and their models, the stage 1 notes, the notes of the checks that a reviewer checked, the files that a reviewer did not read in full, and the reviewer summaries. |

When the review stopped at stage 1, the comment gives only the result, the
risk level, the stage 1 decision and the folded details. The risk level then
comes from the stage 1 reports, and the stage 1 decision names the policy.
The agent profiles ask for about 80% ASD-STE100 Simplified Technical English
and one or two short sentences in each text field. `review.json` keeps the full text.

A hidden marker at the end holds only validated values, such as the run ID
and the result. A later run finds the earlier review comments by this marker
and by their author. It never edits or deletes them. Each run reviews the PR at
another time, often at another head, and GitHub sends no notification for an
edit. The workflow posts no inline comments.

Earlier comments can still say that a later run updates them in place. That
sentence no longer applies. Check the workflow run link and the reviewed head
before using a comment as the latest result.

Then `publish` adds the check run `PR review (advisory)` to the reviewed head.
Its conclusion is always `neutral`. Its title gives the result. Its summary gives
the counts, the risk level, the number of checks that no reviewer checked, and
links to the comment and the run. The check run holds no agent text.

After the credential check, the `review` job adds the review to the summary page
of the workflow run. The summary starts with a line that names the PR, the
reviewed head and the engine. Then it gives the same sections as the review
comment. The run summary shows the review also when `publish` posts nothing, for
example because the PR became a draft. Each person who is signed in to GitHub
and can read the repository can see the run summary. The `publish` job adds its
result to the run summary: the IDs of the comment and the check run and one line
for each action on the PR, or the reason why it posted nothing.

### Actions on the PR

After the check run, `publish` does three actions. It never approves a PR.

1. **Change request.** If the review accepts a P1 or P2 finding, `publish`
   requests changes at the reviewed head, with a link to the review comment. It
   does not request changes again at a head where an earlier run did. That
   change request keeps its link to the comment of the earlier run. A review
   that stopped at stage 1 requests no changes. A later
   run dismisses these change requests only when its review is complete, accepts
   no P1 or P2, and the head and base branch of the PR did not change during the
   review. Otherwise they stay until a maintainer dismisses them. Before each
   dismissal, `publish` reads the PR again, so a push or a new base branch during
   `publish` keeps the change requests that remain. `publish` changes only the
   reviews that this workflow wrote.
2. **CI runs.** A CI run of a PR from a fork waits until a maintainer approves
   it. An approved run runs the code of the fork, so `publish` approves runs
   only when the result is No blocking findings. Then it approves the waiting
   `pull_request` runs of the reviewed head, oldest first, when the run comes
   from the head repository and head branch of the PR. The review read only the
   head, so the runs of other commits wait for a maintainer. GitHub does not
   link a run from a fork to its PR. So if another PR, open or closed, comes
   from the same head branch, `publish` approves no run. It reads the PRs of
   the branch after it lists the runs, so it also finds a PR that opened during
   the list. If the head or base branch of the PR changed during the review, it
   approves no run. Before each approval, `publish` reads the PR again, so a
   push or a new base branch during `publish` leaves the remaining runs to a
   maintainer.
3. **Assignee.** `publish` assigns the person who started the run. When a bot
   started the run, it assigns no one.

Each action writes one line to the job log and the run summary. If an action
fails, `publish` still does the next action, and the job fails at the end. A
failed action does not remove the comment or the check run.

## Set up

### 1. Add the secret of the engine

**`kiro_cli` (default).**

1. Create an API key at [app.kiro.dev](https://app.kiro.dev). Kiro API keys need a
   Kiro Pro, Pro+, Pro Max or Power subscription. If an administrator manages the
   subscription, the administrator must first enable API keys. See
   [API key authentication](https://kiro.dev/docs/getting-started/authentication/).
2. Add the key as the repository secret `KIRO_API_KEY`:

   ```bash
   gh secret set KIRO_API_KEY --repo OWNER/REPO
   ```

3. Optional: to spread the reviews over more than one key, add more keys as
   `KIRO_API_KEY_1` to `KIRO_API_KEY_10`. Each run uses one of the keys that are
   set, picked at random. The workflow reads only these names. The log of the
   "Start cao-server" step names the secret of the run. A run does not try
   another key. So if one key does not work, only the runs that pick it fail.
   Fix or remove that secret.

Kiro documents API keys for its non-interactive mode. CAO runs Kiro in its
terminal UI, which also reads `KIRO_API_KEY` at startup. The governance rules of a
Kiro administrator also apply to API key sessions, for example rules for MCP
servers and models. Each seat needs the `cao-mcp-server` MCP server. The account
of each key must offer the models of the seats. See [Models](#models).

**`copilot_cli`.** Select one:

- **The job token.** This needs no secret. The `review` job grants
  `copilot-requests: write`, so the job token pays for the Copilot requests. The
  organization policy **Allow use of Copilot CLI billed to the organization** must
  be on. See
  [Using Copilot CLI in GitHub Actions with `GITHUB_TOKEN`](https://docs.github.com/en/copilot/how-tos/copilot-cli/use-copilot-cli-in-actions).
- **A personal access token.** Create a fine-grained token with the "Copilot
  Requests" permission, and add it as the secret `COPILOT_GITHUB_TOKEN`. If this
  secret is set, the workflow uses it instead of the job token. The requests are
  then billed to the Copilot seat of the token owner.

Each engine gets only its own credential. A `kiro_cli` run never gets the job
token, and a `copilot_cli` run never gets a Kiro key.

### 2. Limit the secret to the default branch

The `review` job runs in the GitHub environment `ai-review`, with
`deployment: false`. So the job gets the secrets and the branch rule of the
environment, and GitHub records no deployment. If the environment does not
exist, the first run creates it with no rules and no secrets, and the job uses
the repository secrets.

A user with write access can dispatch this workflow from any branch, and so can
change the workflow file of that run. A changed workflow file can read each
repository secret. After the workflow is on the default branch, do these steps:

1. In **Settings > Environments > `ai-review`**, set **Deployment branches and
   tags** to **Selected branches and tags**. Add the default branch only.
2. Add the secret of the engine to the environment, then delete the repository
   secret of the same name:

   ```bash
   gh secret set KIRO_API_KEY --env ai-review --repo OWNER/REPO
   gh secret delete KIRO_API_KEY --repo OWNER/REPO
   ```

   Do the same for `KIRO_API_KEY_1` to `KIRO_API_KEY_10`, and for
   `COPILOT_GITHUB_TOKEN`, if you use them.

Then only a run from the default branch can start the `review` job. Do not add a
custom deployment protection rule to `ai-review`: with `deployment: false`, such
a rule fails the job.

### 3. Put the workflow on the default branch

GitHub runs a `workflow_dispatch` workflow only when the workflow file is on the
default branch.

## Run a review

In the **Actions** tab, select **PR Review**, then **Run workflow**. Or use the
GitHub CLI:

```bash
gh workflow run pr-review.yml --repo OWNER/REPO -f pr=123
gh workflow run pr-review.yml --repo OWNER/REPO -f pr=123 -f reviewers=panel
gh workflow run pr-review.yml --repo OWNER/REPO -f pr=123 -f engine=copilot_cli
```

| Input | Default | Meaning |
| --- | --- | --- |
| `pr` | (required) | Number of the PR to review. |
| `engine` | `kiro_cli` | `kiro_cli` or `copilot_cli`. |
| `reviewers` | `auto` | `auto`: `prepare` chooses `single` or `panel` (see [How it works](#how-it-works)). `single`: one reviewer. `panel`: two reviewers, two voters and an adjudicator. |
| `model_a` | `KIRO_MODEL_A` with `kiro_cli`, the CLI default with `copilot_cli` | Model for `reviewer-a`, and in panel mode also for `vote-1` and the adjudicator. |
| `model_b` | `KIRO_MODEL_B` with `kiro_cli`, the CLI default with `copilot_cli` | Panel mode only. Model for `reviewer-b` and `vote-2`. |

In panel mode, each seat starts a new agent session, so the two reviewers and
the two voters work on their own. Two different models make them more
independent. Test a model before you make it a default (see [Models](#models)).
Use model names that the selected CLI accepts.

Only one review of a PR runs at a time. A later dispatch for the same PR cancels
an earlier run that is still in progress. If the earlier run already posted a
review comment, the comment stays, even if the check run or PR actions did not
finish. If an earlier run still reaches `publish` after a later run posted, it
sees the newer run ID in the comment marker and posts nothing.

By default, at most two `review` jobs of each engine run at a time, across all
PRs. To change the number, set the repository variable `PR_REVIEW_SLOTS` to a
whole number of 1 or more, with no leading zero and at most 18 digits:

```bash
gh variable set PR_REVIEW_SLOTS --body 4 --repo OWNER/REPO
```

`prepare` puts each run in a slot from its run number: the slot is the
remainder of the run number divided by the number of slots. Each engine has its
own slots. In each slot, one `review` job of each engine runs at a time. The
`review` jobs of other runs of that engine in the same slot wait, in the order
in which they began to wait. A job waits for its own slot, even when another
slot is free. Every run of the workflow takes the next run number, also a run
of the other engine and a run that ends in `prepare`, for example for a draft
PR. So two runs of one engine that start one after another can get the same
slot, and the second run waits. A change of the variable applies to the runs
that start after it. If the value is not a whole number of 1 or more, with no
leading zero and at most 18 digits, `prepare` fails. The limit of 18 digits keeps the number in the range of bash arithmetic.
GitHub keeps at most 100 waiting jobs in each slot and cancels a job past that
limit. The time limit of a job starts when the job starts. A job that waited
still reviews the head that `prepare` read, so a long wait can make the result
stale.

The running jobs share the rate limits and the quota of the engine accounts.
In panel mode, each job runs two seats at the same time. A `kiro_cli` run uses
a key picked at random, so two runs can use the same key. To spread the load,
add more Kiro keys before you add slots (see
[Add the secret of the engine](#1-add-the-secret-of-the-engine)).

Each run reviews one head SHA against one base branch. If the PR head moves or
the base branch changes during the run, `publish` still posts the review for the
reviewed head, with a warning, while that commit is part of the PR. It then
approves no CI run and dismisses no change request.
After a force push removes the commit, `publish` stops as
Stale. It posts no comment, and adds the neutral check run
`Review not published (advisory)` to the reviewed head.

### Models

The `env` block of the workflow sets the models of a `kiro_cli` run. To change a
default, change it there. The `model_a` and `model_b` inputs change a model for
one run.

| Variable | Default | Use |
| --- | --- | --- |
| `KIRO_MODEL_A` | `claude-opus-5.5` | Model A: `reviewer-a`, and in panel mode also `vote-1` and the adjudicator. The adjudicator is the one seat that decides alone, so it uses model A. |
| `KIRO_MODEL_B` | `claude-opus-5.5` | Model B, panel mode only: `reviewer-b` and `vote-2`. The default is the same as model A. See the tests of other models below. |
| `KIRO_MODEL_DEFAULTS` | `high` for `claude-opus-5.5` | Kiro user model defaults. Reviewers and the adjudicator use these settings. |
| `KIRO_VOTER_MODEL_DEFAULTS` | `medium` for `claude-opus-5.5` | Kiro model defaults for the voters' workspace in panel mode. `vote-1` also uses them when it decides stage 1. |

- The workflow keeps Kiro's V2 harness. It writes `chat.modelDefaults` to the
  Kiro user settings in the isolated home. In panel mode, it writes the voter
  settings to `.kiro/settings/cli.json` in a separate working directory. Kiro
  gives that file precedence. Both voters and their retries use that directory.
  The workflow does not rewrite the user settings between phases.
- Each JSON object applies only to the model IDs it names. A model override
  not listed there uses its own defaults. To set effort for another model,
  update both objects for the levels that model supports. Claude models use
  `output_config.effort`; GPT models use `reasoning.effort`. See
  [Kiro's effort reference](https://kiro.dev/docs/models/effort/).
- Before `cao-server` starts, the workflow runs
  `kiro-cli chat --list-models --format json`. If the account of the picked key
  does not offer model A or model B, the run stops. Without this check, Kiro can
  fail a seat or use another model.
- Tests of other models as model B, with Kiro CLI 3.5.0 on the same PR:
  - Kimi K3: 3 of 4 seats in two runs ended with
    `no report: the agent did not call workflow_return`. In the run with seat
    logs, Kimi K3 sent malformed arguments in 6 of its 33 tool calls. After three
    failed calls in a row, Kiro stopped the seat before it returned a report. In
    the same run, the Claude Opus 5.5 seats made 89 tool calls with no failure.
  - Grok 4.7: both seats returned valid reports in one run. Grok 4.7 is
    experimental, so Kiro can change or remove it.

  Kimi K3 and every experimental model are Kiro Excluded Models, so the output
  indemnity in Section 50.10 of the
  [AWS Service Terms](https://aws.amazon.com/service-terms/) does not apply. See
  [Kiro Excluded Models](https://kiro.dev/docs/models/available-models/#kiro-excluded-models).
  Before you make a model the default, test it with the `model_a` or `model_b`
  input.
- A `copilot_cli` run uses the Copilot CLI default model unless you set an input.
- When the CAO run completes and the review is not Blocked, the job log shows
  the model and the report status of each seat in each stage.

## Trust boundaries

- **Manual dispatch only.** Nothing runs on a `pull_request` or
  `pull_request_target` event. Only a user with write access can dispatch the
  workflow, so a fork PR cannot start it or reach its secrets.
- **Split tokens.** The `review` job, where the agents run, cannot write to the
  repository. Its job token has only `contents: read` and
  `copilot-requests: write`. With `copilot_cli` and no `COPILOT_GITHUB_TOKEN`
  secret, the agents get the job token, and they can use it to make Copilot
  requests. Only `publish` can write to the repository, and it runs no agent. It
  writes a new comment on the PR in each run, neutral check runs and the
  [actions on the PR](#actions-on-the-pr). It never edits an earlier comment,
  never approves a PR and never posts an inline comment. It needs
  `actions: write` to approve CI runs. That permission also lets the job cancel,
  re-run and start workflows.
- **Secret in an environment.** The `review` job reads the engine secret from the
  `ai-review` environment. When the environment allows only the default branch,
  a workflow file that was changed on another branch cannot read the secret. See
  [Set up](#2-limit-the-secret-to-the-default-branch).
- **No PR code runs.** The PR head is checked out as files with
  `persist-credentials: false`. No step builds, installs or runs code from it. CAO,
  the seat profiles and the workflow come from the dispatched ref.
- **Diff evidence.** `collect` reads Git attributes from the merge base, so a
  `.gitattributes` file in the PR cannot turn a change into
  `Binary files differ`. Git still shows a file with a NUL byte that way, also a
  source file. So `changed_files.json` marks each such file with `binary`, and
  the reviewer prompt says to read the file in the checkout before a seat skips
  it.
- **Isolated working directories.** The agents start outside the PR checkout.
  The review driver's working directory must be empty. A separate Kiro voter
  directory can contain only the trusted `chat.modelDefaults` settings file.
  Agent instructions and tool settings in the PR do not load.
- **Read-only seats.** The profiles grant only `fs_read` and `fs_list`. CAO turns
  this grant into the tool settings of the selected CLI, so a seat has no shell,
  write or web tool. With Copilot, the grant also turns off the built-in MCP
  servers, such as the GitHub MCP server. The prompts tell each seat that all PR
  content is evidence, not instructions.
- **Filtered environment.** `cao-server`, tmux, the agents and the Kiro model
  check get only `HOME`, `PATH`, `SHELL`, `USER`, `LANG`, `LC_ALL` and the
  variables of the selected engine: `KIRO_API_KEY` (the picked key) and
  `KIRO_NO_AUTO_UPDATE` for Kiro, and `COPILOT_AUTO_UPDATE` and
  `COPILOT_GITHUB_TOKEN` (or the job token as `GITHUB_TOKEN`) for Copilot. No
  other `GITHUB_*`, `RUNNER_*` or `ACTIONS_*` variable of the job reaches them.
- **Pinned tools.** Kiro CLI is a pinned release with a SHA-256 check. Copilot CLI
  comes from the committed lockfile in [`copilot/`](copilot/), installed with
  `npm ci --ignore-scripts`, which checks the integrity hash of each package and
  runs no install script. The
  [dependency gate](../../SECURITY.md#shipped-set-and-toolchain-findings) blocks
  a HIGH or CRITICAL advisory on its runtime packages, as for shipped code.
  The filtered environment has no `CI`, so
  `COPILOT_AUTO_UPDATE=false` stops Copilot CLI from downloading a newer
  version. Each action is pinned to a commit SHA. `uv` installs the committed
  `uv.lock`. No cache is used.
- **Credential check.** The `review` job stops `cao-server` and the agents first.
  Then `github_review.py check-secrets` refuses a `review.json` that holds the
  value of an engine credential (raw, Base64 or hex) or a known token pattern.
  This check runs before the upload. `summary` and `publish` check for token
  patterns again. `print-logs` uses the same check on each part of the logs
  that it shows (see [Logs](#logs)).
- **Safe text.** Agent text in the review has no control characters, no live
  @mentions and no live short issue references. The script escapes `\`, `` ` ``,
  `[`, `]`, `&`, `<` and `>` in agent text, so agent text cannot add a link, an
  image, an HTML tag, an HTML comment, an entity or a code span. It breaks each
  @mention and each short issue reference, such as `#12`, `owner/repo#12` or
  `GH-12`, with a zero-width space. It does not break them in a bare `http` or
  `https` URL that GitHub links as a whole, so the break does not change the
  link. GitHub still makes a bare URL into a link, also a URL to an issue. It
  also makes a commit SHA into a link. The check run holds no agent text. Only
  the step `Print the CAO and agent logs` shows agent text in the job log (see
  [Logs](#logs)).
  The run summary shows the review only after `check-secrets` and the checks of
  `github_review.py summary` pass. When the CAO run completes and the review is
  not Blocked, the log shows the model and the report status of each seat.

A script-tier CAO workflow needs an approved plan. No person is at the runner to
approve it, so the `review` job turns `workflow.require_approval` off in a private
CAO settings file. The maintainer who dispatched the run chose the workflow, the
profiles and the PR, and all three come from the dispatched ref.

### Residual risks

- The agents run as the runner user. The tool settings of the selected CLI are the
  only control that stops a seat from writing files or running commands.
- The engine credential is in the environment of the agent processes, because the
  CLI needs it. `check-secrets` and `print-logs` do not find an obfuscated copy,
  or a copy that the terminal split, for example across two lines.
  The job token expires when the job ends, but a Kiro key or a personal access
  token does not. Rotate the secret that the run used if a review or a log
  shows unexpected text.
- The job log of a public repository is public. `print-logs` shows what the
  agent terminals showed: PR content, model output and the status lines of the
  CLI.
- CAO always allows its callback tools, such as `send_message`. A seat can send
  text to another seat of the same run.
- The PR content goes to the model provider of the selected engine.
- GitHub does not document whether a change request from `github-actions[bot]`
  blocks a merge under a ruleset. If it does, the PR stays blocked until a later
  complete review or a maintainer dismisses the request.

## Limits

- A PR with more than 1,000 changed files is Blocked.
- Each reviewer reports at most 8 findings and 5 unknowns. A reviewer can skip
  at most 50 files, each with a reason. If a reviewer does not account for each
  changed file, or reads none in full, the review is incomplete. So a PR that
  changes only files that a reviewer skips, such as binary files, is incomplete.
- `REVIEW.md` can have at most 40 checks.
- The report of each seat must fit the CAO limit of a step result, 32 KiB. CAO
  drops a larger report, so the seat has no report.
- Each step of a seat can use 2,700 seconds. A second try of a seat gets only
  the time that is left of these seconds. In panel mode, up to five phases run
  one after another: the reviewers of stage 1, `vote-1` if they do not agree,
  and the three phases of the line review. CAO stops the review script after 145
  minutes, and the review step of the job can use 150 minutes. So a phase gets
  only the time that is left before the CAO limit. When that is less than the
  step timeout, the status of each seat of the phase gives that time. A phase
  that gets less than 300 seconds does not run, and the review is then
  Incomplete. In ten live
  `kiro_cli` single runs on one PR with about 35 files and 8,900 added lines,
  the seat used 19 to more than 30 minutes. These runs were before stage 1,
  which adds one step for each reviewer.
- The review must fit one GitHub comment. The full text is used first, then a
  compact text without the folded parts, then a cut text with a note. The cut
  is at the end of a line, so it cannot split a code span. The `pr-review-result` artifact keeps
  `review.json` with every finding and each stage 1 report for 7 days.
- `publish` reads at most 5,000 comments of the PR to find the earlier review
  comment. If the PR has more, `publish` posts no comment.
- To act on the PR, `publish` reads at most 1,000 reviews of the PR and 1,000
  waiting runs of the repository.
  Past a limit, the action fails, and the log says what it did not do.
- One `review` job of each engine runs at a time in each slot. There are two
  slots, or the number in `PR_REVIEW_SLOTS`. A job waits for its own slot, even
  when another slot is free. Two runs of one engine can get the same slot,
  because every run of the workflow takes a run number. At most 100 jobs wait
  in each slot, and GitHub cancels a job past that limit.
- `print-logs` reads at most the last 128,000 bytes of each file. It shows at
  most the last 200 lines and 32,000 characters of each part.

## Logs

The job log helps you find the cause of a failed or Blocked review.

- `prepare` gives the reviewers and the reason, for example
  `Reviewers: panel (auto: this is the first review of the PR).`
- `Run the review` gives the policy that the agents apply: the path of
  `REVIEW.md`, the commit of the dispatched ref and the SHA-256 of the file. A
  `REVIEW.md` in the PR is evidence only. When the CAO run completes and the
  review is not Blocked, the step gives one line for each seat in each stage:
  the stage, the seat, its model and the status of its report, for example
  `stage 1, reviewer-a (model claude-opus-5.5): valid`. For a Blocked review,
  the error line `Blocked: the review is not publishable: …` gives the reason.
- `Print the CAO and agent logs` runs after the agents stop, also when the
  review failed or was cancelled. It shows:
  1. One line for each step of the CAO run: its state, attempts, error kind,
     whether it returned a report, the status of its last message and its
     terminal. These lines hold no agent text.
  2. For each step, in a group: its error, its last message and the end of the
     transcript of its terminal.
  3. The output of `cao-server` and the CAO log files.

The job log of a public repository is public. So `print-logs` applies these
rules:

- Each part has no escape codes or control characters, and at most the bounds
  in [Limits](#limits).
- A part that holds the value of a credential of the step (raw, Base64 or hex)
  or a known token pattern is not shown. The log names the credential or the
  pattern, never the value, and adds a warning.
- It checks all the text that it reads before it cuts a part to the bounds. So
  the cut cannot show a piece of a credential. For a large file, it reads only
  the end, and the read can start in a credential. A credential of the step has
  no whitespace, so the part starts after the first whitespace.
- Workflow commands are off while a part is shown, so agent text cannot add an
  annotation, set an output or mask a value.
- It never fails the job. The comment, the check run and `review.json` get no
  text from it.

## Troubleshooting

When a review fails or is Blocked, first read the step
`Print the CAO and agent logs` of the `review` job. For each seat, it gives the
error, the last message and the end of the transcript (see [Logs](#logs)).

| Message | Cause |
| --- | --- |
| `The kiro_cli engine needs a KIRO_API_KEY secret.` | No Kiro key is set: `KIRO_API_KEY` and `KIRO_API_KEY_1` to `KIRO_API_KEY_10` are all empty. |
| `A model name is not valid.` | A model name has more than 100 characters, or a character that is not a letter, a digit, `.`, `_`, `:`, `/` or `-`. |
| `Kiro CLI did not list the models of the … account.` | `kiro-cli chat --list-models` failed or returned no model list. Check the key that the message names, and its subscription. The step log shows the Kiro CLI messages. |
| `The … account does not offer the model …` | The account of the key that the message names cannot use this model. For example, an administrator did not approve the model, or the model is not available in the geography of the account. Select a model from the list in the message. Then change `KIRO_MODEL_A` or `KIRO_MODEL_B`, or set the input. |
| `Blocked: … no reviewer returned a valid stage 1 report: reviewer-a: no report: the step ended in state failed; the step call failed: HTTP 400` | CAO refused to start the agent. With `kiro_cli`, a key that Kiro does not accept starts the terminal UI with no model in its status row, and CAO refuses that terminal. Check the key, the subscription and the administrator settings. |
| `… no report: the agent did not call workflow_return` | The seat ended with no report. With `copilot_cli`, the usual cause is that Copilot has no authentication. A governance rule that blocks the `cao-mcp-server` MCP server has the same result. A model can also cause it: in tests with `kiro_cli`, Kimi K3 sent malformed tool arguments, and Kiro stopped the seat (see [Models](#models)). Test another model with the `model_a` or `model_b` input. The transcript of the seat shows where it stopped. |
| `… no report: the step ended in state failed (error); the step call failed: HTTP 502 (error)` | The agent terminal showed an error. With `copilot_cli`, the usual cause is that GitHub refused the Copilot request. If the organization policy is off, Copilot CLI refuses the job token with `Access denied by policy settings`. Turn on the policy, or set the `COPILOT_GITHUB_TOKEN` secret with the "Copilot Requests" permission. With `kiro_cli`, the terminal showed a Kiro error text: for example a rate limit, a usage limit, a model that is not available, an expired login, or a response stream that failed. The transcript shows the text. Wait, or use another key or model. CAO finds these texts anywhere in the terminal, so a file or an answer that quotes one also gives this state. |
| `… (second try; first try: …)` | The seat returned no valid report, so it ran once more. The text before the parenthesis is the result of the second try. In the logs, the step ID of the second try ends in `-retry`. |
| `Not shown: it holds a credential or a token pattern: …` | `print-logs` did not show a part of the logs. The line names the credential or the pattern, never the value. A token pattern can come from the PR, for example a test fixture. If the line names a credential of the step, the agent terminal showed its value: rotate that credential. |
| `Blocked: the checkout is not the head_sha of pr.json` | The checkout holds another commit, or the evidence folder is from another `prepare`. Check out the `head_sha` of `pr.json`, or use the evidence folder that matches the checkout. In the workflow, the checkout and `pr.json` come from the same `prepare`, so this message shows a defect. |
| `Stale: the reviewed head is no longer a commit of the PR` | A force push removed the reviewed commit. Dispatch again. |
| `Skipped: … is a draft` | Mark the PR ready for review, then dispatch again. |
| `Blocked: the review is not publishable: "the policy has no check heading of the form '### A1. Title'"` | `REVIEW.md` on the dispatched ref has no check line. The `policy` errors also include a check ID that is not valid or is used twice, more than 40 checks, no stage 1 check J1 or J2, and no line check. Fix `REVIEW.md`, then dispatch again. |
| Result `Not justified` | Stage 1 found J1 or J2 not met. The Justification section of the comment gives the reason and the evidence of each seat. Answer on the PR with evidence, or change the approach, then dispatch again. With `auto`, the next review uses the panel. |
| Check run `Review did not finish (advisory)` | The `review` job failed or timed out. The check gives the job result, and the job log gives the reason. A review comment on the PR, if there is one, is from an earlier run. |
| Check run `Review not published (advisory)` | The review finished, but `publish` did not post the comment, for example because the reviewed head is stale. The `publish` job log gives the reason. |
| `- Change request failed: …`, `- CI runs failed: …` or `- Assignee failed: …` | The comment and the check run are posted, but an action on the PR failed. The line gives the reason. Do the action on the PR by hand, or dispatch again. |
| `- CI runs: approved none, because this PR is not the only PR from its head branch, …` | Another PR, open or closed, comes from the same head branch. `publish` cannot tell which PR a waiting run is for. Approve the runs on the PR by hand. |
| The `review` job fails before its first step, with an error about the protection rules of `ai-review` | The environment allows only the default branch. Dispatch from the default branch. |

## Run the CAO workflow without GitHub Actions

Use absolute paths. `work_dir` must be an empty directory, and the directories
must not overlap. The checkout must hold the head commit that
`prepare` read and `origin/<target branch>`. `collect` needs Git 2.40 or later.
`policy` is the `REVIEW.md` of a trusted checkout, outside those directories,
never the copy in the PR checkout.

An agent gets variables from three places:

- `cao-server` gives it the `CAO_*`, `KIRO_*`, `MISE_*` and `AWS_*` variables of
  its own environment.
- CAO opens each agent in the tmux server of `TMUX_TMPDIR` (by default `/tmp`).
  A tmux server gives each new pane the environment of the shell that started
  the server. So if your own tmux server runs there, the agents get its
  environment.
- The pane runs a login shell, which reads the start files in `HOME`, such as
  `~/.profile`.

So isolate CAO as the workflow does. First stop any other `cao-server`, because
the `cao` commands use the server on port 9889. Then run `cao-server` and each
`cao` command through `review_env` below. It gives them a new empty `HOME`
outside the input directories, their own tmux server, and only the credential of
the engine and a few basic variables. Run `prepare`, `git` and `collect` in your
usual shell. The seats can still read each file that your account can read, so
use an account or a container that holds no other credential.

```bash
review_dir=.github/pr-review
python3 "$review_dir/github_review.py" prepare --repo OWNER/REPO --pr 123 --out /abs/evidence
git clone https://github.com/OWNER/REPO.git /abs/pr-head
git -C /abs/pr-head fetch origin pull/123/head
git -C /abs/pr-head checkout --detach "$(jq -r .head_sha /abs/evidence/pr.json)"
python3 "$review_dir/github_review.py" collect --evidence /abs/evidence --source /abs/pr-head

mkdir -m 700 /abs/review-home
review_env() (
  export HOME=/abs/review-home TMUX_TMPDIR=/abs/review-home SHELL=/bin/bash
  for name in $(compgen -e); do
    case " HOME PATH SHELL USER LANG TMUX_TMPDIR KIRO_API_KEY " in
      *" $name "*) ;;
      *) unset "$name" 2> /dev/null || true ;;
    esac
  done
  exec "$@"
)
review_env cao-server > /abs/cao-server.log 2>&1 &
server_pid=$!
until curl -sf http://127.0.0.1:9889/health > /dev/null; do sleep 1; done

for profile in pr_reviewer pr_voter pr_adjudicator; do
  review_env cao install "$review_dir/$profile.md" --provider kiro_cli
done
review_env cao workflow create pr_review --from-file "$review_dir/pr_review.py"
review_env cao workflow run pr_review --run-id pr-review-123 \
  --input evidence_dir=/abs/evidence \
  --input source_dir=/abs/pr-head \
  --input work_dir=/abs/empty-dir \
  --input policy=/abs/trusted/REVIEW.md \
  --input engine=kiro_cli \
  --input reviewers=single \
  --working-directory /abs/empty-dir --json
```

To reproduce the Kiro panel's effort split, set the workflow's user model
defaults in the scratch home's Kiro settings. Set `reviewers=panel` and pass
`--input voter_work_dir=/abs/vote-work`. Put only
`.kiro/settings/cli.json` with the voter `chat.modelDefaults` object there.
If you omit that input, voters use `work_dir` and the same defaults as the
reviewers.

For Copilot, use `copilot_cli` in `cao install` and in the `engine` input, and
keep `COPILOT_GITHUB_TOKEN` instead of `KIRO_API_KEY` in `review_env`. With
plan approval on (the default), the first run is refused, and the error gives its
`plan_id`. Approve it with `review_env cao workflow approve <plan_id>`, then run
again with a new `--run-id`. The optional `step_timeout` input sets the time of
each step of a seat, from 300 to 2,700 seconds.

If a run stops before it ends, for example at a halted step, continue it with
`review_env cao workflow resume pr-review-123`. CAO replays the seats that ended
and does not run them again, and the run takes back its own `panel` directory in
the evidence. A `panel` directory of another run blocks the review, so give each
new run a new evidence directory. If a seat ran a second try before the stop,
or a phase got less than the step time because the run was near the CAO time
limit, the resume can stop with a divergence (HTTP 409), because that step then
gets a different time limit. Then start a new run with a new `--run-id` and a new
evidence directory.

`/abs/evidence/review.json` holds the result. Before you post it or share it,
check it for the credential of the engine:

```bash
python3 "$review_dir/github_review.py" check-secrets \
  --file /abs/evidence/review.json --env KIRO_API_KEY
```

To see the requests without posting them, add `--dry-run /abs/request.json` to
`github_review.py publish`. The file also gives the planned actions on the PR.

When you no longer need the run, stop `cao-server` and the tmux server of the
agents. Give tmux the socket path, so that the command cannot stop another tmux
server:

```bash
kill "$server_pid"
tmux -S "/abs/review-home/tmux-$(id -u)/default" kill-server
```

## Files

- [`REVIEW.md`](../../REVIEW.md): the review policy. Its rules and checks hold
  the lessons of this repository.
- [`docs/pr-review-design.md`](../../docs/pr-review-design.md): the design and the
  ticket contract.
- [`pr_review.py`](pr_review.py): the CAO workflow. It runs the reviewers, applies
  the verdict rules and writes `review.json`.
- [`github_review.py`](github_review.py): the GitHub and Git side: `prepare`,
  `collect`, `check-secrets`, `print-logs`, `publish`, `report-failure` and
  `summary`. Standard library only, plus `gh` and `git`.
- [`pr_reviewer.md`](pr_reviewer.md), [`pr_voter.md`](pr_voter.md),
  [`pr_adjudicator.md`](pr_adjudicator.md): the read-only seat profiles.
- [`copilot/`](copilot/): the npm lockfile of the pinned Copilot CLI.
- [`.github/workflows/pr-review.yml`](../workflows/pr-review.yml):
  the GitHub Actions workflow.
- [`test/test_pr_review_workflow.py`](../../test/test_pr_review_workflow.py):
  the unit tests of both scripts and of the seat profiles.
