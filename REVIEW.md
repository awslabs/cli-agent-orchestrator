# Pull request review

This is the review policy of this repository. People and the
[PR Review workflow](.github/workflows/pr-review.yml) apply it; the
[operator guide](.github/pr-review/README.md) owns the procedure. Keep the
lessons here, not in prompts or agent profiles.

An AI review is never an approval. People remain accountable for requirements,
architecture, risk and merge decisions.

## General engineering rules

All reviewers, people and agents, apply these rules.

- **Fix the actual problem.** Trace the failing boundary and full data path.
  Make only necessary changes; use existing capabilities before new architecture.
- **Preserve approved architecture.** Check permission before necessity.
  Platform limits or passing tests do not authorize a different boundary.
- **Prevent overfitting.** No prompt-, entity-, source-, file- or fixture-specific
  exceptions. Cover meaningfully different cases.
- **Separate reasoning from validation.** Models handle semantic judgement.
  Code handles authorization, schemas, exact membership, bounds, state,
  idempotency, ownership and approved execution.
- **Justify limits.** Defaults, caps, timeouts and fallbacks need a contract.
  Never silently truncate or mistake a page, top-k result or sample for completeness.
- **Keep responsibilities in their layer.** Avoid duplicate guidance,
  unnecessary frameworks and executable wrappers for passive references.
- **Preserve meaning.** Resolve canonical identities before joins. Keep
  provenance, units and time zones.
- **Represent outcomes honestly.** Distinguish missing, empty, partial,
  unsupported, unauthorized, cancelled and failed. No silent source changes,
  swallowed errors or success-shaped placeholders.
- **Preserve security.** Maintain least privilege, approved networks,
  authentication and actor/session ownership. Never expose secrets or governed
  payloads.
- **Check failure boundaries.** Trace retries, idempotency, races, atomicity,
  continuation, cancellation and cleanup. Validate ownership before side effects.
  Leave no uncontrolled children, resources or partial state.
- **Keep surfaces consistent.** UI, API, events, artifacts and saved reports
  must reflect the same authoritative outcome.
- **Update coupled contracts.** Keep producers, consumers, tests, docs, prompts,
  schemas and manifests consistent; preserve supported and mixed-version behavior.
- **Test the requirement.** Use independent oracles, the reported case,
  meaningfully different cases and relevant failure boundaries.
- **Make accurate evidence claims.** Verify uncertain platform behavior from
  authoritative sources. Attribute evidence to its revision and environment;
  distinguish executed, skipped, failed, blocked and unavailable work.
  Missing evidence is not a code defect; green CI is not architectural proof.

## Repository-specific rules

Apply these rules with the general rules.

- **Review against the contract, not the CI result.** The contract is the
  linked issue, the docs and the existing interfaces. Do not invent
  requirements; lint owns code style.
- **Review one head and the whole PR.** CI on a head behind `main` tested an
  older merge, and a retarget starts no CI run. So trace the head merged with
  the current base: each conflict resolution keeps both sides, and the tests,
  gates and generated copies of the base still pass. Each review covers the
  full PR, not only the new commits. If you did not check an earlier finding
  again at this head, say so; do not call it open.
- **Check the feature map when behavior changes.** Verify that the area's entry in
  `docs/feature-map/` still matches the code. If it is stale, ask for the update
  in this PR, with evidence from its Drive step.
- **Trace, and say what you did not check.** The review agents only read: they
  trace the code and do not run it. A risk that you name is a candidate
  finding, not a note: trace its trigger, or mark the check not checked.
- **Prove each finding.** Cite a failing input, a code path or a passage at the
  head. For a passage, explain what a reader would misunderstand or be unable
  to do. Check a suggested code fix against the same inputs, or say it is
  untested.
- **Check a claim at its source.** Take a claim about a tool or a control from
  the vendor docs, the config that the tool reads, the ruleset or the run log,
  not from another document. A control binds only the people who cannot
  bypass it.

## Stage 1: justification

A review has two stages. Stage 1 applies J1 and J2 to the whole PR: it decides
if the PR should exist in its current form. If a check is not met, the review
stops and reports the reason, and no line check runs. A stop is not a change
request. The author can answer with evidence or change the approach, and a
maintainer starts a new review.

Report `not_met` only with evidence: cite the PR description, the linked
issue, or a path or a passage at the head. Doubt, taste or a short PR
description is not a reason. If the evidence shows no problem, the check is
met.

### J1. First principles

