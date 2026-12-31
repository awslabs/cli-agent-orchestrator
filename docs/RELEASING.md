# Releasing cli-agent-orchestrator

This project publishes to [PyPI](https://pypi.org/project/cli-agent-orchestrator/)
via GitHub Actions. The pipeline is designed so every release goes to
**TestPyPI first**, is smoke-tested, and then waits for a maintainer to approve
the production publish.

A release starts one of two ways: **every Monday at 09:17 UTC on its own**, when
something has merged since the last release, or **by hand**. Either way it stops at a
tagged GitHub Release. Publishing to PyPI normally takes **two maintainers**: one starts
**Publish to PyPI** from the tag, and a different one approves the PyPI upload — though the
`pypi` environment's `can_admins_bypass` setting lets a repo admin approve their own run and
publish alone.

## Pipeline overview

```
release.yml (weekly schedule, or manual)
  ├─► preflight      (scripts/release_preflight.py: on main, ci.yml green at the exact
  │                   commit, previous release complete, bump derived from the commits;
  │                   a scheduled run REFUSES a major and hands it to a person)
  ├─► prepare-release (no key: bump pyproject.toml + uv.lock + devcontainer feature +
  │                   changelog, run the same version check publish runs, then commit +
  │                   tag, and hand both over as a git bundle)
  ├─► push-release   (environment: release-deploy, on a runner of its own; checks the
  │                   bundle, then ONE atomic push of the commit and the tag)
  └─► github-release (no key: a GitHub Release; the run summary says how to publish it)

publish-to-pypi.yml (a maintainer dispatches `release` from the tag, or publishes a Release)
              ├─► verify-release-version (seconds: tag == pyproject.toml == uv.lock ==
              │                           devcontainer feature, and the version is on
              │                           neither TestPyPI nor PyPI; fails BEFORE the builds)
              ├─► build-wheels / build-sdist (per-platform wheels + one sdist, Web UI bundled)
              ├─► publish-testpypi (environment: testpypi, OIDC)
              ├─► smoke-test       (install from TestPyPI, verify entry points, run `cao tui`)
              └─► publish-pypi     (environment: pypi — MAINTAINER APPROVAL GATE)

repin-agent-plugin.yml (starts on `main` when a Publish to PyPI run completes, or by hand)
  ├─► published               (asks whether that run's PyPI job succeeded; no secret)
  ├─► regenerate-agent-plugin (no key: repins the committed agent-plugin packages to the
  │                            version just published, checks them, and hands the commit
  │                            over as a git bundle)
  └─► push-repin              (environment: release-deploy, on a runner of its own; checks
                               the bundle, then pushes the commit to `main`)
```

`verify-release-version` exists because v2.5.1, v2.5.2 and v2.5.4 were each tagged on
a commit that had not been bumped, built already-published filenames for ~80 minutes,
and then failed at TestPyPI with `400 File already exists`. It runs
`scripts/assert_release_version.py`, whose failure text names the remedy for the
situation it found. On the release chain it also runs `make check-agui-trace-release`,
which refuses a missing or stale CAO Dojo trace. **Release** runs both checks before it
tags, so a tree they would refuse never becomes a tag and a GitHub Release.

Authentication uses [PyPI Trusted Publishing (OIDC)](https://docs.pypi.org/trusted-publishers/) —
no API token secrets are stored in GitHub.

---

## One-time setup (maintainer, per project)

### 1. Configure Trusted Publishers

**PyPI:**
1. Go to https://pypi.org/manage/account/publishing/
2. "Add a new pending publisher" with:
   - PyPI project name: `cli-agent-orchestrator`
   - Owner: `awslabs`
   - Repository: `cli-agent-orchestrator`
   - Workflow: `publish-to-pypi.yml`
   - Environment: `pypi`

**TestPyPI:**
1. Go to https://test.pypi.org/manage/account/publishing/
2. Same values, but environment: `testpypi`

### 2. Configure GitHub Environments

In GitHub: **Settings → Environments**.

**`testpypi`** — no restrictions. (Smoke-test runs here; no approval needed.)

**`pypi`** — this is the approval gate:
- **Required reviewers:** add the maintainer team / usernames who can approve prod releases.
- **Deployment branches and tags:** restrict to tags matching `v*` so only tagged releases can promote to prod.

  > **The live setting differs (read 2026-11-02):** the `pypi` policy admits the `main`
  > branch as well as `v*` tags. The `release` chain does not rely on it: its
  > `verify-release-version` step refuses any ref that is not a tag. The `pypi` escape
  > hatch below can run from `main`, where only the tree and PyPI are checked.

**`release-deploy`** — holds the deploy key that pushes to `main`:
- **Used by:** `push-release` in `release.yml` (the version bump and tag),
  `push-repin` in `repin-agent-plugin.yml` (the repin after a publish) and
  `proof` in `release-key-proof.yml` (the check in section 5, which pushes nothing). All
  three run from `main`. No other job may declare `release-deploy`: an environment's
  secrets go to every job that declares it, whether or not the job names the key.
  How the tests hold these jobs to that, how the push is made and what is checked before it:
  [How the release key is guarded](#how-the-release-key-is-guarded).
- **Deployment branches and tags:** must be set to selected branches and tags, with the
  branch `main` and nothing else. A job that declares the environment on any other ref is
  then refused, and so never gets the key. Do **not** add a `v*` tag rule. A run from a tag
  uses the workflow files of the commit the tag names, so a `v*` rule would hand the key to
  whatever workflow sits on any commit someone tags. This is why the repin is a workflow of
  its own: `workflow_run` always runs the copy on `main`, while `publish-to-pypi.yml` runs
  from the tag.

  No test can see this setting. To check it, a repository admin opens **Settings →
  Environments → `release-deploy`** and reads the list under "Deployment branches and
  tags". It must hold one branch rule, `main`, and no tag rule. Remove anything else: no job
  that uses the key needs another ref.
- **Required reviewers:** none. The weekly release runs unattended, and the PyPI upload
  keeps its own reviewer gate on `pypi`.
- **Secret `RELEASE_DEPLOY_KEY`:** the private half of a write-enabled deploy key. Both
  rulesets on `main` list deploy keys as an `always` bypass actor, so this key pushes to
  `main` with no PR and no review. Keep it only here. Never add a repository or
  organization secret of the same name: any workflow run in the repository could read it, a
  workflow pushed on a branch included.
- **Rotating the key** (a repository admin):
  1. Create a new SSH key pair and add its public half as a deploy key with write access.
  2. Put the private half in the environment's `RELEASE_DEPLOY_KEY` secret, then delete your
     own copy. `gh secret list --env release-deploy -R awslabs/cli-agent-orchestrator` shows
     the secret's name and update time, never its value.
  3. Run the strict proof in section 5. It must start after that update time, because a job
     reads its secrets when it starts, and it must be green.
  4. Delete the old deploy key and run the strict proof again. With the old key gone, green
     means the environment holds the new one.

  If the old key may have leaked, delete the old deploy key first. A release or repin then
  fails until the new key is in place.

Create the environment here before anything runs against it. A job that names an
environment which does not exist makes GitHub create it, with no rules and no secrets. The
job then runs on any ref, without the key.

### 3. Protect the release tags

In GitHub: **Settings → Rules → Rulesets**, the tag ruleset **`protect-release-tags`**:
- **Target:** tags matching `refs/tags/v*`.
- **Rules:** restrict creations, restrict updates, restrict deletions, block force pushes.
- **Bypass list:** deploy keys (`release.yml` pushes the release commit and its tag in one
  atomic push with the release key), repository admins, and maintainers (read 2026-11-27).
  Anyone else with write access cannot create, move or delete a `v*` tag.

The `pypi` environment admits `v*` tags, and a publish runs from the tag it is dispatched
on, so the ruleset is what keeps a release tag on the commit `release.yml` (or a
maintainer) put it on. The remedies under "Troubleshooting" that delete and re-create a
tag need someone on the bypass list.

### 4. Verify Web UI build works in CI

Nothing to configure — the `build` job runs `npm ci && npm run build` in `web/`
and copies `web/dist/` into `src/cli_agent_orchestrator/web_ui/` before `uv build`.
The wheel artifact includes this per `[tool.hatch.build].artifacts` in
`pyproject.toml`.

### 5. Check the release deploy key

`push-release` in `release.yml` and `push-repin` in `repin-agent-plugin.yml` push to `main` with the
deploy key in `RELEASE_DEPLOY_KEY`. `push-release` pushes the version bump and tag with it
before the GitHub Release exists. `push-repin` first uses the key after the PyPI upload.
The repin job can be the first to use a key that does not work: when the release's tag was
not cut by `release.yml`, or when the key or its deploy key entry changed between the
release and repin runs. In those cases, the problem shows only after the release is out.

To check the key with nothing at stake, run **Release key proof**
(`release-key-proof.yml`) from `main`, with its strict input:

```bash
gh workflow run release-key-proof.yml --ref main -f require_environment_source=true
```

Its key job is laid out as the ones that push a release and a repin: it checks out the commit,
downloads a bundle, checks it as a release, and pushes through the same script, key file and
pinned host keys. The bundle holds a next patch release that a job without the key builds, and the
push is a dry run, so nothing lands. Run it each time the key, the environment,
`scripts/with_deploy_key.sh`, `scripts/verify_release_bundle.py` or
`scripts/github_known_hosts` is created or changed, before the next release. The
environment must exist first (section 2).

A green strict run means that the environment holds a key that can push to this repository,
that the host key GitHub answered with is one of the pinned ones, and that a good bundle passes
the check. It does not show that the rulesets on `main` and on `v*` tags let the key through,
because a dry run stops before GitHub applies them. It also does not run the check for a repin
(`verify_release_bundle.py repin`), the push of a repin (`push_repin.py`) or the push of a
release (`release_commit.py push`, which sends the commit and the tag together). Only the tests
cover those three before a real run. A red
one says which job failed:

- **Is the key visible outside the environment** (`source`): a repository or organization secret named `RELEASE_DEPLOY_KEY`
  exists. Delete it, and run the proof again. If it held a deploy key that still works,
  treat that key as leaked and rotate it ("Rotating the key", section 2).
- **Build a bundle to check** (`build-bundle`): this job has no key, so the key is not the
  problem. Its log says which command failed.
- **Push with the release key (dry run)** (`proof`): if the step "Check the bundle" failed, its
  log says what the check refused, and the key was not used. If the log says
  `Host key verification failed`, update the pinned host keys ("GitHub's host keys",
  under [How the release key is guarded](#how-the-release-key-is-guarded)).
  Otherwise check first that the environment admits `main` ("Deployment branches
  and tags", section 2). If it does, the environment secret is missing or does not work, so
  put in a new key ("Rotating the key", section 2).

The `source` job is there because a job in an environment gets the repository or
organization secret of the same name when the environment has none, and cannot tell which
it got. So the `source` job runs outside the environment and reports whether such a secret is
visible. Without the strict input it only warns, and a green run then shows that a key
works, not that the environment holds it.

---

## How the release key is guarded

The design behind the `release-deploy` environment and the three jobs that declare it:
`push-release`, `push-repin` and `proof`. To set the environment up, see
[section 2 of the setup](#2-configure-github-environments).

- **What the tests check:**
  `test/scripts/test_publish_chain.py` walks every workflow file and checks three things:
  - these three jobs are the only ones that declare the environment;
  - every environment is a literal name, not an expression;
  - every job that names the key declares the environment, except `source` in
    `release-key-proof.yml`. That job must stay outside it, because it tests whether the
    key is also visible there. It learns only yes or no, never the value.

  A new job that reads the key has to be added on purpose in three places: that test,
  `READERS` in `test/scripts/test_release_key_proof.py`, and
  `test/_support/release_key_pins.py`, which holds a reviewed pin of each job that names
  the key (`JOB_PINS`) and of everything outside `jobs:` in its workflow file
  (`WORKFLOW_PINS`). A change to a pinned part fails until its pin is updated, so review a
  pin update as a change to what can use the key.
  - **The pins cover** the whole job (every step, `env`, `container`, `services`, `runs-on`
    and any other key) and everything outside `jobs:` in its file, such as the triggers,
    `env` and `concurrency`.
  - **The pins do not cover** the following:
    - the contents of the scripts the jobs run, which have tests of their own, and the code
      inside pinned actions;
    - the jobs without the key in `release.yml` and `repin-agent-plugin.yml`. They decide
      whether the key job runs, and make the bundle it checks. (Every job in
      `release-key-proof.yml` is pinned.)
  - **To update a pin:** change the workflow and its copy in the same PR.
  - **Rules that hold even when a pin is updated** are in
    `test/scripts/test_release_key_proof.py`. For each of the three jobs that get the key:
    - it runs on `ubuntu-latest`, with no `container` or `services`;
    - it uses only `actions/checkout` and `actions/download-artifact`, at the commits in
      `KEY_JOB_ACTIONS` (`release_key_pins.py`);
    - it has one checkout, of `github.sha`, which keeps no credentials and sets only the
      inputs in `KEY_CHECKOUT_INPUTS`, and one download, of a named artifact, to a folder
      outside the checkout;
    - it runs only the bundle check and the push commands in the table below
      (`CHECK_COMMANDS` and `KEY_COMMANDS` in the test);
    - it and its steps have only the keys in `KEY_JOB_KEYS` and `KEY_STEP_KEYS`. So the job
      has no `env` or `defaults`, and no step has `shell`, `working-directory`, `if` or
      `continue-on-error`;
    - its steps set only the variables in `KEY_STEP_ENV`. Its workflow file sets only those in
      `KEY_FILE_ENV` for every job, and no `defaults`;
    - one step gets the key. It runs after the check, pushes the commit that the check wrote,
      and uses the same remote as the proof;
    - the bump that a release is checked against comes from the preflight (in the proof it is
      always `patch`).

    To change one of these, change the named set or the rule in the same PR. A rule
    holds `environment` too: without `release-deploy`, no step may get the key. Only the pin
    holds the rest, such as `permissions`, `needs`, `concurrency`, the job's `if`, and the
    values of `BASE_SHA` and `VERSION`. For `proof`, the rules below also hold `permissions`,
    the job's `if` and its need for `source`.
  - **Updating a pin does not lift these rules** either. They are separate named tests in
    the same file, which read the workflows and not the pins:
    - in every job that names the key, `source` included, no step sets `if`,
      `continue-on-error` or `shell`, and neither the job nor its workflow sets `defaults`. The
      job itself sets no `continue-on-error` or `strategy`;
    - `release-key-proof.yml` starts only by hand and none of its jobs holds a write
      permission;
    - every job in `release-key-proof.yml` runs in this repository and only there. None may
      have another `if`, because a skipped job does not make the run red;
    - `proof` fails on an empty key before its push. `with_deploy_key.sh` makes that check
      before it runs the push, and every push in `proof` runs through it. The script is
      compared whole from its first command to the end of that check;
    - `proof` uses the key only on the SSH address of this repository. The step that pushes
      names it in `REMOTE`, and that value is compared whole;
    - `source` reports a key that is visible outside the environment, and fails for it when
      `require_environment_source` is set. It has one step, which is compared whole. The job
      runs on `ubuntu-latest` and has only the keys in `SOURCE_JOB_KEYS`, so no `container`,
      `env` or `environment`. `proof` needs it;
    - `python3 scripts/X.py` puts `scripts/` first on `sys.path`, so `scripts/` may track
      no bytecode or extension module (a `.pyc` in `__pycache__` can run in place of the
      `.py` beside it), and no importable file or folder in it may have the name of a
      standard-library module. The names are those of the Python running the tests, the
      runner's `/usr/bin/python3` when the tests run on Linux, some modules that
      Python 3.13 and 3.14 added, and what Ubuntu's `sitecustomize` and its `apport`
      crash hook import;
    - every module that the key jobs' scripts import from `scripts/`, at any depth, has
      exactly one CODEOWNERS line, naming only `@awslabs/multiq`. The imports are read
      statically, so those scripts may not use `importlib`, `runpy`, `pkgutil`,
      `zipimport`, `builtins`, `__import__`, `exec`, `eval`, `compile`, `sys.path` or the
      other import state in `sys`. The check reads plain spellings such as `sys.path` and
      `from sys import path`, not every way to reach them. Every command in `KEY_COMMANDS` and `CHECK_COMMANDS`
      that names `python` must be written `python3 scripts/<name>.py`.
- **How a push with the key is made:** in two jobs, so that no code from the first can run
  next to the key.
  1. A job **without the key** does all the work: the bump, `uv`, the checks, the package
     build. It has no write access and does not declare the environment. It commits locally
     and uploads the commit, and for a release its tag, as a git bundle.
  2. A job **with the key** starts on a new GitHub runner and does four things:

     | Step | What it runs |
     |---|---|
     | Checkout | the commit that started the run (`github.sha`), which is reviewed `main`; no credentials are kept |
     | Download | the one bundle, to a folder outside the checkout |
     | Check | `scripts/verify_release_bundle.py`, from the checkout |
     | Push | `scripts/with_deploy_key.sh`, from the checkout; the only step that gets the key |

  The key job installs nothing and restores no cache. It uses the runner's own `python3` and
  `git`. It reads the bundle as data and never checks its commit out. So a git hook, an
  edited script or another `git` on `PATH` that the first job leaves behind is on a runner
  that the key never reaches.

  | Key job | Command that runs with the key |
  |---|---|
  | `push-release` | `scripts/release_commit.py push` (`git push --atomic --force-with-lease`, the commit and the tag) |
  | `push-repin` | `scripts/push_repin.py` (`git push --atomic --force-with-lease`, the commit; if that fails, `git fetch` of `main`) |
  | `proof` | `git push --dry-run` |

  `with_deploy_key.sh` writes the key to a 0600 file under `$RUNNER_TEMP`, pushes over SSH
  with that key only, and removes the file when the command succeeds, fails or is cancelled.
  Each push to `main` names the commit that the run started from, and git refuses the push if
  `main` is not at that commit any more. That holds if `main` moved forward, and also if
  someone reset it to an older commit. Nothing lands: start a new run. Re-running the failed one
  keeps the old commit, so it fails again. `--force-with-lease` would also replace `main` with a
  commit that is not on top of it, but the bundle check refuses such a commit before the push.
  One case ends green although the push failed: `push-repin` finds that `main` is on top of the
  commit that the run started from and has the same files under `REPIN_PATHS` as the repin. So
  `main` already holds this repin or an equal one: the push landed and only GitHub's reply was
  lost, or an overlapping repin run got there first.
  The bundle is kept for one day, so re-running only the key job after that fails at the
  download: start a new run.
- **What the bundle check guarantees:** what is pushed is one commit on top of the
  checked-out commit, and nothing else.
  - The bundle's objects are undamaged, and it holds one new commit. Its only refs are `HEAD`
    and, for a release, the tag, and both point at that commit. It may hold other objects, such
    as a file that the commit does not use. Those stay on the runner and are never pushed.
    Bytes after the pack are refused when `git index-pack` echoes them, and otherwise ignored.
    They are never stored, used or pushed.
  - Its author, committer and whole message are the ones the workflow sets.
  - It changes only allowed files, with no mode change, symlink or submodule. For a release
    these are edits to `RELEASE_FILES` and deletions of changelog fragments that are regular
    files (`scripts/release_commit.py`). For a repin they are regular files under
    `REPIN_PATHS` (`scripts/release_preflight.py`), which it may add, change or delete.
  - `git diff` shows everything it changes. A tree with an empty directory, or with a file mode
    that git does not write, is refused. The tree of the commit that the run started from is
    checked in the same way, so an odd entry that is already on `main` is refused too (see
    Troubleshooting).
  - For a release, the tag and `pyproject.toml` have the version that the preflight's bump
    makes from the checked-out commit. The key job works it out itself, with the rule in
    `scripts/bump_version.py`.
- **What the bundle check does not cover:** the commit's dates, and the content of the allowed
  files. The author and committer dates can be any that git accepts, in the past or the future,
  so do not take them as the time of the release. For the files, it checks which ones change,
  and the version, not every byte that the first job wrote. If something in the first job is
  malicious, such as a compromised `uv`, it can still put a bad dependency in `uv.lock`, other
  settings in `pyproject.toml`, false text in the changelog, or a bad file in the agent-plugin
  packages, and that lands on `main` without review. After a release or a repin, the diff of
  the bot's commit shows what landed. For a release, look at it before you approve the PyPI
  upload.
- **The uv cache is off** (`enable-cache: false`) in every job of these workflows that uses
  `setup-uv`. By default, except in a run that `workflow_run` starts, `setup-uv` restores a
  cache that any workflow run on `main` can write, so a job that is not part of a release could
  put a changed package into one. The jobs download their packages again instead, which takes a
  little longer.
- **GitHub's host keys:** pinned in `scripts/github_known_hosts`, copied from
  [GitHub's SSH key fingerprints](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)
  on 2026-12-29. If GitHub rotates a host key, the push fails with
  `Host key verification failed` and nothing lands. To update the pin:
  1. Copy the new `github.com` lines from that page into `scripts/github_known_hosts`, and
     change the date in its header. Do not use `ssh-keyscan`: it trusts whatever answers.
  2. Copy the new SHA256 fingerprints from the same page into
     `test_the_pinned_host_keys_are_the_ones_github_publishes` in
     `test/scripts/test_with_deploy_key.py`. The test fails if a key and its fingerprint
     disagree.
  3. Merge that in a reviewed PR, run the proof in
     [section 5 of the setup](#5-check-the-release-deploy-key), then run the release or repin
     again.

---

## The weekly release

**Why it exists:** releases used to wait for someone to remember to cut one, and fixes,
some of them security-relevant, sat unreleased on `main` for weeks (#651).

**What it does, every Monday at 09:17 UTC** (UTC all year; cron does not follow
daylight saving):

1. Finds the previous release: the newest `vX.Y.Z` tag on `main`. Tags such as
   `v2.6.0rc1` are ignored.
2. If nothing has merged since, it stops. The run is green and nothing is released. The
   bot's own `chore(agent-plugin): repin packages to vX.Y.Z` commit, which
   `repin-agent-plugin.yml` pushes after every publish, does not count as something merged.
3. Works out the version bump from the commit messages
   ([Conventional Commits](https://www.conventionalcommits.org/)):

   | The commits since the last release contain | Bump |
   |---|---|
   | a subject with `!` (`feat!: …`, `build(deps)!: …`) or a `BREAKING CHANGE:` footer | **major**: refused, see below |
   | a `feat:` or `feat(scope):` subject | minor |
   | anything else | patch |

   Only the **subject** and the **footer** count, which is where the spec puts these
   markers. A `BREAKING CHANGE:` quoted in the middle of a description, in a code block
   or after `>`, does not make a release major.
4. Releases: bumps, tags and creates the GitHub Release, then **stops**. The run summary
   says how to publish it: a maintainer dispatches **Publish to PyPI** from the new tag
   with `environment: release` (TestPyPI, the smoke test, then the PyPI upload), and a
   **different** maintainer approves the upload. The `pypi` environment will not let the
   one who dispatched approve their own run.

   Until that release is on PyPI, the next Monday refuses ("not verifiably on PyPI"), so
   an unpublished release is never skipped over.

**When it refuses** (the run is red and nothing is bumped, tagged or published):

| The run says | Why | What to do |
|---|---|---|
| `a scheduled run never cuts a major release` | A commit since the last release is marked breaking. A major is never cut with nobody watching. | If it really is breaking, run **Release** by hand with `bump=major`. Every scheduled run refuses until then. |
| `carry a breaking-change marker outside the subject and the footer` | A body line looks like a breaking marker. In a squash merge it can be a real break from one of the squashed commits, so the schedule cannot tell. | Read the line in the run summary. Run **Release** by hand: `bump=major` if it is breaking, otherwise the bump the summary shows. |
| `ci.yml is '…' at <sha>` | CI is missing, still running, or red for that exact commit. | Wait for CI or fix `main`. The next Monday tries again. |
| `the previous release vX.Y.Z is not a published GitHub Release` / `not verifiably on PyPI` | The last release has not been published to PyPI yet, or stopped half way. The schedule never skips past it. | Dispatch **Publish to PyPI** with `environment: release` from that tag, and have another maintainer approve; or finish or supersede it by hand. |

## Cutting a release by hand

1. Trigger **`Release`** workflow via Actions → "Run workflow" on `main`:
   - Pick `patch`, `minor`, or `major`. The run summary warns you if the commits call
     for a different bump, and if the previous release is incomplete.
   - It refuses to run from any branch but `main`, or on a commit whose `ci.yml` run is
     not green.
   - `release.yml` bumps `pyproject.toml`, `uv.lock` and the devcontainer feature, runs
     the same version check `verify-release-version` will, then commits, tags
     `v<version>`, pushes both in one atomic push, and creates a GitHub Release.
   - The changelog is not generated from commit subjects. The bump promotes the single
     `## [Unreleased]` section to `## [X.Y.Z] - YYYY-MM-DD`, inserts a fresh empty
     `## [Unreleased]` above it, and merges validated `changelog.d/<PR>.<type>.md`
     fragments into the promoted section. The release commit includes the deletion of
     collected fragments. A missing or duplicate heading refuses the release. An empty
     Unreleased section is allowed because the release policy derives whether to release
     from commits, and changelog entries are not a preflight requirement.
   - If `uv lock` would change anything in `uv.lock` beyond this project's own version
     line, the bump refuses: the release commit goes to `main` without a PR, so it may
     carry the bump and nothing else. Relock `main` in a reviewed PR first.
2. A GitHub Release created by the workflow does not start **`Publish to PyPI`**: a
   release made with the workflow's own token triggers no workflows. Start it yourself:
   Actions → **Publish to PyPI** → "Run workflow", **use workflow from the tag**
   `v<version>`, `environment: release`. You are then that run's actor, so another
   maintainer approves the PyPI step. It runs:
   - `verify-release-version` refuses, in seconds, a tag whose version
     `pyproject.toml`, `uv.lock` and the devcontainer feature do not all carry, or
     that TestPyPI or PyPI already serves.
   - `build-wheels` and `build-sdist` run (per-platform wheels + sdist with Web UI bundled).
   - `publish-testpypi` publishes to TestPyPI.
   - `smoke-test` installs from TestPyPI and runs `cao --help`, `cao-server --help`,
     `cao-mcp-server --help`.
   - `publish-pypi` **pauses** waiting for a maintainer to approve in the `pypi`
     environment. A required reviewer clicks **Review deployments → Approve**
     on the Actions run to ship to prod.
3. When that run completes, **Repin agent-plugin packages** starts on `main` by itself. If
   the run's PyPI job succeeded, it repins the committed agent-plugin packages to the new
   version and pushes `chore(agent-plugin): repin packages to v<version>` to `main`. If the
   PyPI job did not run (a `testpypi` dispatch), it does nothing.

### Full release chain from a tag (`environment: release`)

Runs exactly what a published GitHub Release runs: `verify-release-version` (tag, tree
and both indexes), the builds, `publish-testpypi`, `smoke-test`, then `publish-pypi`
behind the maintainer approval gate. This is how both the weekly release and a hand-cut
release reach PyPI: a maintainer dispatches it from the `v*` tag `release.yml` pushed,
and another maintainer approves. Dispatched from a branch instead of a `v*` tag, it fails
in `verify-release-version`.

### Manual TestPyPI-only publish (no release)

Sometimes you want to sanity-check a build without cutting a real release:

1. Actions → **Publish to PyPI** → "Run workflow"
2. Select `environment: testpypi`
3. `verify-release-version` checks that `pyproject.toml`, `uv.lock` and the
   devcontainer feature agree, and that this version is **not already on TestPyPI**
   (only TestPyPI is asked; PyPI state does not matter for this path). TestPyPI never
   accepts a filename twice, so a sanity-check build needs a version that has not
   been uploaded there before. If you dispatch from a `v*` tag, the tag is compared
   with the tree as well.
4. Then `build-wheels` + `build-sdist` + `publish-testpypi` run. Smoke-test and prod
   steps are skipped.

### Manual PyPI publish (escape hatch)

If a release was cut but the auto-pipeline failed partway through and you need
to retry the prod step:

1. Actions → **Publish to PyPI** → "Run workflow"
2. Select `environment: pypi`
3. Dispatch it from the `v*` tag. `verify-release-version` then compares the tag with the
   tree (the `pypi` environment's live policy also admits `main`, where only the tree is
   checked) and checks the version is not already on PyPI. Then the
   builds run, `publish-testpypi` + `smoke-test` are skipped (they already ran), and
   `publish-pypi` hits the maintainer approval gate.

---

## Troubleshooting

Several remedies below delete a `v*` tag and create it again. Only someone on the
`protect-release-tags` bypass list can do that (One-time setup, step 3).

**The agent-plugin packages were not repinned after a publish:**
Look at the **Repin agent-plugin packages** run for that publish. If it failed, or never
ran, start it by hand: Actions → **Repin agent-plugin packages** → "Run workflow" on
`main`. It repins to the version `main`'s `pyproject.toml` carries, once PyPI serves it,
and does nothing if the packages already match. Dispatched from any other branch or a tag,
it is refused.

**"Check the release bundle" or "Check the repin bundle" fails:**
The log says what was refused, and nothing was pushed. A changed file that is not allowed, a
second commit or a wrong author means the job before it made something it should not. Read
that job's log and find out why before you start a new run.

The check also checks the tree of the commit that the run started from. If the log refuses
the tree of that commit, the job before it did nothing wrong: `main` itself holds the odd
entry, and every new run fails until `main` changes. Make a new branch from the current
`main`, commit any change there with git, merge it, and start a new run. Git writes the tree
again without the odd entry. A branch made before the entry landed can keep it when merged.

**The push fails because `main` moved or was reset:**
A commit landed on `main` after the run started, or someone reset `main` to another commit.
Git then says `stale info`. Nothing was pushed. If "Push the repin commit" is green all the
same, `main` already holds this repin or an equal one and there is nothing to do. Otherwise start
**Release** or **Repin agent-plugin packages** again as a new run. Do not re-run the failed one.

**"pending publisher" error on first publish:**
Expected. PyPI marks the publisher pending until the first successful run. After
that it becomes permanent.

**Smoke-test fails with "No matching distribution":**
TestPyPI index can take up to a minute to propagate. The workflow sleeps 30s;
if that's not enough, increase it or retry.

**Approval required but button missing:**
Check `Settings → Environments → pypi → Required reviewers`. You must be listed
there.

**`verify-release-version` fails ("tag vX.Y.Z names X.Y.Z but pyproject.toml says ..."):**
The tag was placed on a commit that was not bumped. Re-running the workflow on the
same tag fails the same way, because it checks out the same tree. Merge a
`chore: release vX.Y.Z` PR that bumps `pyproject.toml`, `uv.lock` and
`.devcontainer/features/cao/devcontainer-feature.json` together (the shape of #899),
then delete the tag and its GitHub Release and re-create both on that merge commit.

**Release, or `verify-release-version`, fails ("trace missing or stale"):**
The published CAO Dojo AG-UI trace
(`examples/ui/ag-ui/cao-dojo/trace/cao-dojo-trace.ndjson`) is missing, or was recorded
against an older committed shape file. PRs only warn about this, because re-recording
needs a logged-in Claude Code. **Release** runs the same check before it tags, so in
the usual case nothing was tagged: someone with Claude Code runs `make record-agui-trace`
on `main`, merges the result, and runs **Release** again. If a tag and GitHub Release
already exist (a tag created by hand, say), re-create them on that merge commit. The
check reads two committed files and needs no server or network
(`make check-agui-trace-release` reproduces it locally).

A maintainer without Claude Code can still publish an already-tagged version through
the `pypi` dispatch (see "Manual PyPI publish (escape hatch)"): the trace check runs
only on the release chain, not on the `testpypi` or `pypi` dispatches. That publishes
with the stale trace, so record it before the next release.

**`verify-release-version` fails ("... is already on https://test.pypi.org"):**
An earlier run of this version reached TestPyPI before failing later in the
pipeline. Neither index accepts a filename twice, so the version is spent: bump to
the next patch version through a `chore: release` PR and re-create the tag and
Release on it.

**Release preflight refuses a major, or a marker outside a subject or footer:**
See the table under "The weekly release". The schedule will not guess; run **Release** by
hand with the bump you intend.

**Release fails at "Bump version and promote the changelog" with "`uv lock` changed N
line(s) of uv.lock beyond the cli-agent-orchestrator version":**
The uv on the runner would rewrite more of the lock than the version line, usually
because the lock was written by a different uv. Nothing was committed. Relock `main` in
a reviewed PR with the uv CI uses (`uv lock`, then check the diff), then release again.
