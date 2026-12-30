# Development Guide

This guide covers setting up your development environment and running tests for the CLI Agent Orchestrator project.

## Prerequisites

- Python 3.11 or higher
- [uv](https://docs.astral.sh/uv/) - Fast Python package installer and resolver
- Git
- tmux 3.3 or later (for running the orchestrator and integration tests)

## Getting Started

### 1. Clone the Repository

[Fork the repository](https://github.com/awslabs/cli-agent-orchestrator/fork)
on GitHub. Replace `<your-username>` with your GitHub username so `origin`
points to your fork. The `upstream` remote points to the awslabs repository.

```bash
git clone 'https://github.com/<your-username>/cli-agent-orchestrator.git'
cd cli-agent-orchestrator/
git remote add upstream https://github.com/awslabs/cli-agent-orchestrator.git
```

### 2. Install Dependencies

The project uses `uv` for package management. Install all dependencies including development packages:

```bash
uv sync --locked --all-extras --dev
```

This command:
- Creates a virtual environment (if one doesn't exist)
- Installs all project dependencies, including optional extras such as `agui`
- Installs development dependencies (pytest, coverage tools, linters, etc.)

CI installs with the same flags. Plain `uv sync` leaves out the optional extras, and the
default test suite then fails to import tests that need them (for example, `ag_ui`).
`--locked` makes the install fail if `uv.lock` is out of date with `pyproject.toml`,
as it does in CI, instead of quietly re-resolving.

### 3. Verify Installation

```bash
# Check that the CLI is available
uv run cao --help

# Run a quick test to ensure everything is working
uv run pytest test/providers/test_kiro_cli_unit.py -v -k "test_initialization"
```

## Developing in GitHub Codespaces

If you prefer a pre-configured cloud environment, the project runs end-to-end inside a GitHub Codespace. See [docs/codespaces.md](docs/codespaces.md) for the server start command, port forwarding, and troubleshooting tips.

## Web UI Development

The web UI is a React + Vite + Tailwind app in `web/`.

```bash
# Install frontend dependencies
cd web/
npm install

# Start dev server (hot-reloads on file changes)
npm run dev        # http://localhost:5173

# Build for production (outputs to src/cli_agent_orchestrator/web_ui/)
npm run build
```

> **Important:** The build step is required before installing the package with
> `uv tool install .`. Skipping it leaves `web_ui/` empty and causes `cao-server`
> to return `404 Not Found` on every request to the web UI.
> Run `npm run build` from `web/` first, then reinstall:
> ```bash
> cd web && npm run build
> uv tool install --reinstall .
> ```

The Vite dev server proxies API calls to the backend at `localhost:9889`. Make sure `cao-server` is running before starting the frontend.

## Running Tests

> **Recording test fixtures?** Provider fixtures are captured from live CLI
> output and can embed secrets/PII (including in ANSI escape streams). Record on
> a synthetic account and scrub identity/banner lines before committing — see
> [CONTRIBUTING.md](CONTRIBUTING.md#recording-test-fixtures-safely). A gitleaks
> scan gates every PR; run it locally with `scripts/security-scan.sh gitleaks`.

**The suite never touches your real home.** `test/conftest.py` points `HOME` at a
throwaway directory for the whole session and unsets the variables that relocate
CAO's or a provider's config root (`CAO_HOME_DIR`, `CAO_TMP_DIR`, `KIRO_HOME`,
`CODEX_HOME`, `GROK_HOME`, the `XDG_*_HOME` dirs and others), so
`~/.aws/cli-agent-orchestrator`, `~/.gemini`, `~/.kiro` and the rest resolve under
it, as on a fresh CI runner. Exactly two things are kept:

- a root variable that already points under the system temp directory, such as
  `CAO_HOME_DIR=$(mktemp -d) uv run pytest ...`; a root anywhere else, inside or
  outside your home, is unset;
- `RUSTUP_HOME` and `CARGO_HOME`, which keep pointing at your `~/.rustup` and
  `~/.cargo` so `test_no_ffi_guard` can run `cargo metadata`. cargo may update its
  own `~/.cargo/.global-cache` while it does.

**The suite never reaches your tmux server either.** CAO's agents run inside tmux,
so pytest is often started from a tmux pane, where `TMUX` names that pane's
server. `test/conftest.py` removes `TMUX` and `TMUX_PANE` and points `TMUX_TMPDIR`
at a fresh directory under `/tmp` (short, because macOS caps a socket path at
about 104 bytes), and stops any server a test left there when the session ends.
Each `pytest -n` worker gets its own directory. Sessions that keep the real
`HOME` (below) keep the real tmux environment too.

**Rule for any code or test that runs tmux:** either clear `TMUX` and `TMUX_PANE`
from the environment it runs with (`env -u TMUX -u TMUX_PANE`, or pop them from
the `env` dict) *and* set a private `TMUX_TMPDIR`, or address the server
explicitly with `-S <socket>` or `-L <name>`. Neither half of the first option
works alone. `TMUX_TMPDIR` on its own is not isolation inside tmux: tmux gives
`TMUX` priority, so `dict(os.environ, TMUX_TMPDIR=tmp)` still reaches the server
you are working in, and a `kill-server` there ends every session on it. Clearing
`TMUX` without a private `TMUX_TMPDIR` reaches the default socket, which is
usually the same server. Never run a bare `tmux kill-server` outside the test
harness. `test/test_tmux_isolation.py` checks the harness side of this.

**A session that keeps the real `HOME` keeps the real tmux environment, and the
harness stops no tmux server for it.** That is any session with
`CAO_TEST_REAL_HOME=1` (which overrides the rest; `=0` forces isolation), an `-m`
expression that selects `e2e` (`-m e2e`, `-m "e2e or x"`), or a test path with a
component named exactly `e2e` (`test/e2e/...`, even with `-m "not e2e"`;
`test_e2e_x.py` does not count) or `test_kiro_cli_integration.py`. CAO starts
every tmux server with `exit-empty off`, so a server a test starts there keeps
running after pytest exits. To run such a session on a private tmux, give it a
private `TMUX_TMPDIR` with `TMUX` and `TMUX_PANE` cleared
(`env -u TMUX -u TMUX_PANE`); otherwise the tests reach your own server. Before
removing that directory, stop its server, in the same `EXIT` trap, kill first
and then `rm` (the directory is under `/tmp` because of the socket-path cap):
`export TMUX_TMPDIR="$(mktemp -d /tmp/cao-tmux.XXXXXX)"`, then
`trap 'env -u TMUX -u TMUX_PANE tmux -S "$TMUX_TMPDIR/tmux-$(id -u)/default" kill-server 2>/dev/null; rm -rf "$TMUX_TMPDIR"' EXIT`.

The suite also never runs a coding-agent CLI for memory compilation or lint: the
LLM client is stubbed to "none" unless a test installs its own.

Sessions that select E2E tests or `test_kiro_cli_integration.py` keep the real
`HOME`, because they drive authenticated provider CLIs. `CAO_TEST_REAL_HOME=1`
keeps it for any session and `CAO_TEST_REAL_HOME=0` forces isolation; a single
test opts out with `@pytest.mark.real_home`. Under `pytest -n`, each worker takes
the controller's decision, so `-n` with E2E keeps the real `HOME` too.

### Keyless Orchestration E2E

Install `tmux`, then run the same keyless `mock_cli` suite as CI:

```bash
(
PRIVATE_TMUX=$(mktemp -d /tmp/cao-e2e.XXXXXX)
trap 'env -u TMUX -u TMUX_PANE TMUX_TMPDIR="$PRIVATE_TMUX" tmux kill-server 2>/dev/null || true; rm -f "$PRIVATE_TMUX/tmux-$(id -u)/default"; rmdir "$PRIVATE_TMUX/tmux-$(id -u)" "$PRIVATE_TMUX"' EXIT
env -u TMUX -u TMUX_PANE -u PYTEST_ADDOPTS TMUX_TMPDIR="$PRIVATE_TMUX" CAO_MUST_RUN=e2e-mock uv run pytest -p no:cacheprovider -q --no-cov -o 'addopts=' -m e2e test/e2e/test_mock_cli_orchestration.py
)
```

The tests start an isolated `cao-server` and use a real tmux session with the
deterministic `mock_cli` fixture; no provider account or secrets are needed. If
you run pytest from any shell, follow the private-`TMUX_TMPDIR` instructions above
to avoid leaving a tmux server on the default socket.

The same job then runs the real Claude Code CLI against a fake Anthropic
endpoint that the test starts on 127.0.0.1 and scripts turn by turn. It needs a
`claude` binary on `PATH` (or `CAO_E2E_CLAUDE_BIN`), but no key and no model
call; `$HOME` is redirected, so your own Claude login is never read:

```bash
CAO_E2E_CLAUDE_BIN="$(command -v claude)" CAO_MUST_RUN=e2e-claude-fake env -u PYTEST_ADDOPTS uv run pytest -p no:cacheprovider -q --no-cov -o 'addopts=' -m e2e test/e2e/test_claude_code_fake_llm.py test/e2e/test_cao_shelf_claude_code.py
```

The first file (`test_claude_code_fake_llm`) tests handoff and MCP wiring.
The second (`test_cao_shelf_claude_code`) drives the CAO Shelf backend
(shelf-core `Actions`, wired as `cao_shelf/http.py` does). A model chosen at
Start must reach CAO and the request that Claude Code sends to the model API.
With no model, Claude Code uses its own default. A model that the provider does
not apply (`mock_cli`) must come back as `model_honored: false`. A Shelf Ask
must reach the agent, and a Shelf Stop must end the session. Both share the
`fake_llm` and `claude_cao_server` fixtures from `test/e2e/conftest.py` and
helpers from `test/e2e/claude_fake.py`. They start their own private tmux
server under `/tmp` and stop it when the module finishes.

### Unit Tests

Most tests mock external dependencies, but the default invocation is not unit-only: its
marker filter matches CI's (`-m "not e2e"`), so it also collects every `integration`-marked
test, including ones that spawn a real `cao-server` subprocess or drive real tmux. See
[Integration Tests](#integration-tests) below.

```bash
# Run the default suite (same marker filter CI uses — see "What CI runs" for the
# path differences that remain)
uv run pytest -v

# Run with coverage report
uv run pytest --cov=src --cov-report=term-missing -v

# Run specific test file
uv run pytest test/providers/test_claude_code_unit.py -v

# Run specific test class
uv run pytest test/providers/test_codex_provider_unit.py::TestCodexBuildCommand -v

# Fast inner loop: mocked-only, skips both e2e and integration tests
uv run pytest -m "not e2e and not integration" -v
```

### Integration Tests

Integration tests require the provider CLI to be installed and authenticated. They are
collected by the default invocation (its marker filter only excludes `e2e`), but each
provider-specific module also carries its own `skipif` on an environment/CLI check, so
without that CLI present it collects-and-skips rather than failing:

```bash
# Run integration tests for a specific provider (example: Kiro CLI)
uv run pytest test/providers/test_kiro_cli_integration.py -m integration -v

# Exclude integration tests too (the fast, mocked-only inner loop)
uv run pytest test/providers/ -m "not e2e and not integration" -v
```

The default pytest configuration is the contributor unit-suite entry point, and its marker
selection now matches CI's: `-m 'not e2e'` excludes only the e2e-marked tests outside
`test/e2e/`. `test/test_suite_selection.py` pins this — it asserts that a plain contributor
run DOES collect an `integration`-marked test. A command-line `-m` replaces the configured
marker rather than composing with it, so append `and not integration` explicitly (as above)
if you want the narrower, mocked-only loop.

### E2E Tests

The E2E tests share two session-scoped autouse fixtures in
`test/e2e/conftest.py`: `require_cao_server` starts a managed CAO server, so no
test needs a manually started `cao-server`, and `require_tmux` skips the tests
when tmux is missing. The tests in `test/e2e/script_runner` and
`test/e2e/examples` override both with no-ops and need no server, tmux or
provider CLI.

Most of the other tests also need authenticated CLI tools. These need no
provider account or secrets:

- `test_mock_cli_orchestration.py`: run it with the private-socket command in
  [Keyless Orchestration E2E](#keyless-orchestration-e2e).
- `test_claude_code_fake_llm.py`, `test_cao_shelf_claude_code.py`: need a
  `claude` binary and start their own server.
- `test_herdr_app_backend_e2e.py`: needs `herdr-core`.

```bash
# Run all E2E tests
uv run pytest -m e2e test/e2e/ -v

# Run E2E tests for a specific provider
uv run pytest -m e2e test/e2e/ -v -k codex
```

### Run All Tests

```bash
# Run everything except E2E (the `addopts` in pyproject.toml deselects e2e by default)
uv run pytest -v

# Same, with coverage for all modules
uv run pytest --cov=src --cov-report=term-missing -v

# Run tests in parallel (faster)
uv run pytest -n auto
```

### What CI runs on your pull request

CI (`ci.yml`, `cargo-deny.yml`, `secret-scan.yml`, `zizmor.yml`) runs on every pull request,
whatever its base branch (`main` or a release branch such as `3.0-beta1`). Only `ci.yml` and
`zizmor.yml` also run on pushes to `main` and `3.*` branches. `cargo-deny.yml` and
`secret-scan.yml` have no push trigger: they run on pull requests, the merge queue and a
weekly schedule.

Run this before opening a PR — it is the exact command in `.github/workflows/ci.yml`. It
uses the same `-m "not e2e"` marker filter as the default unit-test command above, but is
not a superset of it: it additionally `--ignore`s the authenticated Kiro provider
test and `test/e2e` (which includes both live-provider and keyless tests). Over
`test/` it collects a slightly *smaller* population, with coverage scoped to
`src/cli_agent_orchestrator` instead of all of `src`:

```bash
uv run pytest test/ \
  --ignore=test/providers/test_kiro_cli_integration.py \
  --ignore=test/e2e \
  -m "not e2e" \
  --cov=src/cli_agent_orchestrator --cov-report=term-missing -v

uv run python scripts/validate_markdown_links.py
```

### Tests that need extra tools

`test/examples/test_remote_runners_manifests.py` checks the remote-runner Kubernetes
example. Its rendered-overlay tests need `kubectl` (for `kubectl kustomize`), and its
tests of the EKS `deploy.sh` (run against stub `aws`, `kubectl` and `docker`, without
reaching AWS or a cluster) need `kubectl` and `openssl`. Without them those tests are
skipped, not failed, which is about half of that module; run with `-rs` to see the
skips. Install `kubectl` and `openssl` to run them.

The separate **E2E (mock_cli)** CI job runs the same `mock_cli` pytest selection on a
fresh runner with the default tmux socket and `--basetemp` for pytest's temp
files. Unlike the local command in [Keyless Orchestration E2E](#keyless-orchestration-e2e),
its mock_cli step (Run keyless orchestration e2e) does not set a private
`TMUX_TMPDIR` or stop a tmux server afterward. The job's real Claude Code step
(Run real Claude Code e2e against a fake model) does both: its fixture starts a
private tmux server under `/tmp` and stops it at teardown. That step covers only
the Claude Code version that `CLAUDE_CODE_VERSION` in
`.github/actions/install-claude-code/action.yml` pins. Screen layouts that
`claude_code.py` handles from later releases are not exercised there until the
pin moves.

### Test Markers

Tests are organized with pytest markers:

```bash
# Run only integration tests
uv run pytest -m integration -v

# Skip slow tests
uv run pytest -m "not slow" -v

# Run only async tests
uv run pytest -m asyncio -v
```

## Code Quality

### Formatting

The project uses `black` for code formatting:

```bash
# Format all Python files
uv run black src/ test/

# Check formatting without making changes
uv run black --check src/ test/
```

### Import Sorting

The project uses `isort` for organizing imports:

```bash
# Sort imports
uv run isort src/ test/

# Check import sorting without making changes
uv run isort --check-only src/ test/
```

### Type Checking

The project uses `mypy` for static type checking, gated by a per-file ratchet against a
committed baseline (see [CONTRIBUTING.md](CONTRIBUTING.md#type-checking-the-mypy-ratchet)):

```bash
# Run the blocking gate (what CI runs)
uv run python scripts/mypy_ratchet.py

# Run mypy directly for raw, unfiltered output
uv run mypy src/
```

### Run All Quality Checks

```bash
# Format, sort imports, lint for dead code, type check, and run tests
uv run black src/ test/
uv run isort src/ test/
uv run ruff check --config pyproject.toml --no-respect-gitignore src/ test/ examples/ .github/pr-review/
uv run python scripts/mypy_ratchet.py
uv run pytest -v
```

A ruff F841 (local assigned but never read) is not always dead code to delete. It can be
a value the code was supposed to read: issue #752 was exactly that, a computed readiness
marker that nothing consulted, and the fix (#992) was to read it, not remove it. Before
deleting the assignment, ask what should have been reading it.

### Validate Markdown Links

Validate maintained local Markdown paths and heading fragments:

```bash
uv run python scripts/validate_markdown_links.py
```

## Development Workflow

### 1. Create a Feature Branch

```bash
git fetch upstream
git checkout -b feat/your-feature-name upstream/main
```

### 2. Make Changes

Edit code in `src/cli_agent_orchestrator/`

### 3. Add Tests

Add or update tests in `test/`

### 4. Run Tests Locally

```bash
# Run the default suite (matches CI's marker filter; excludes E2E, includes integration)
uv run pytest -v

# Run the larger CI suite with coverage (see the exact command above)
uv run pytest test/ --ignore=test/providers/test_kiro_cli_integration.py \
  --ignore=test/e2e -m "not e2e" --cov=src/cli_agent_orchestrator \
  --cov-report=term-missing -v
```

### 5. Check Code Quality

```bash
uv run black src/ test/
uv run isort src/ test/
uv run ruff check --config pyproject.toml --no-respect-gitignore src/ test/ examples/ .github/pr-review/
uv run python scripts/mypy_ratchet.py
```

### 6. Commit and Push

```bash
git add .
git commit -m "feat: add a provider setup check"
git push -u origin feat/your-feature-name
```

### 7. Create Pull Request

On GitHub, open a pull request from your fork branch into
`awslabs/cli-agent-orchestrator` on `main`. CI will automatically run tests
and code quality checks.

## CI/CD

### Informational PR risk label

`scripts/risk_label.py` reads a JSON array of changed files from stdin; each file has
`path`, `additions`, and `deletions` fields, and may include `previous_path` on renames.
It prints a JSON label with matched rules,
then one human-readable line. CODEOWNERS-owned paths are `risk: high`; unowned sensitive
paths or changes of at least 800 non-lockfile lines or 40 non-lockfile files are
`risk: medium`; the rest are `risk: low`. The thresholds are placeholders pending
the sensitive-path policy and limits planned in [issue #1350](https://github.com/awslabs/cli-agent-orchestrator/issues/1350).
The currently implemented sensitive-path list is `PATH_RULES` in `scripts/risk_label.py`;
only `.github/CODEOWNERS` coverage raises risk to high. `.github/workflows/risk-label.yml`
runs every 15 minutes or on manual dispatch from `main`. Its read-only `classify` job
fetches open pull requests and computes their labels using trusted scripts at the workflow's `main` commit;
the separate `apply` job replaces only the three `risk:` labels. The repository labels
`risk: low`, `risk: medium`, and `risk: high` must exist; `apply` fails without them.
When `classify` or `apply` fails, times out or is cancelled, the `alert` job opens a tracking issue labelled
`risk-label-failure` and assigned to `fanhongy`, who owns it. While that issue is open,
later failures edit its body to link the latest failed run; no comment is added per run.
For 300 or more files in the
SHA-pinned compare response, an empty change, or rejected input, the `apply` job removes
any old risk label. Per-PR API errors also remove a matching head's risk label and fail the run;
under API budget pressure, unclassified PRs lose their risk labels and the run fails.
Only when the budget cannot cover even those removals does the run stop without writes.
Existing risk labels may then remain stale until the hourly budget refresh if other
workflows exhaust the repository's shared `GITHUB_TOKEN` budget.
A changed PR head or base is skipped until the next scheduled run. At 47 PRs, expect roughly
100 API calls per scheduled run (about 400 hourly), plus any label changes. Maintainer edits to risk labels are overwritten on the
next scheduled run. This is informational, never a required check or merge blocker.
See [the CI risk-label feature map](docs/feature-map/ci-risk-label.md) for a local drive step.

### Comprehensive Workflow (`ci.yml`)

Runs on pushes to `main` and `3.*` branches, on every PR whatever its base branch, and on merge queue groups:
- **Unit tests**: Python 3.11, 3.12 matrix; coverage is measured on 3.12 only (3.11 runs the same selection with `--no-cov`; the Trivy regression runs on 3.12 only, as before); provider-authenticated E2E tests are excluded. A PR that changes only files no unit test runs as Python (Markdown, images, `web/`, `tui/`, `cao_mcp_apps/`, `changelog.d/`) runs them on 3.12 only
- **Coverage ratchet**: combines the coverage of every 3.12 part, then checks the 80% floor and the ratchet; see [Unit tests in parts](#unit-tests-in-parts)
- **E2E (mock_cli)**: keyless API handoff, assigned worker replies, bidirectional inbox delivery, and headless runner on real tmux (no MCP tool calls); then the real Claude Code CLI against a scripted fake model, including an MCP `send_message` round trip
- **Code quality**: black, isort, ruff, mypy — all blocking; mypy via a per-file ratchet (see [SKILL.md](skills/cao-contributing/SKILL.md))
- **Security scan**: Trivy filesystem scan — fails on a committed secret of any severity, or on a fixable CRITICAL, HIGH or UNKNOWN (not yet scored) vulnerability; fixable MEDIUM and LOW vulnerabilities are uploaded to the Security tab without failing (see [SECURITY.md](SECURITY.md#running-security-scans-locally))
- **Dependency Security**: Full locked npm, Bun, uv, and Cargo graphs, including dev dependencies and unfixed advisories, scanned; every HIGH/CRITICAL finding in the shipped set (measured from the builds) a malware advisory anywhere, a toolchain HIGH/CRITICAL with a fix that the PR adds or changes, or any scan/producer/completeness error blocks, while other toolchain-only findings are reported without blocking. Also verifies the installed dependency mitigations. The Python 3.12 unit job runs a real-Trivy dev-inventory regression; see [SECURITY.md](SECURITY.md#full-dependency-gate).
- **Dependency review**: License and vulnerability checks on PRs
- **CAO Shelf apps**: Backend tests (shelf-core, Kiro Crew, Hermes routes), the Kiro Crew page build (type check, lint, unit tests, Vite build, bundle guard, drift check), the check that the Kiro Crew page ships its externals' dependencies, and a Python 3.11 re-run. The job "Hermes CAO Shelf page" builds and tests the Hermes page, and the Dependency Security workflow runs the full dependency audit
- **Hermes CAO Shelf page**: The Hermes page build pipeline (type check, lint, vitest, build, bundle guard, drift check) and the jsdom page tests. The job sets up no Python environment (no uv) and uses the runner's system `python3` for the inputs hash
- **Filtered jobs**: On PRs, `changed-paths` selects four provider test/lint pairs, both robotics examples, and the docs build by path. Pushes to `main` and merge queue entries run all of them; `filtered-gate` checks their results before `ci-gate`. Release preflight therefore checks every filtered job on the release commit.

### Unit tests in parts

CI can split the unit suite of a Python version over several runners. `UNIT_TEST_PARTS` in
`scripts/ci_changed_paths.py` sets how many; 1 means no split. `CAO_TEST_PART=2/3` keeps part 2
of 3. Whole test files are spread by the times in `test/unit_test_times.json`, so every run splits
the same way. A new file counts as average until the times are refreshed, and always runs.

The Coverage ratchet job then checks that every part is there with its own coverage file, from the
same commit, and that together they ran every collected test exactly once. Only after that does it
combine their coverage and check the limits. A failed, cancelled or
missing part fails CI.

To run the parts yourself (keep the other arguments of the CI command):

```bash
CAO_TEST_PART=1/3 CAO_TEST_PART_REPORT=unit-parts/report-1.json uv run pytest ...
uv run python scripts/unit_test_parts.py pack unit-parts/report-1.json   # keeps its .coverage
# the same for 2/3 and 3/3, then:
uv run python scripts/unit_test_parts.py check unit-parts --parts 3
```

Old times are harmless: every test still runs, but the parts take unequal time. When the seconds
per part in the Coverage ratchet log drift apart, download the `unit-part-*` artifacts of a green
CI run into one folder, run `uv run python scripts/unit_test_parts.py times <folder>` and commit
the new times file.

### Provider-Specific CI Jobs (path-selected)

The four former provider workflows are now jobs in `ci.yml`, selected by `changed-paths` when their files change:

| CI jobs | Tests | Trigger Paths |
|---|---|---|
| `provider-antigravity`, `provider-antigravity-lint` | `test_antigravity_cli_*.py` | `providers/antigravity_cli.py`, `test/providers/test_antigravity_cli_*.py`, fixtures |
| `provider-claude`, `provider-claude-lint` | `test_claude_code_*.py` | `providers/claude_code.py`, `test/providers/test_claude_code_*.py` |
| `provider-codex`, `provider-codex-lint` | `test_codex_*.py` | `providers/codex.py`, `test/providers/test_codex_*.py`, fixtures |
| `provider-kiro`, `provider-kiro-lint` | `test_kiro_cli_*.py` | `providers/kiro_cli.py`, `test/providers/test_kiro_cli_*.py`, fixtures |

Each includes unit tests (Python 3.11/3.12) and blocking black/isort checks; mypy is advisory.

### Docs Site Workflow (`gh-pages.yml`)

Every PR builds the Docusaurus site (`docusaurus/`) in `ci.yml` when docs paths
change. `gh-pages.yml` builds on pushes to `main` and **deploys** only on the upstream repo
(`awslabs/cli-agent-orchestrator`) by default — forks don't have Pages enabled,
so `actions/deploy-pages` would otherwise fail with a 404. Fork maintainers can
opt in by enabling GitHub Pages in their fork and setting the `DEPLOY_DOCS_PAGES`
repository variable to `true`; see [docusaurus/README.md](docusaurus/README.md#deploying-on-a-fork)
for the full steps.

## Working with Providers

### Test Against a Real Provider CLI

Integration tests exercise a real provider binary, so the CLI must be installed and authenticated before they can run. Using Kiro CLI as an example:

```bash
# Ensure the provider CLI is on PATH
which kiro

# Ensure it is authenticated (provider-specific; see docs/<provider>.md)
kiro --help

# Run that provider's integration tests
uv run pytest test/providers/test_kiro_cli_integration.py -m integration -v
```

The same pattern applies to every provider that ships an `<provider>_integration.py` file — substitute the binary and the test filename.

## Troubleshooting

### Web UI Shows "404 Not Found"

The web UI assets are not committed to the repository — they are a build artifact.
If `cao-server` starts successfully but the browser shows `{"detail":"Not Found"}`,
the `web_ui/` bundle is missing from the installed package.

```bash
# 1. Build the frontend
cd web && npm install && npm run build

# 2. Reinstall the package so the built assets are picked up
cd ..
uv tool install --reinstall .
```

### Import Errors

If you encounter import errors when running tests:

```bash
# Re-sync dependencies, including optional extras
uv sync --locked --all-extras --dev

# If that doesn't work, remove the virtual environment and start fresh
rm -rf .venv
uv sync --locked --all-extras --dev
```

### Test Failures

```bash
# Run with verbose output
uv run pytest -vv

# Run a specific failing test
uv run pytest test/path/to/test.py::test_name -vv

# Show print statements
uv run pytest -s
```

### Coverage Issues

```bash
# Generate detailed coverage report
uv run pytest --cov=src --cov-report=html
# Open htmlcov/index.html in your browser

# Show missing lines
uv run pytest --cov=src --cov-report=term-missing
```

## Adding New Dependencies

### Runtime Dependencies

```bash
# Add a new runtime dependency
uv add package-name

# Add with version constraint
uv add "package-name>=1.0.0"
```

### Development Dependencies

```bash
# Add a new development dependency
uv add --dev package-name
```

## Project Structure

```
cli-agent-orchestrator/
├── src/
│   └── cli_agent_orchestrator/     # Main source code
│       ├── api/                    # FastAPI server
│       ├── cli/                    # CLI commands
│       ├── clients/                # Database and tmux clients
│       ├── mcp_server/             # MCP server implementation
│       ├── models/                 # Data models
│       ├── providers/              # Agent providers (Kiro CLI, Claude Code, Codex, Antigravity, Kimi, Copilot, OpenCode, Cursor)
│       ├── services/               # Business logic services
│       └── utils/                  # Utility functions
├── test/                           # Test suite (511 tests, 84% coverage)
│   ├── api/                       # API endpoint tests
│   ├── cli/                       # CLI command tests
│   ├── clients/                   # Client tests (database, tmux)
│   ├── e2e/                       # End-to-end tests (fixtures start a managed CAO server)
│   ├── mcp_server/                # MCP server tests
│   ├── models/                    # Data model tests
│   ├── providers/                 # Provider tests (unit + integration)
│   ├── services/                  # Service layer tests
│   └── utils/                     # Utility tests
├── docs/                           # Documentation
├── examples/                       # Example workflows
├── pyproject.toml                  # Project configuration
└── uv.lock                         # Locked dependencies
```

## Resources

- [Project README](README.md)
- [Test Documentation](test/README.md)
- [Contributing Guidelines](CONTRIBUTING.md)
- [uv Documentation](https://docs.astral.sh/uv/)
- [pytest Documentation](https://docs.pytest.org/)
