# Contributing Guidelines

Thank you for your interest in contributing to our project. Whether it's a bug report, new feature, correction, or additional
documentation, we greatly value feedback and contributions from our community.

Please read through this document before submitting any issues or pull requests to ensure we have all the necessary
information to effectively respond to your bug report or contribution.


## Quick start for new contributors

Find a [good first issue](https://github.com/awslabs/cli-agent-orchestrator/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22).
Ask questions in [Discussions](https://github.com/awslabs/cli-agent-orchestrator/discussions) or use the
[issue chooser](https://github.com/awslabs/cli-agent-orchestrator/issues/new/choose) to report a bug or request a feature.

1. [Fork the repository](https://github.com/awslabs/cli-agent-orchestrator/fork) on GitHub. Replace `<your-username>`
   with your GitHub username and clone your fork so `origin` points to it.

   ```bash
   git clone 'https://github.com/<your-username>/cli-agent-orchestrator.git'
   cd cli-agent-orchestrator
   git remote add upstream https://github.com/awslabs/cli-agent-orchestrator.git
   git fetch upstream
   ```

2. Start one branch per topic from the latest `upstream/main`. Use a prefix such
   as `feat/`, `fix/`, `docs/`, or `test/`. An issue number is optional
   (`fix/1234-short-name`).

   ```bash
   git checkout -b docs/quick-start upstream/main
   ```

3. Install the [development prerequisites](DEVELOPMENT.md#prerequisites), then
   install dependencies and run the quick test.

   ```bash
   uv sync --locked --all-extras --dev
   uv run pytest test/providers/test_kiro_cli_unit.py -v -k "test_initialization"
   ```

4. Make your change and run the checks that apply to it. See
   [What CI runs on your pull request](DEVELOPMENT.md#what-ci-runs-on-your-pull-request)
   and [Run All Quality Checks](DEVELOPMENT.md#run-all-quality-checks).
   Review your change against [REVIEW.md](REVIEW.md).
5. Stage the files you changed and use a Conventional Commits subject.
   Common types here include `feat`, `fix`, `docs`, `test`, `build`, and `chore`.

   ```bash
   git add CONTRIBUTING.md
   git commit -m "docs: clarify contributor setup"
   ```

6. Update your branch and push it to your fork. Use your branch name in the
   push command. Maintainers may prefer a rebase before review.

   ```bash
   git fetch upstream
   git merge upstream/main
   git push -u origin docs/quick-start
   ```

7. Open a pull request from your fork branch into `awslabs/cli-agent-orchestrator`
   on `main`. For a notable change, add a [changelog fragment](#changelog-entries)
   once you have the pull request number, then commit and push it to the same branch.


## Reporting Bugs/Feature Requests

We welcome you to use the GitHub issue tracker to report bugs or suggest features.

When filing an issue, please check existing open, or recently closed, issues to make sure somebody else hasn't already
reported the issue. Please try to include as much information as you can. Details like these are incredibly useful:

* A reproducible test case or series of steps
* The version of our code being used
* Any modifications you've made relevant to the bug
* Anything unusual about your environment or deployment


## Contributing via Pull Requests
Contributions via pull requests are much appreciated. Before sending us a pull request, please ensure that:

1. You are working against the latest source on the *main* branch.
2. You check existing open, and recently merged, pull requests to make sure someone else hasn't addressed the problem already.
3. You open an issue to discuss any significant work - we would hate for your time to be wasted.

To send us a pull request, please:

1. Fork the repository and start a topic branch as shown in the [quick start](#quick-start-for-new-contributors).
2. Modify the source; please focus on the specific change you are contributing. If you also reformat all the code, it will be hard for us to focus on your change.
3. Ensure local tests pass.
4. Check the change against [`REVIEW.md`](REVIEW.md). It holds the lessons from earlier reviews. Human reviewers and the AI review apply it.
5. Commit to your fork using clear commit messages.
6. Send us a pull request, answering any default questions in the pull request interface.
7. Pay attention to any automated CI failures reported in the pull request, and stay involved in the conversation.

GitHub provides additional document on [forking a repository](https://help.github.com/articles/fork-a-repo/) and
[creating a pull request](https://help.github.com/articles/creating-a-pull-request/).


## Property tests

Add a Hypothesis property test when a change affects a stable invariant with a
large input space (for example, status parsing, scope isolation or state
transitions). State the invariant in the test docstring and exercise inputs
beyond a handful of examples. Ordinary local pytest uses Hypothesis defaults;
CI selects the deterministic `ci` profile automatically. Run an exploratory
pass with `HYPOTHESIS_PROFILE=nightly uv run pytest <test-file>`.

On failure, rerun the test with the printed `@reproduce_failure` blob pasted
above it, or use the printed `--hypothesis-seed=<seed>` with the original pytest
command. Retain the failing example as a regression test when appropriate.

## Changelog entries

For a notable change, add `changelog.d/<PR>.<type>.md` with the pull request number,
one of `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`, or `Security`, and a
single Markdown bullet on one line. For example, `changelog.d/1469.Changed.md`
could contain `- Collect pull-request changelog fragments at release time.`
See [`changelog.d/README.md`](changelog.d/README.md) for the format. The release
bump collects these fragments alongside any hand-written `[Unreleased]` notes;
you do not need to edit `CHANGELOG.md` in your pull request.

## Feature map

[`docs/feature-map/`](docs/feature-map/README.md) describes each feature area for people and coding
agents: what exists, how to reach it, how to run it, and what usually misleads. If your change alters
how an area behaves, update that area's entry in the same PR.


## Type checking: the mypy ratchet

CI's **Code Quality** job runs `uv run python scripts/mypy_ratchet.py` instead of a bare
`uv run mypy src/`, and that step is **blocking**.

The repo carries a backlog of pre-existing type errors, recorded per file and per error code
in [`mypy-baseline.json`](mypy-baseline.json). The ratchet compares a fresh `mypy src/` run
against that baseline:

- **New errors fail the job.** A new error code in a baselined file, more of an existing one,
  or any error in a file absent from the baseline. Swapping a new error in one file for a
  deleted one in another does *not* net out — the comparison is per file per code, not a
  repo-wide total.
- **Pre-existing errors pass.** You are not asked to fix someone else's module to land your
  change.
- **Fewer errors pass**, and the step prints the command to bank the improvement.

Run it locally before pushing:

```bash
uv run python scripts/mypy_ratchet.py        # same check CI runs
uv run mypy src/                             # the raw output, if you want to read it
```

**Lowering the baseline** (good, do this freely): fix the errors, then

```bash
uv run python scripts/mypy_ratchet.py --update
```

and commit `mypy-baseline.json` alongside the fix.

**Raising the baseline** needs a reviewer's explicit OK. `--update` will happily write a
higher number, so the file itself cannot stop you — the review does. If your PR raises any
count, say in the description which file and error code went up and why the error cannot
reasonably be fixed or narrowly suppressed instead. A `# type: ignore[code]` with a comment
on the offending line is almost always the better trade than a raised baseline, because it
is visible at the site of the problem rather than in a JSON file nobody reads.

> Note: `mypy.ini` at the repo root is the config mypy actually loads; the `[tool.mypy]`
> section in `pyproject.toml` is shadowed by it and has no effect. Edit `mypy.ini`.


## Developing in GitHub Codespaces

The project runs end-to-end inside a Codespace. See [docs/codespaces.md](docs/codespaces.md)
for how to start `cao-server`, forward port `9889`, and troubleshoot 404s on the
forwarded URL.


## Recording test fixtures safely

Many provider tests use fixtures captured from **live CLI output** (see
`test/providers/fixtures/`). That output can embed personal or sensitive data —
notably login/banner lines that print your account email, and tokens that hide
inside ANSI escape sequences where they are easy to miss in review. A real
incident (#436) merged personal emails this way.

When recording or updating a live-output fixture:

- **Capture on a synthetic/throwaway account** where possible, not your personal
  or corporate account.
- **Scrub any login/banner/identity line before committing** — replace a real
  email with `user@example.com`, an account name with a placeholder, etc.
- **Skim the raw bytes, not just the rendered view.** A secret can sit next to
  ANSI escape codes and not be visible in a normal terminal render or diff.
- Prefer the reserved placeholders scanners already treat as safe:
  `user@example.com`, and for AWS the documented `AKIAIOSFODNN7EXAMPLE`.

A gitleaks secret scan runs on every PR and weekly over full history (see
[SECURITY.md](SECURITY.md#secret-scanning)); you can run it locally with
`scripts/security-scan.sh gitleaks`, or enable the optional pre-commit hook
([`.pre-commit-config.yaml`](.pre-commit-config.yaml)) with `pre-commit install`
to catch secrets before they enter a commit. The same file installs two CAO
Dojo trace hooks: the trace leak rule at commit time and the offline trace
replay at push time (see
[`examples/ui/ag-ui/cao-dojo`](examples/ui/ag-ui/cao-dojo/README.md#recorded-trace-and-drift-checks)).
If a secret ever lands, follow the
[Leak Response & Git-History Scrub Runbook](docs/security.md)
— **rotate/revoke first**, rewrite history only if warranted by the runbook's
severity triage table.


## Writing documentation

Write for a reader who is new to the page, not for someone who already knows
the change. Use the plain-English and source checks in
[check A10](REVIEW.md#a10-documentation-and-editorial-quality). For a procedure,
state what the reader needs, what to do, and what success looks like.

## Writing a blog post

The documentation site has a [blog](https://awslabs.github.io/cli-agent-orchestrator/blog)
for content that doesn't fit the reference docs: tutorials, design deep dives,
and accounts of using CAO on real work. Posts live in `docusaurus/blog/` and go
through normal pull request review.

**In scope:** tutorials and how-tos, deep dives on how a subsystem works,
orchestration patterns composed into something real, provider or MCP integration
write-ups, and case studies — including the parts that didn't work.

**Out of scope:** release announcements (`CHANGELOG.md` and GitHub Releases
already cover those, and we deliberately don't mirror them here) and product
marketing.

**Editorial review:** [@haofeif](https://github.com/haofeif) (Haofei Feng) owns
editorial review for the blog — request their review on your PR. The build
enforces structure, and [check A10](REVIEW.md#a10-documentation-and-editorial-quality)
checks how a reader will use the post. Neither replaces the editor's decision.
If you're unsure an idea fits, ask in a
[discussion](https://github.com/awslabs/cli-agent-orchestrator/discussions)
before you write; that's a cheaper conversation than a rejected draft.

To add a post:

1. Create `docusaurus/blog/YYYY-MM-DD-short-slug/index.md`. Use a *directory*
   rather than a bare `.md` file so images sit next to the post and can be
   referenced relatively (`![alt](./diagram.png)`).
2. Add front matter — `title`, `authors`, and optionally `tags`, `slug`,
   `description`, `image`:

   ```yaml
   ---
   title: Orchestrating a three-agent review pipeline
   authors: [your-github-handle]
   tags: [tutorial, orchestration-patterns]
   description: One sentence for search results and social previews.
   ---
   ```

3. Make sure you have an entry in [`docusaurus/blog/authors.yml`](docusaurus/blog/authors.yml)
   — several contributors are already seeded there from public GitHub profile
   data, so check before adding a duplicate, and correct your own name, title, or
   avatar if the seeded values aren't what you'd want on a byline. The build
   **fails** on an author with no entry, so this isn't optional. That file's
   comments also cover the optional per-author listing page.
4. Pick tags from [`docusaurus/blog/tags.yml`](docusaurus/blog/tags.yml). The
   build **fails** on an unlisted tag; adding a new one is fine, just do it in
   the same PR and say why. A post with no tags is also fine.
5. Put `{/* truncate */}` after the first paragraph or two. Everything above it
   becomes the summary on the blog index, and it must stand on its own. The build
   **fails** without it. Use that MDX comment form, not the HTML `<!-- -->` one —
   this site processes `.md` as MDX, where HTML comments are a syntax error.
6. End with a takeaway or next step, then a short **About the author** or
   **About the authors** section. Introduce the credited authors and explain
   their connection to the work. Use details they have confirmed or already
   published. Keep the front-matter byline too.
7. Verify locally before pushing:

   ```bash
   cd docusaurus
   npm install
   npm run build   # onBrokenLinks: 'throw' — a dead link fails the build
   npm run serve   # preview the built site
   ```

Style notes, mostly borrowed from how other AWS open source projects run their
blogs:

* Use [Introducing conductor mode in Kiro Crew](https://kiro.dev/blog/conductor-mode/)
  as a benchmark. It starts with a real coordination problem, explains how it
  tested the design and what failed, and ends with limits and a next step.
  Use the same standard of evidence, not the same article structure.
* Start with a real task, incident, or decision. Show what happened and what it
  taught you before giving background. For a tutorial, state what the reader
  will be able to do and show the result they should expect.
* Read the rendered post from the preview through the author introduction.
  Remove repeated setup and keep details that explain a decision, establish a
  claim, or help the reader act. Label mock data and illustrative media.
* Write for a global audience — skip regional slang and idioms.
* Avoid "easy" and "simple"; describe what a step actually involves instead.
* Avoid absolute claims ("always", "never", "guarantees") and comparisons against
  other products.
* Run every command and code sample against a released version before you publish
  it, and say which version you used.
* Link to documentation pages by site route — `[handoff](/docs/patterns/handoff)`,
  not a relative `../../docs/patterns/handoff.md` path, which Docusaurus can't
  resolve from a blog post. `scripts/validate_markdown_links.py` skips
  `docusaurus/blog/` for that reason; the site build is what checks these links.
* Give images alt text, and don't include screenshots containing personal data —
  the same scrubbing rules as test fixtures apply.

Your post is contributed under the repository's Apache-2.0 license, like any
other change.


## Finding contributions to work on
Looking at the existing issues is a great way to find something to contribute on. As our projects, by default, use the default GitHub issue labels (enhancement/bug/duplicate/help wanted/invalid/question/wontfix), looking at any 'help wanted' issues is a great place to start.


## Code of Conduct
This project has adopted the [Amazon Open Source Code of Conduct](https://aws.github.io/code-of-conduct).
For more information see the [Code of Conduct FAQ](https://aws.github.io/code-of-conduct-faq) or contact
opensource-codeofconduct@amazon.com with any additional questions or comments.


## Security issue notifications
If you discover a potential security issue in this project we ask that you notify AWS/Amazon Security via our [vulnerability reporting page](http://aws.amazon.com/security/vulnerability-reporting/). Please do **not** create a public github issue.


## Licensing

See the [LICENSE](LICENSE) file for our project's licensing. We will ask you to confirm the licensing of your contribution.