The PR has a reason to exist, and each change serves it.

- **Intent.** State the intent in one sentence: a fix or an addition. List
  each change that a user, a caller or an operator can see. In a fix, name
  each change that the fix does not need.
- **Should it exist.** For each change, ask what fails if you delete it. A
  requirement that the PR copies from another project or an old design, and
  that the contract does not ask for, is not a reason.
- **Does it exist already.** Search this repository, the standard library and
  the current dependencies. A second way to do the same thing needs a reason.
- **Does it fix the cause.** A fix changes the cause, not only the symptom.
  Find each sibling of the cause and give its path. A fix that leaves a
  sibling open says why.

### J2. Design

The approach fits the problem and this repository.

- **Solves the problem.** The approach solves the stated problem end to end,
  from the trigger to the result that a user sees.
- **Layer and owner.** The change is in the layer and the module that own the
  behavior. It adds no second owner for the same state or rule.
- **Proportion.** Name the strongest simpler alternative, such as a smaller
  change or an existing capability. J2 is not met if that alternative meets
  the same contract.
- **One-way doors.** A change to a public API, a schema, a config key, saved
  data or a default has a compatibility or rollback path. A5 owns the
  compatibility details; J2 asks only if the change can be undone.

## Stage 2: line checks

If stage 1 finds the PR justified, the same reviewers apply these checks to
the changed lines.

### A1. Correctness

The change does what its contract says, for each allowed input.

- **One rule for all providers.** Check each new rule, branch, constant and
  prompt line on its own. Shared code, prompts and tests have no text for one
  provider only.
- **No pass without work.** A check that did no work fails, such as a scan
  with no commit range, an empty input or a skipped job. A failed fan-out
  never passes. Show that each new or affected check can fail, for example
  that CI runs it and a stale copy cannot satisfy it, and that each valid
  case still passes.
- **Catch narrowly.** A broad catch must not turn a stop, such as a `409`
  halt, into a partial result.
- **Every sibling.** A fix or a new field reaches each call site, copy,
  writer, reader, backend and transport path with the same role. Search for
  the siblings; do not rely on a caller to check first.
- **Status detection.** A status rule reads the structure of the output, not
  words that a reply, a setting or a locale can change. Test it on real
  captures of each layout, also wrapped and narrow panes. A running turn never
  reads as finished, and a finished turn never stays busy. A state changes
  only on a complete frame, and newer evidence, such as an exit, ends a
  latched state.

### A2. Regressions

Behavior that the PR did not mean to change still works.

- **Release path.** PR CI does not run the release path. For a release or
  packaging change, check what a release publishes, such as the wheels and the
  tag trees, and the state that earlier releases left. A release step is
  atomic: if it fails, `CHANGELOG.md` and the fragments stay as they were.
- **Existing state.** Test a change from the state that earlier runs,
  restarts and releases left, built from released files, not from the head.
  A later run keeps what an earlier run set.

### A3. Edge cases

Empty, missing, partial, stale, large, concurrent, cancelled and timed-out
states.

- **Each form of input.** A parser, a pattern or a fix for one bad input lists
  each form of input in its class, valid, almost valid and bad, and tests each
  one. Examples are a delimiter inside content, input split at any byte, a NUL
  byte, a lone surrogate and bytes that are not valid UTF-8. Parse an external
  format by its full grammar, or let the tool that owns it parse it.

### A4. Security

Trust boundaries, secrets, permissions, injection and the supply chain.

- **Exploit path.** A security finding names the trust boundary, the attacker
  capability and the exploit path.
