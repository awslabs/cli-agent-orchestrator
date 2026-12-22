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
  └─► release        (bump pyproject.toml + uv.lock + devcontainer feature + changelog,
                      run the same version check publish runs, then commit + tag + ONE
                      atomic push, then a GitHub Release; the run summary says how to
                      publish it)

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
  └─► regenerate-agent-plugin (environment: release-deploy; repins the committed
                               agent-plugin packages to the version just published and
                               pushes the commit to `main`)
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
- **Used by:** `release` in `release.yml` (the version bump and tag),
  `regenerate-agent-plugin` in `repin-agent-plugin.yml` (the repin after a publish) and
  `proof` in `release-key-proof.yml` (the check in section 5, which pushes nothing). All
  three run from `main`. No other job may declare `release-deploy`: an environment's
  secrets go to every job that declares it, whether or not the job names the key.
  `test/scripts/test_publish_chain.py` walks every workflow file and checks three things:
  - these three jobs are the only ones that declare the environment;
  - every environment is a literal name, not an expression;
  - every job that names the key declares the environment, except `source` in
    `release-key-proof.yml`. That job must stay outside it, because it tests whether the
    key is also visible there. It learns only yes or no, never the value.

  A new job that needs the key has to be added to that test on purpose.
- **Deployment branches and tags:** selected branches and tags, with the branch `main` and
  nothing else. A job that declares the environment on any other ref is refused, and so
  never gets the key. Do **not** add a `v*` tag rule. A run from a tag uses the workflow
  files of the commit the tag names, so a `v*` rule would hand the key to whatever workflow
  sits on any commit someone tags. This is why the repin is a workflow of its own:
  `workflow_run` always runs the copy on `main`, while `publish-to-pypi.yml` runs from the
  tag.
- **Required reviewers:** none. The weekly release runs unattended, and the PyPI upload
  keeps its own reviewer gate on `pypi`.
- **Secret `RELEASE_DEPLOY_KEY`:** the private half of a write-enabled deploy key. Both
  rulesets on `main` list deploy keys as an `always` bypass actor, so this key pushes to
  `main` with no PR and no review. Keep it only as an environment secret.
- **Rotating the key:** add the new public key as a deploy key with write access, put the
  private key in the `release-deploy` environment secret, wait for a run that started
  after that secret's update time and proves the new key (below), then delete the old
  deploy key. An environment secret takes precedence over a repository secret of the
  same name, so changing only a repository-level `RELEASE_DEPLOY_KEY` does nothing for
  these jobs. If the old key may have leaked, delete the old deploy key at once. Then a
  release or repin fails until the new key is in place.
- **The old repository-level secret:** `RELEASE_DEPLOY_KEY` used to be a repository
  secret, which any workflow run in the repository can read, a workflow pushed on a branch
  included. It is deleted once both of these hold:
  - the `release-deploy` environment lists `RELEASE_DEPLOY_KEY`, and a run on `main` that
    started after the update time that `gh secret list` shows has proved the key (below);
  - every tag cut before the move has been published. A publish dispatched from an older
    tag runs that tag's workflow file, which still reads the repository secret.

  A repository admin then deletes it, following the steps in section 5.
- **What proves the key can push:** before deleting the repository secret, a repository
  admin runs `gh secret list --env release-deploy -R awslabs/cli-agent-orchestrator` and
  confirms that `RELEASE_DEPLOY_KEY` is listed (names only, never values), and notes the
  update time shown for it. After the environment secret is present, any of these proves
  the key works if its run started after that update time, because a job reads its secrets
  when it starts:
  - a green `release` job of `release.yml`, which pushes the release commit and its tag;
  - a green `regenerate-agent-plugin` run that pushed a repin commit;
  - a green **Release key proof** run (section 5), whose dry-run push shows that the key
    has write access.

  A green run that started before the environment secret's update time is not proof: it may
  have used the repository copy instead.
  A repin with nothing to commit checks out with the key but never pushes, so it shows
  only that the key can read. A green run alone does not prove the environment secret
  exists while a repository-level copy remains: without it, the job can use that copy.

Create the environment here before anything runs against it. A job that names an
environment which does not exist makes GitHub create it, with no rules and no secrets. The
job then runs on any ref, and reads a repository-level secret of the same name if there is
one.

> **The live setting differed (read 2026-12-01):** `release-deploy` existed with its own
> `RELEASE_DEPLOY_KEY`, but admitted tags matching `v*` as well as the `main` branch.
> If the `v*` rule is still there, remove it: no job that uses the key needs to run from a
> tag. A repository-level `RELEASE_DEPLOY_KEY` also still existed; see "The old
> repository-level secret" above.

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

`release.yml` and the repin job in `repin-agent-plugin.yml` push to `main` with the
deploy key in `RELEASE_DEPLOY_KEY`. The repin job first uses it after the PyPI
upload, so a wrong key would be found only once a release is out.

To check the key with nothing at stake, run **Release key proof**
(`release-key-proof.yml`) from `main`: `gh workflow run release-key-proof.yml --ref main`.
It declares the `release-deploy` environment, checks out with the key, reads the
remote, and does a dry-run push. It pushes nothing. Run it after the key or the
environment is created or changed. The environment must exist first (section 2).

What a green run means depends on where the key can be seen. A job in an
environment gets the environment's secret if it has one, and otherwise the
repository or organization secret of the same name. The job cannot tell which
it got. So the workflow has a second job, outside the environment, that reports
whether a secret of that name is visible there:

- **None is visible.** The key came from the environment. Green means the
  environment holds a key that can read and write this repository.
- **One is visible.** Green means a key works. It does not show that the
  environment holds one. The run carries a warning and says so in its summary.

To remove the repository-level secret:

1. Run the proof. It must be green; the warning is expected. Because of that warning,
   also check that the environment lists the secret, and that the run started after the
   secret's update time ("What proves the key can push", section 2).
2. Check that every tag cut before the key moved to the environment has been published
   (section 2). On `main`, every job that uses the key already declares the
   `release-deploy` environment. `TestWhoReadsTheReleaseKey` in
   `test/scripts/test_release_key_proof.py` lists every job that names it.
3. Delete the repository-level secret.
4. Run the proof again with the strict input, before the next release:
   `gh workflow run release-key-proof.yml --ref main -f require_environment_source=true`.
   A green run is the conclusive one. A red run says which job failed:
   - the first job: the key is still visible outside the environment, so the
     repository-level (or an organization-level) secret was not removed;
   - the proof job: the environment secret is missing or does not work. Set it
     again from the deploy key, or add a new deploy key, and repeat this step.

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

**A publish from an older tag repins twice, or its own repin job fails:**
A tag cut before the repin moved to `repin-agent-plugin.yml` carries a
`publish-to-pypi.yml` whose last job repins with the repository-level
`RELEASE_DEPLOY_KEY`. While that secret exists, the old job and **Repin agent-plugin
packages** both try, and one of them finds nothing to commit or has its push refused as a
non-fast-forward. Once the secret is deleted, the old job fails at its checkout or push.
Neither touches the PyPI upload. Check that `main` has the repin commit; if not, start
**Repin agent-plugin packages** by hand on `main` as above.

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
