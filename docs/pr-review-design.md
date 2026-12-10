# PR review design

## Decision

A maintainer starts the [PR Review workflow](../.github/workflows/pr-review.yml)
by hand for one pull request. The workflow runs CAO agents on a GitHub Actions
runner. The agents read the PR head as files, apply the review policy and
return reports that a fixed schema checks. One agent or a panel reviews the PR.
The panel has two reviewers, two voters and an adjudicator. By default, the
workflow chooses the panel for the first review of a PR, after a review that
stopped at stage 1 and after a review with many blocking findings. It chooses
one agent otherwise. A maintainer can also choose at dispatch. Each review has
two stages. In stage 1, the reviewers decide from
first principles and the design if the PR should exist in its current form.
Only a justified PR gets stage 2, the line review. Code, not the agents,
applies the stage 1 rule, and the publisher checks it again. Each run posts a
new review comment on the PR and never edits the
comment of an earlier run. It also adds a neutral check to the reviewed head
commit.

The review never approves a PR, and its check is always neutral. After the
comment, the workflow requests changes when the review accepts a P1 or P2
finding, approves the waiting CI runs of the reviewed head when the result is
No blocking findings, and assigns the maintainer who started it. No step runs
code from the PR. Maintainers stay accountable for the requirements, the
design, the risk, the approval and the merge.

[`REVIEW.md`](../REVIEW.md) is the review policy. It holds the lessons that
maintainers learnt from earlier reviews. Each agent reads it before it starts
and applies it. This document explains the design. The
[operator guide](../.github/pr-review/README.md) explains how to set up and run
a review, and what each result means.