- **Provider tool limits.** Check the
  [provider enforcement](docs/tool-restrictions.md#provider-enforcement)
  table: a soft provider limits tools only by prompt. `--yolo` and
  `allowedTools: ["*"]` remove every limit. Without the `@cao-mcp-server`
  grant, four CAO callback tools stay reachable. Each CLI also reads its own
  user config, such as MCP servers and hooks.
- **Workflow secrets.** A `pull_request` run uses the workflow file of the PR.
  Keep a secret in an environment that only `main` can use. A job that holds a
  secret never runs PR code, and a separate job without the secret writes to
  the PR. PR artifacts, `workflow_run` data and comments are untrusted.
  Install a tool that reviews or gates a PR from the base or a pinned release.
- **Gates fail closed.** A summary gate runs with `if: always()`, fails on
  `failure` or `cancelled`, and accepts a skip only from an allowlist, because
  GitHub counts a skipped check as a pass. A required workflow has no path
  filter and also runs on `merge_group`.
- **Gate config.** A config file in any folder can weaken a gate, for Ruff,
  mypy, black, isort, pytest, Trivy or gitleaks. `test/test_codeowners_risk.py`
  pins the gate settings and their owners. Report a new or changed gate
  setting, or a gate or trust-boundary file with no code owner, unless the
  linked issue approves it.
- **Ignore entries.** A scanner ignore entry has a reason and a scope. A
  vulnerability exemption also has a reachability statement and an expiry of
  at most 14 days, and a code owner reviews it.
- **Test credentials.** A test builds a fake credential at run time. gitleaks
  fails on a literal one anywhere in the PR history.
- **Complete controls.** A guard, validator, approval binding or scan reads
  every input that the protected action reads, with the same parser, config
  sources and precedence. It covers each equivalent entry point and
  transitive dependency, and it refuses when it cannot read its policy.

### A5. Compatibility

Providers, Python versions, operating systems, configs, saved data and APIs.

- **New provider.** The PR records one end-to-end run of
  [`examples/basics/assign`](examples/basics/assign/README.md) at its head, with the new
  provider for all five agents (step 9 of the
  [provider guide](skills/cao-provider/SKILL.md)). The record gives the
  commit, the CLI version, the model and the command, and shows that:
  1. the supervisor assigns three tasks to three analysts in parallel;
  2. it then waits on a `handoff` to `report_generator`;
  3. the inbox shows a delivered `send_message` reply from each analyst;
  4. the final report uses the template and all three results;
  5. the tool calls of the supervisor show that it did no analysis itself.

  Worker tests, a simulated reply or a prompt for one provider do not prove
  the flow. Without the record, A5 is not checked.
- **What CI does not run.** PR CI does not run every Python version that
  `pyproject.toml` supports, or every supported operating system, shell,
  provider CLI version and documented run mode. Check the behavior that
  differs there, also in the user's real PATH, shell config and install
  location, and in child processes.

### A6. Test quality

The tests prove the requirement, not only the code as written.

- **Fails on the base.** A new test fails on the base, or says that it pins
  existing behavior.
- **Real code.** A test runs the real function that the PR changes. A stub of
  that function proves nothing. Test state comes from production code, fakes
  match what the real dependency returns, and the signal that a test checks
  comes only from the path under test.
- **Changed behavior.** For each behavior that the PR adds, changes or
  removes in production code, name a test that fails if the behavior is
  wrong. A behavior is a branch, a condition, a value, a result, an error path
  or a side effect. One test can cover all the lines of one behavior. A test
  that fails only because a mutant breaks something else does not cover the
  behavior.
- **Deterministic.** Count the work, not the seconds, and assert the property,
  not a count of event-loop ticks. Use a barrier for a handoff between
  threads. Restore shared state, and keep away from the real `HOME`, `~/.aws`,
  tmux and `CAO_*` settings. Fix a flaky test at its cause, not with a retry.
- **Coverage.** The Codecov comment is information; the coverage ratchet is
  the gate.

### A7. Performance

Hot paths, loops with no limit, blocking calls and extra API calls.

- **CI cost.** A PR workflow cancels its superseded runs, but not on `main`.
  One push runs each test suite once.
- **Regex cost.** A regex on terminal output or other untrusted text runs in
  linear time. List a new provider module in
  `test/test_status_pattern_redos_guard.py`, then register or exempt each
  pattern that it reports. The guard does not check an inline pattern.
- **Isolation.** One slow, failed or waiting item does not block unrelated
  work through a shared loop, lock, connection or queue.

### A8. Operations

Logs, errors, timeouts, retries, cleanup and what an operator sees on failure.

- **Scheduled jobs.** A scheduled job has an owner and a step that opens or
  updates an issue when it fails. GitHub tells only the person who last edited
  the cron line.
- **Timeouts.** Each job and step has a timeout that fits the largest input. A
  run that cannot start or finish ends as failed or neutral; it never hangs or
  passes. A connect or idle timeout does not limit the total time. A server
  wait stays below the timeout of each client, and a limit comes from the
  settings of the process that applies it.

### A9. Maintainability

The names of new concepts, duplicate code, and contracts kept in sync.

- **Keep claims current.** Check code comments and PR claims against the code.
  Check that the PR also updates the docs, examples and changelog when behavior
  changes.

### A10. Documentation and editorial quality

Apply this check to reader-facing changes in any format, including READMEs,
guides, reference pages, release notes and blog posts. Read each changed page
in context, not just the diff. For a blog post, read from the title and preview
to the last section, including captions and author credit.

- **Read as a newcomer.** Identify the intended reader and what the page helps
  them understand or do. Put the point first. Use active voice, simple tenses
  and one main idea per sentence. Use the same term for the same thing.
  Define terms before use and put conditions before the steps that depend on
  them. Use numbered steps for a procedure. Flag filler, repeated framing,
  unexplained jargon or unsupported claims by citing the passage and explaining
  how it gets in the reader's way. Do not guess who or what wrote it.
- **Verify the content.** Trace claims, commands and examples to the relevant
  implementation, release or source. Check the prerequisites, expected
  results, and limits a reader needs. Distinguish a real run from a mock or
  illustration, and a proposal from shipped behavior. Do not run PR code.
- **Read the blog as an article.** The title and preview stand on their own.
  The opening gives a concrete problem, incident or task and why it matters.
  Show what happened, what the team learned and what limits remain. End with
  a takeaway or next step. A new or substantially rewritten post ends with a
  short, verified introduction to its credited authors. A byline is not an
  introduction. See [Writing a blog post](CONTRIBUTING.md#writing-a-blog-post)
  for an example of the standard.
- **Report coverage and impact.** In the check note, identify the material
  reviewed and what you verified even if there are no findings. Use
  `not_checked` for partial coverage and `not_applicable` only if no
  reader-facing content is affected. Use P2 if the writing keeps readers from
  understanding the main point or completing a supported task, or if a required
  author introduction is missing. Use P3 for local wording problems that do
  not stop a reader. Use P1 only for the failures in the severity table, not
  for writing style. A passing build does not replace this check or the blog
  editor's review.

## Severity

| Label | Tier | Meaning | Blocks merge |
| --- | --- | --- | --- |
| P1 | Must Fix | Breaks security, authorization, data integrity or the approved architecture; loses or corrupts data; or presents wrong results as correct. | Yes |
| P2 | Should Fix | A defect on a supported path; a missing failure, empty or partial state; or a missing coupled test, document, prompt or schema. | Yes |
| P3 | Good To Fix | A real problem that does not need a fix before the merge, such as a weak low-risk test or a minor writing problem. | No |

Severity follows the control and the impact, not the audience size or known
exploits. An old defect counts only if this PR introduces it, newly exposes it
or must fix it; set `pre_existing` for it. A red or missing CI result is not a
finding by itself: find the defect in the code. A fix is not a severity
downgrade.

## Risk level

Give the risk of the whole PR, with one to five concrete reasons. Start from
the changed paths:

- high: a path that `.github/CODEOWNERS` owns.
- medium: provider status detection, tool permissions, the MCP or API surface,
  a dependency manifest or lockfile, or another file in `scripts/`; or about
  800 changed lines or 40 changed files, not counting lockfiles.
- low: all other PRs.

Raise the level for a reason that the paths do not show, and say why. Never
lower it. A maintainer can ask for a second, independent review of a
high-risk PR.

## Approval and merge

- **The workflow never approves a PR.** After its comment, it assigns the
  maintainer who started it. If the result is No blocking findings, it also
  approves the waiting CI runs of the reviewed head. If the review accepts a P1
  or P2, it requests changes. Only a dismissal clears that request: by a later
  complete review of the PR head that accepts no P1 or P2, or by a maintainer.
- **A maintainer approves** at the head that merges. A push removes an
  approval, also "Update branch", and a review posted as a comment does not
  count. Do not approve from an AI report alone: read the change and say what
  you checked. An AI post that says that the review did not run, for example
  because of a quota or a timeout, is not a review.
- **A bypass is break-glass.** A change request does not stop an admin merge.
  Post the reason before a bypass merge. A status bypass skips CI on the
  latest `main`; a review bypass skips a person.

## Add a lesson

When a review misses a defect, add the lesson to the check that should have
found it. Keep each rule short and generic, merge it with a rule that says the
same thing, and give the source in the commit message. Only a check uses a
`### A1. Title` heading, because the workflow reads the checks from these
lines. A check with a `J` ID is a stage 1 check. The workflow needs J1, J2
and at least one line check. The workflow reads this file from the dispatched
ref; a copy in the PR is evidence only. `.github/CODEOWNERS` gives this file
to `@awslabs/multiq`.