The design is steps 9 and 10 of
[#1350](https://github.com/awslabs/cli-agent-orchestrator/issues/1350), within
the security notes of #1350, for the reviewer that
[#464](https://github.com/awslabs/cli-agent-orchestrator/issues/464) asks for.
Where the two issues differ, the design follows #1350, the later plan.
[Ticket contract](#ticket-contract) lists each requirement and each difference.

## Design map

| Question | Section |
| --- | --- |
| Which file owns which part? | [Repository structure](#repository-structure) |
| How does `REVIEW.md` control a review? | [The review policy](#the-review-policy) |
| What happens during a review? | [End-to-end flow](#end-to-end-flow) |
| When does one agent review, and when does a panel review? | [Reviewers](#reviewers) |
| How does stage 1 decide if a PR is justified, and what makes it run? | [Stage 1: justification](#stage-1-justification) |
| What does the workflow post? | [Publication](#publication) |
| What can each job and each agent reach? | [Trust boundaries](#trust-boundaries) |
| What results can a review have? | [Result and failure states](#result-and-failure-states) |
| How does the design meet #1350 and #464? | [Ticket contract](#ticket-contract) |
| Which alternatives did we reject? | [Design choices and rejected alternatives](#design-choices-and-rejected-alternatives) |
| What must the owners decide? | [Owner decisions](#owner-decisions) |
| What proves that the review works? | [Validation and adoption](#validation-and-adoption) |
| What does the design not do? | [Limits and scope](#limits-and-scope) |

## Repository structure

`REVIEW.md` owns the policy: the review rules, the severity scale, the risk
levels and the checks. The agent profiles own the roles and the tools. The
driver owns the procedure, the report schemas and the verdict rules. The
publisher owns every GitHub call. The workflow owns the jobs, the permissions,
the environment, the pinned tools and the secrets. A file links to the owner
of a rule. It does not copy the rule.

```text
cli-agent-orchestrator/
|-- REVIEW.md                     Review policy: rules, severity, risk, checks
|-- docs/
|   `-- pr-review-design.md       This design
|-- test/
|   `-- test_pr_review_workflow.py  Tests of the driver, the publisher and the workflow
`-- .github/
    |-- workflows/
    |   `-- pr-review.yml         Jobs, permissions, environment, pinned tools
    `-- pr-review/
        |-- README.md             Operator guide: set up, run, results, limits
        |-- github_review.py      Every GitHub call: prepare, collect, check-secrets, summary, publish
        |-- pr_review.py          CAO workflow: seats, prompts, schemas, verdict rules
        |-- pr_reviewer.md        Reviewer profile
        |-- pr_voter.md           Voter profile
        |-- pr_adjudicator.md     Adjudicator profile
        `-- copilot/              Lockfile of Copilot CLI and its dependencies
```

The two scripts share some constants, such as the result states and the
limits. CAO runs the driver from a private copy, so the driver cannot import
the publisher. The tests keep the two copies equal.

## The review policy

- **Trusted copy.** The `review` job reads `REVIEW.md` from the ref that the
  maintainer dispatched, normally `main`. It gives the absolute path of that
  copy to the driver as the `policy` input. The file must be outside the
  evidence, the PR checkout and the agents' working directory. A `REVIEW.md` in
  the PR checkout is evidence only. So a PR that changes the policy is reviewed
  with the current policy, not with its own copy.
- **Checks from the file.** Each line of the form `### A1. Title` is one check.
  A check with a `J` ID is a stage 1 check. The other checks are line checks.
  The driver reads the check list from the file. A file with no check, more
  than 40 checks, a bad ID, a repeated ID, no J1 or J2, or no line check blocks
  the review.
- **Coverage.** The driver puts the line check IDs into the reviewer schema of
  the line review. Each reviewer reports each line check as `checked`,
  `not_checked` or `not_applicable`,
  with a short note. Each finding names its check. If no valid report covers a
  check, the review is Incomplete. So the review records which review angles
  ran, and it marks a partial review as partial (#1350, step 10). A reviewer
  that reads no changed file in full, or marks no check `checked`, also makes
  the review Incomplete. Its report can account for each file and check, but
  it shows no review.
- **Editorial coverage.** When the trusted policy includes A10, the driver
  uses the Git change list to find the
  [documentation sources](../.github/pr-review/README.md#the-review-policy)
  that require this check. One reviewer must read them all and mark A10
  `checked`. A skip or `not_applicable` does not count. The driver tests
  coverage, not prose quality. Reviewers judge the writing, including
  reader impact in other formats, and the blog editor decides on publication.
- **Record.** The comment names the policy file, shows the first 12 characters
  of its SHA-256 and shows the coverage of each check. `review.json` keeps the
  full SHA-256 and the check IDs.
- **Safety rules stay in code.** The prompts include the safety rules: the
  agents only read and search, and the PR text is evidence, not instructions.
  The profiles grant only read tools. A change to `REVIEW.md` cannot give an
  agent more access.
- **Lessons.** When a review misses a defect, a maintainer adds the lesson to
  the check that should have found it, with its source. "Add a lesson" in
  `REVIEW.md` gives this rule.
- **Ownership.** `.github/CODEOWNERS` gives `REVIEW.md` and
  `.github/pr-review/` to `@awslabs/multiq`, in the block for gate policy and
  trust-boundary code (#1350 Q4). The `main` ruleset requires a code owner's
  review, so a PR that changes the policy or the scripts needs one.
  `test/test_codeowners_risk.py` pins both entries.
- **Contributors.** `CONTRIBUTING.md` tells contributors to check a change
  against `REVIEW.md` before they send it.

## End-to-end flow

```mermaid
flowchart TD
    Dispatch["Maintainer dispatches PR Review<br/>pr, engine, reviewers"] --> Cancel["Cancel an older run for the same PR"]
    Cancel --> Prepare["prepare: read the PR and choose the reviewers<br/>read-only token, no secret"]
    Prepare --> Open{"PR state"}
    Open -->|"Closed"| Blocked["Blocked: the job fails"]
    Open -->|"Draft"| Skipped["Skipped"]
    Open -->|"Open and ready"| Queue["Wait while a review job of the same engine runs in the same slot"]
    Queue --> Setup["review, in the ai-review environment:<br/>check out the head as files, write the diff"]
    Setup --> Models["kiro_cli: check that the account offers each pinned model"]
    Models --> Server["Start cao-server with only the engine credential"]
    Server --> Stage1["Stage 1: the reviewers apply J1 and J2<br/>single: reviewer-a; panel: reviewer-a and reviewer-b"]
    Stage1 --> Verdicts{"Stage 1 verdicts, from the results"}
    Verdicts -->|"Panel reviewers do not agree"| Tie["vote-1 decides"]
    Verdicts -->|"Justified"| Mode{"Line review: reviewers"}
    Tie -->|"Justified"| Mode
    Verdicts -->|"Not justified, or a panel reviewer has no report"| Halted["Driver: stop before the line review,<br/>write review.json"]
    Tie -->|"Not justified, or no report"| Halted
    Mode -->|"single"| One["reviewer-a"]
    Mode -->|"panel"| Two["reviewer-a and reviewer-b"]
    Two --> Votes["vote-1 and vote-2 on each candidate"]
    Votes --> Judge["adjudicator"]
    One --> Rules["Driver: check each report, drop misplaced findings,<br/>apply the verdict rules, write review.json"]
    Judge --> Rules
    Rules --> Stop["Stop cao-server and the agents"]
    Halted --> Stop
    Stop --> Logs["Print the step lines and the bounded agent logs"]
    Logs --> Scan["Scan review.json for the credentials"]
    Scan --> Publish["publish: write token, no secret, no agent"]
    Publish -->|"PR now a draft, or a newer run posted"| Late["Skipped: no comment, no check"]
    Publish --> Fresh{"Reviewed head still a commit of the PR?"}
    Fresh -->|"No"| Stale["Stale: no comment"]
    Stale --> NotPublished["Neutral check: the review is not published"]
    Fresh -->|"Yes"| Comment["Post a new review comment"]
    Comment --> Check["Neutral check on the reviewed head"]
    Check --> Act["Request changes for an accepted P1 or P2,<br/>approve the head's waiting CI runs if nothing blocks,<br/>assign the maintainer"]
    Setup -.->|"A step fails or times out"| Failed["Neutral check: the review did not finish"]
```

The driver makes no GitHub call and holds no GitHub token. The agents start in
an empty working directory except for the trusted model defaults in the Kiro
voters' directory. The PR head and the evidence are data in other folders.
A run that a maintainer or a later dispatch cancels posts nothing.

## Reviewers

| Mode | Seats | How a finding is accepted |
| --- | --- | --- |
| `single` | `reviewer-a` | The driver accepts each finding at its proposed severity. The comment says that no second agent checked the findings. |
| `panel` | `reviewer-a`, `reviewer-b`, `vote-1`, `vote-2`, `adjudicator` | Two fresh voters check each candidate against the source. They do not see who proposed it or the other vote. The adjudicator reads the cited source and decides. The driver applies the [verdict rules](../.github/pr-review/README.md#verdict-rules). Agreement alone never accepts a finding. |

Both modes run [stage 1](#stage-1-justification) first, with the same
reviewers. In panel mode, `vote-1` also decides stage 1 when the reviewers do
not agree.

With the default Kiro model the reviewers and adjudicator use `high` effort.
The voters use `medium`, through [workspace model defaults](../.github/pr-review/README.md#models)
that do not change the shared user settings.

The `reviewers` input is `auto` by default, and `prepare` chooses the mode. It
chooses `panel` for the first review of the PR, when the previous review
stopped at stage 1, and when the previous review accepted more than 1 P1
finding, or more than 5 P1 and P2 findings. Otherwise it
chooses `single`. The previous review is the newest comment of the latest run
that posted, including a re-run with the same run ID. A marker without valid
severity counts cannot show a small review, so it counts as no previous review.
The owners chose this rule. It differs from step 10 of #1350 and from #464,
which ask for one agent. #464 puts a panel out of scope "before a single
reviewer is calibrated". The Phase 3 proposal in the comments of #1350
uses a panel for high-risk rounds, and the
step 11 eval can change the rule. A maintainer can still choose `single` or
`panel` at dispatch. Model A runs `reviewer-a`, and in panel mode also `vote-1`
and the adjudicator. Model B runs `reviewer-b` and `vote-2`, in panel mode only.

A seat that returns no valid report runs once more, with the same prompt, in
the time that is left of its step timeout. So one failed try, for example after
a rate limit, does not end the review, and a phase takes no longer than before.

## Stage 1: justification

A line review checks how a PR makes its change, not if the PR should make it.
So each review starts with stage 1, which applies J1 (First principles) and J2
(Design) of `REVIEW.md` to the whole PR. A PR that should not exist in its
current form then gets one clear reason, not line findings that the author
fixes in vain. The
[operator guide](../.github/pr-review/README.md#stage-1-justification) gives
the exact rule.

- **Same reviewers.** The reviewers of the selected mode do both stages, in
  separate CAO steps. Stage 1 adds no role, and single mode stays one agent.
- **Decision.** One reviewer decides alone. Two reviewers decide when they
  agree. When they do not agree, `vote-1` reads the two reports without the
  names of the reviewers, checks them against the source and decides. A
  Justified decision starts the line review. A Not justified decision stops
  the review, and the comment gives the stage 1 results.
- **Fail closed.** A panel reviewer with no valid stage 1 report, or `vote-1`
  with no valid report after a split, gives no decision. The review then stops
  as Incomplete, because one verdict cannot stand for the panel. If no
  reviewer returns a valid stage 1 report, the review is Blocked.
- **Deterministic gates.** A prompt cannot make sure that a model does stage 1,
  so code makes sure at four points:
  1. The driver blocks a policy without J1, J2 and a line check.
  2. The driver runs stage 1 first, in its own steps. It starts the line
     review only after a Justified decision.
  3. The stage 1 schema has one `met` or `not_met` result for each check and
     no verdict field. The driver gives each verdict from the results and
     applies the rule.
  4. Before any GitHub call, the publisher gets the decision again from the
     verdicts in `review.json`, with its own copy of the rule. It refuses a
     decision that does not follow, a stop with a finding or another state,
     and the state Not justified after a line review. A refused record posts
     no review comment. The tests pass each decision of the driver through
     this check.
- **Not a change request.** J1 and J2 are judgements. A stop requests no
  changes, approves no CI run and keeps the earlier change requests. The
  author can answer with evidence or change the approach, and a maintainer
  dispatches again. With `auto`, that review uses the panel.

## Publication

- **A new comment for each run.** The publisher posts a new review comment on
  each run. It never edits or deletes the comment of an earlier run. It finds
  the earlier comments by a hidden marker and by their author, to choose the
  reviewers and to skip when a newer run posted. So the PR shows each result
  at the date and head of its run. Older comments keep their original text,
  including any line that says a later run updates them in place.
- **One neutral check.** The publisher adds a check run, `PR review
  (advisory)`, to the reviewed head. Its conclusion is always `neutral`, so it
  cannot block a merge. Its text holds only validated values, never agent text.
  When the review job fails or times out, the check says that the review did
  not finish. When the publisher posts no comment, for example for a stale
  head, the check says that the review is not published. Two skips add no
  check: the PR is now a draft, or a newer run posted a review comment. The run
  summary gives the reason. If a run is cancelled after it posts a comment, the
  comment stays, even if the check run or PR actions did not finish.
- **Actions on the PR.** After the check, the publisher requests changes at
  the reviewed head when the review accepts a P1 or P2 finding. A later
  complete review that accepts none, of a head and base branch that did not
  change, dismisses these change requests. Otherwise they stay until a
  maintainer dismisses them. When the result is No blocking findings and the
  head and base branch did not change, the publisher also approves the waiting
  CI runs of the reviewed head. GitHub does not link a run from a fork to its
  PR, so it approves a run only from the head branch of the PR, and only when
  no other PR comes from that branch. It assigns the maintainer who started
  the run. It never approves a PR. A review that stopped at stage 1 requests
  no changes, approves no CI run and keeps the earlier change requests. See
  [Actions on the PR](../.github/pr-review/README.md#actions-on-the-pr).
- **No inline comments.** A finding whose path or line is not in the head
  commit is dropped and listed, and the review is Incomplete.
- **Fresh head only.** The publisher refuses a result for a head that is no
  longer a commit of the PR. The comment names the head commit that the agents
  reviewed.
- **Safe text.** The publisher renders a fixed template. Agent text has no
  control characters, no HTML comment delimiters, no live @mentions and no live
  short issue references. The driver escapes `&`, `<`, `>`, `\`, `` ` ``, `[`
  and `]` in agent text, so the text cannot add HTML, decode an entity into a
  mention, open a code span, or add a Markdown link or image. It breaks each
  @mention and each short issue reference with a zero-width space, but not in a
  bare `http` or `https` URL that GitHub links as a whole, so the break does not
  change the link. GitHub still makes a bare URL into a link, also a URL to an
  issue. It also makes a commit SHA into a link. A path is in a code span. When
  the body is too long, the driver cuts it at the end of a line, so the cut
  cannot split a code span and make a path live Markdown.

## Trust boundaries

The [operator guide](../.github/pr-review/README.md#trust-boundaries) gives each
control and the residual risks. This table maps the security notes of #1350 to
the design.

| Security note in #1350 | Design |
| --- | --- |
| One workflow, two jobs. The review job reads the key and has read-only permissions. The post job writes and has no key. | Three jobs. `prepare` reads the PR with a read-only token. `review` holds the engine credential and cannot write to the repository. With `copilot_cli` and no `COPILOT_GITHUB_TOKEN` secret, the engine credential is its job token, which can make Copilot requests. `publish` is the only job that can write to the repository, and it runs no agent. |
| The key lives in an environment whose branch rule allows only `main`. | The `review` job uses the `ai-review` environment, the name in the comments of #1350 (Q6), with `deployment: false`, so GitHub records no deployment. An administrator sets the branch rule and moves the key. See [Owner decisions](#owner-decisions). |
| The first trigger is a manual dispatch from `main`. | `workflow_dispatch` only. There is no `pull_request` or `pull_request_target` trigger. |
| One agent, read-only tools. No shell, no MCP servers, no web access, and the CLI's sandbox mode on. | One agent or a panel, as `prepare` chooses (see [Reviewers](#reviewers)). The profiles grant only `fs_read` and `fs_list`. Each seat has one MCP server, `cao-mcp-server`, to return its report with `workflow_return`. The sandbox mode is off. See [Ticket contract](#ticket-contract). |
| Base-branch config. The PR's diff and files are plain data in a folder outside the working directory. No PR code runs. | CAO, the scripts, the profiles and `REVIEW.md` come from the dispatched ref. Agents start in separate folders that hold no PR instructions or settings. Git attributes come from the merge base. `changed_files.json` marks each file that the diff shows only as binary, so a reviewer reads it in the checkout. |
| Schema-checked advisory output, a secret scan, a fixed template, one comment updated in place, and a neutral check that is never required. | CAO checks each report against its schema, and the driver checks it again. `check-secrets` scans `review.json` before it leaves the job. `print-logs` uses the same scan on each part of the agent logs, and does not show a part that holds a credential value or a token pattern. It scans all the text that it reads before it cuts a part. The publisher checks `review.json` and renders a fixed template. Each run posts a new comment instead of one comment updated in place (see [Design choices](#design-choices-and-rejected-alternatives)). The check is never required, but the publisher requests changes for an accepted P1 or P2, as the owners chose (see [Design choices](#design-choices-and-rejected-alternatives)). See [Publication](#publication). |

## Result and failure states

The [operator guide](../.github/pr-review/README.md#result-states) gives the
exact rules.

| State | Meaning |
| --- | --- |
| Blocked | A prerequisite failed, for example a closed PR or an invalid policy file. No comment is posted. If the `review` job is Blocked, a neutral check says that the review did not finish. |
| Skipped | The PR is a draft, so no agent runs. `publish` also skips when the PR became a draft during the run, or when a newer run posted a review comment. A skip posts no comment and no check. |
| Stale | The reviewed head is no longer a commit of the PR. No comment is posted, and a neutral check says that the review is not published. |
| Not justified | Stage 1 found J1 or J2 not met, so no line check ran. The comment gives the reason and the evidence of each seat. |
| Incomplete | Stage 1 has no decision. Or a seat returned no valid report, or a reviewer did not list a changed file, read none in full or marked no check `checked`. Or no reviewer covered a check, or a finding was dropped. The comment lists the gaps. |
| Owner decision required | In panel mode, the agents disagree in a way that the verdict rules leave to a person. |
| Changes required | At least one accepted P1 or P2 finding. The workflow requests changes on the PR. |
| No blocking findings | Coverage is complete, and no accepted P1 or P2 finding and no owner question remain. It is still not an approval. |

## Ticket contract

"Differs" means that the design does not do what the issue says, for the
reason given. "Later" means work after this design.

| Requirement | Source | Design | Status |
| --- | --- | --- | --- |
| A checked-in review rubric and a machine-readable findings format | #1350 step 9 | `REVIEW.md`; the report schemas in `pr_review.py`; `review.json` with a schema version | Met |
| Advisory, started by hand first | #1350 step 10, security notes | `workflow_dispatch`; the check is always neutral. The workflow requests changes for an accepted P1 or P2, as the owners chose. | Met, except the change request |
| A single agent | #1350 step 10 | `reviewers=auto` is the default. It runs one agent, but it runs the panel for the first review of a PR and after a review with many accepted P1 or P2 findings, as the owners chose, and after a review that stopped at stage 1. | Differs |
| Record which review angles ran; mark a partial review as partial | #1350 step 10 | The checks of `REVIEW.md`, with their coverage; Incomplete | Met |
| Cancel stale runs; keep one comment updated in place | #1350 step 10 | `cancel-in-progress`; a new comment for each run, which is not edited later | Met, except the one comment |
| Check the pinned model first; end as a neutral check, not hang | #1350 step 10 | `kiro_cli` checks that the account offers each model before any agent starts. `copilot_cli` uses the CLI default model, or the model input, with no check. Each seat has a step timeout, and the job has a time limit. When the review fails, times out or is not published, `publish` adds a neutral check that says so. A draft PR or a newer run's comment is a skip, with no check. | Met for `kiro_cli` |
| The security notes | #1350 | See [Trust boundaries](#trust-boundaries) | Partly met; sandbox mode, MCP use, and publication differ |
| CLI sandbox mode on | #1350 security notes | Off. The seats have no shell tool. The local command sandbox of Kiro covers only shell commands and wrapped stdio MCP servers. Its built-in file tools stay outside it ([Kiro docs](https://kiro.dev/docs/sandbox/)), so it does not limit `fs_read` or `fs_list`. | Differs |
| No MCP servers | #1350 security notes | Each seat has `cao-mcp-server` for `workflow_return`. CAO also allows its callback tools, such as `send_message`, between the seats of one run. | Differs |
| Code-owner review of the gate policy and the trust-boundary code | #1350 Q4 | `.github/CODEOWNERS` gives `REVIEW.md` and `.github/pr-review/` to `@awslabs/multiq` | Met |
| No dependency on CAO sessions, workflows or the runtime | #464 | The review is a CAO workflow. The Phase 3 proposal and the Q6 and Q7 answers in the comments of #1350 plan it that way. | Differs |
| Kiro CLI in headless mode with a read-only profile | #464 | CAO runs Kiro CLI in a tmux terminal with no person at it, not in headless mode. The profile is read-only. | Differs |
| Run on PR events: opened, reopened, ready for review, updated | #464 | Manual dispatch only, as the security notes of #1350 say for the first trigger | Later |
| A new head cancels or supersedes a stale review | #464 | A new dispatch cancels the older run. The comment names the reviewed head. | Met for a dispatch |
| Read files and diffs; cannot change files or run PR code | #464 | `fs_read` and `fs_list` only; no step runs PR code | Met |
| Test and build evidence from separate CI jobs | #464 | The agents get no CI results. `REVIEW.md` tells them to trace the code and to say that they did not run it. | Later |
| Correctness, regressions, edge cases, security, compatibility, test quality, performance, operations, maintainability | #464 | Checks A1 to A9 in `REVIEW.md`, with A10 for documentation and editorial quality | Met |
| An overall risk level with concrete reasons | #464 | `high`, `medium` or `low`, with one to five reasons; the review shows the highest level | Met |
| `Must Fix`, `Should Fix`, `Good To Fix` | #464 | P1, P2 and P3, mapped in `REVIEW.md` | Met |
| Path and line, failure, impact, evidence, confidence and fix for each finding | #464 | Required fields of each finding | Met |
| Trust boundary, attacker capability and exploit path for a security finding | #464 | Check A4 in `REVIEW.md` asks for them in the finding text. The schema has no separate fields. | Met by the policy |
| Reject malformed output, stale SHAs, invalid lines and unknown severities | #464 | Schema checks in CAO, the driver and the publisher; misplaced findings are dropped; a stale head is refused | Met |
| One persistent check or summary, not repeated comments | #464 | One neutral check and at most one change request for each reviewed head; a new comment for each run | Partly met |
| Pinned or auditable CLI version, model, rubric, timeout and credentials | #464 | Kiro CLI with a SHA-256 check; Copilot CLI from a lockfile; the models and the step timeout in `review.json`, and a shorter time of a phase in the status of each seat of that phase; the SHA-256 of `REVIEW.md` in the comment; the key in the `ai-review` environment (see [Owner decisions](#owner-decisions)) | Met |
| Fail and block the merge for a validated, high-confidence `Must Fix` | #464 | The check never fails. The workflow requests changes for each accepted P1 or P2, also in single mode, where no second agent checks the finding. GitHub does not document whether a change request from the workflow bot blocks a merge. | Partly met |
| Shadow mode on 20 to 30 PRs before blocking | #464 | The owners chose to request changes before the step 11 eval of #1350 scores the reviewer on labelled cases. | Differs |
| No multi-agent panels | #464, out of scope | The default `auto` runs the panel for the first review of a PR and after a review with many accepted P1 or P2 findings, as the owners chose, and after a review that stopped at stage 1. | Differs |

## Design choices and rejected alternatives

| Choice | Reason |
| --- | --- |
| A CAO workflow, not a standalone runner | #1350 plans a CAO workflow. CAO gives each seat its own agent, the output schema, the step timeout and a run view that the driver reads. |
| `REVIEW.md` from the dispatched ref, given as an absolute path | A PR under review cannot weaken the policy that reviews it. Reading the copy in the PR checkout was rejected for this reason. |
| Check IDs from `REVIEW.md`, not a list in code | A maintainer adds a check by editing one file, and the coverage rule follows it. |
| No policy text in the prompts | Two copies drift. The prompts keep only the safety rules, which a policy change must not weaken. |
| The panel for the first review of a PR and after a review with many accepted P1 or P2 findings; one agent otherwise, except after a review that stopped at stage 1 | The owners chose this rule instead of a choice at each dispatch. A first review has no earlier check of the PR, and many blocking findings show a risky PR, so the panel checks each finding again. A later round with few findings uses one agent, which uses less of the account quota. The step 11 eval can change the rule. |
| A justification stage before the line review, with the same reviewers | The owners chose this. A line review finds defects in the lines, not a wrong approach, so stage 1 asks first if the PR should exist in its current form. Separate stage 1 reviewers were rejected, because they add seats and use more of the account quota. One report for both stages was rejected, because code cannot then make sure that the agent did stage 1 first. |
| Code applies the stage 1 rule, and the publisher checks it again | The owners asked for a deterministic check. A prompt can ask a model to do stage 1, but it cannot make sure. The policy check, the step order, the schema and the publisher check make stage 1 run, and its rule apply, on each review. Prompt-only enforcement was rejected for this reason. |
| `vote-1` decides a split at stage 1 | The owners chose one voter. It settles a split with one more phase, and both reviewers then continue to the line review. |
| A panel reviewer with no stage 1 report stops the review as Incomplete | The panel needs two verdicts. A decision from one verdict would make stage 1 a single review without a note. A maintainer can dispatch again. |
| The panel after a review that stopped at stage 1 | A stop has no line review, so its counts show nothing about the PR. The next review is then the first line review of the PR, as for a first review. |
| Run a seat with no valid report once more, in the time that is left | One failed try, for example after a rate limit or a missed `workflow_return`, Blocked a single review. The second try has the same prompt and only the time that is left of the step timeout, so a phase takes no longer than before. More tries, or a new full timeout, were rejected, because they make a phase longer. |
| A set number of `review` jobs of each engine at a time, one in each slot, in a queue | One job at a time made a review of many PRs slow. Runs at once share the rate limits and the quota of the engine accounts, so a maintainer sets the number in the repository variable `PR_REVIEW_SLOTS`, and the default is two. A GitHub concurrency group runs one job at a time, so each slot is a group. `prepare` picks the slot from the run number, so consecutive run numbers use the slots in turn. Every run takes a run number, also a run of the other engine and a run that ends in `prepare`, so two runs of one engine can get the same slot while another slot is free. A choice of a free slot was rejected, because it must read the running jobs, and two runs can read them at the same time and pick the same slot. The run number needs no read. `queue: max` lets the other jobs wait instead of being cancelled. `cancel-in-progress` was rejected, because it cancels a running review. |
| Print the agent logs in the job log | A Blocked review must give its cause without a new run. The job log of a public repository is public, so the step shows only bounded tails with no escape codes, does not show a part that holds a credential value or a token pattern, and turns off workflow commands while it shows agent text. |
| A new issue comment for each run, not an edit and not a PR review | Each run reviews the PR at another time, often at another head. An edit keeps the new result at the date and place of the earlier comment, so a reader can miss it. A code-owner maintainer chose append-only publication in [#1607](https://github.com/awslabs/cli-agent-orchestrator/pull/1607). That decision replaces the one-comment rule in #1350 and #464. The change request is still a short PR review that links to the comment, at most one for each head. A change request that a later run keeps at the same head links to the comment of the earlier run. |
| No inline comments | Inline comments add a thread for each finding on each run. A finding outside the head commit is dropped and makes the review Incomplete, so a reader sees the gap. |
| An always-neutral check | Model output is not deterministic, so the check is not a merge gate. A neutral check shows the result on the head commit. |
| Request changes for an accepted P1 or P2; never approve | The owners chose this. The merge box shows the finding, and a maintainer can dismiss the request. Approval stays with a maintainer. |
| Keep a change request until a complete review of an unchanged head and base branch | An incomplete review, or a review of an older head or another base branch, did not check the finding again for the current PR. |
| Approve the waiting CI runs of the reviewed head when the result is No blocking findings, and assign the maintainer | The owners chose this, so CI runs on a fork PR after a review that blocks nothing. An approved run runs the code of the fork. So an open P1 or P2, an owner question or an incomplete review leaves the runs to a maintainer, and so do the runs of commits that the review did not read. GitHub does not link a run from a fork to its PR, so a run of another PR from the same branch and commit looks the same. The publisher then approves no run. A run from a fork gets a read-only token and no secrets. GitHub cannot assign the workflow bot. |
| Cancel an older run of the same PR | #1350 step 10. The latest dispatch is the one that a maintainer wants. |
| The driver waits until each seat ends | The step call can return before CAO ends the step. The driver reads the reports only after each step ends, or after a fixed wait. |
| Copilot CLI from a lockfile, installed with `npm ci --ignore-scripts` | Pins each dependency of the CLI, not only the CLI version. The filtered environment has no `CI`, so `COPILOT_AUTO_UPDATE=false` keeps that version at run time. |
| Use one Kiro key for each run, picked at random from the keys that are set | The owners chose this, to spread the reviews over more than one key. A step gets a secret only by its name, so the workflow names `KIRO_API_KEY` and `KIRO_API_KEY_1` to `KIRO_API_KEY_10`, and skips an empty one. Only the picked key reaches the agents. |

## Owner decisions

These need a maintainer with administrator access. This design cannot make
them.

| Decision | Risk until the owners decide | Mitigation |
| --- | --- | --- |
| Set a deployment branch rule on the `ai-review` environment that allows only `main`. GitHub creates the environment, with no rule, at the first run that names it. Set the rule after the workflow is on `main`, because a run from another branch then cannot use the environment. Do not add a custom deployment protection rule: with `deployment: false`, it fails the job. | A workflow on any branch can use the environment. | Only a user with write access can dispatch the workflow. |
| Move each Kiro key secret, and `COPILOT_GITHUB_TOKEN` if you use it, into the environment. Then delete the repository secrets. | Any workflow of the repository can read a repository secret. | No other workflow reads a Kiro key secret. |
| Who owns the key and its budget (#1350 Q6). The comments prefer GitHub OIDC to Amazon Bedrock, with the Kiro key as the fallback. | A long-lived key. `check-secrets` does not find an obfuscated copy. | Rotate the key if a review shows unexpected text. |
| Keep the `auto` rule, or change the rule or the default, after the step 11 eval of #1350. | A single agent has no second check of its findings. The panel runs up to five seats and uses more of the account quota. | The comment says when no second agent checked the findings. |

## Validation and adoption

| Evidence layer | Required coverage |
| --- | --- |
| Unit tests | `test/test_pr_review_workflow.py`: the policy file, the schemas, stage 1 in each mode with its tie-break and its stop, single and panel mode, the `auto` choice of the reviewers, the second try of a seat, the wait for a step that ends after its step call, coverage, risk, dropped findings, the verdict rules, safe text, the read-only grant of the seat profiles, the safety rules in each prompt, the publisher checks, including the check of the stage 1 record, a refusing case for each condition that blocks either script, the new comment of each run and the 5,000-comment limit, the neutral check, the change request and its dismissal, the CI run approval, the assignee, a failed action, the workflow permissions and triggers, the slots and the queue of each engine, the policy and seat lines, the log steps and the bounds and scan of `print-logs`, and the shared constants. `test/test_codeowners_risk.py`: the code owners of `REVIEW.md` and `.github/pr-review/`. `test/providers/test_kiro_cli_unit.py`: the Kiro error texts. |
| Static checks | The CI Code Quality job runs `black`, `isort` and the `ruff` dead-code gate on both scripts. The zizmor workflow audits `pr-review.yml`. The Markdown link check covers the docs. No CI job runs `mypy` or `actionlint` on these files. |
| Live run | A dispatch for a real PR with `reviewers=single`. It posts one new comment, adds one neutral check to the reviewed head, and reports each action on the PR. The comment shows the policy SHA-256, the stage 1 decision and the coverage of each check. The job log shows a `stage 1` line for each stage 1 seat before the line review. A dispatch with the default `auto` gives the choice and its reason in the `prepare` log. |
| Calibration | The step 11 eval of #1350: 12 to 30 labelled cases from past PRs. It scores `single` and `panel` on the same cases. It can change the default and the `auto` rule, and it decides any automatic trigger. |

Revalidate after a change to the profiles, the driver, the publisher, the
models or a CLI version. These are acceptance requirements, not a claim that
every layer has passed.

## Limits and scope

- The agents cannot run code. They trace it, and CI stays the proof of runtime
  behavior.
- The agents run as the runner user. The read-only tool settings of the CLI
  are the only control that stops a seat from writing files or running
  commands. A seat can read any file that the runner user can read.
- CAO drops a report over 32 KiB, so that seat has no report. The review is
  then Incomplete, or Blocked if no reviewer has a report.
- Each reviewer reports at most 8 findings and lists at most 50 skipped files.
  A PR with more than 1,000 changed files is Blocked.
- GitHub still links a bare URL in agent text.
- A second try of a seat gets only the time that is left of its step timeout.
  A seat that failed late gets no second try.
- Stage 1 adds one phase, or two when the panel reviewers do not agree. A
  panel review runs up to five phases in sequence, but CAO stops the review
  script after 145 minutes. So a phase gets only the time that is left before
  that limit. When that is less than the step timeout, the status of each seat
  of the phase gives that time. A phase with less than 300 seconds does not run,
  and the review is then Incomplete. With the default step timeout of 2,700
  seconds, if each earlier phase uses all of its time, the adjudicator does not
  run. When the panel reviewers do not agree at stage 1, the voters also do not
  run.
- `vote-1` decides a split at stage 1 alone, with model A and the voter
  effort. It gets the two reports in seat order, without the names of the
  reviewers.
- Stage 1 is a judgement. The comment shows the evidence of each `not_met`
  result, so the author can answer it.
- One `review` job of each engine runs at a time in each slot. There are two
  slots, or the number in `PR_REVIEW_SLOTS`. A job waits for its own slot, even
  when another slot is free. Two runs of one engine can get the same slot,
  because every run of the workflow takes a run number. At most 100 jobs wait
  in each slot, and GitHub cancels a job past that limit. A long wait can make
  the result stale.
- `print-logs` shows the last 200 lines and 32,000 characters of each part, in a
  job log that is public for a public repository.
- CAO finds a Kiro error text anywhere in the terminal of a seat. So with
  `kiro_cli`, a file or an answer that quotes one of these texts ends the seat
  as failed. A PR that changes these texts can need `copilot_cli`.
- Out of scope: an automatic trigger, also for fork PRs, a blocking check,
  automatic fixes, CI results as evidence, Bedrock OIDC and shadow mode.
