---
feature: headless-ci
title: Run a CAO agent in headless CI
applies_to: cao launch, install, session status, shutdown and GET /health with the tmux backend
user_steps: [5, 6]
consent_before: [2, 3, 4, 5, 6, 7]
touches: [disposable CAO home, tmux sessions, workflow file, optional repository secret]
undo: false
---

# Run a CAO agent in headless CI

Ask your agent to “set up a credential-free CAO smoke test for GitHub Actions.”
Use the [headless CI example](../../examples/basics/headless-ci/README.md) to
run one agent and pass its result to the runner.

## What usually lies

- A running `cao-server` process can still be starting. Wait for `/health` before
  installing the profile and running the sample.
- The shipped `ci_developer` profile has no `provider:` entry. The script passes
  no `--provider` flag, so an unchanged profile selects Kiro CLI.
- A provider can park on its login screen and report `waiting_user_answer`.
  The sample fails with exit 1 because CI cannot answer.
- A zero exit from `cao launch --async` with a prompt confirms delivery. The
  script still has to check whether the agent finished. The JSON statuses are
  lowercase, and the script removes its session as soon as it exits.

## Before you start

- Use Bash on Linux, an Ubuntu Actions runner, and a checkout of this repository.
  The local run needs CAO, tmux, curl and Python 3 on `PATH`.
- Use a disposable local HOME, a private tmux socket directory and a free local
  port agreed with the user. Run the local steps in the same shell from the
  repository root. Use the [installation guide](install.md) for CAO and tmux.
  For an existing server, use [the shared server checks](snippets.md#find-the-servers-python)
  to identify it before making changes.
- The script uses `--yolo`. This removes CAO's tool restrictions and skips the
  launch confirmation. Provider-specific limits can still apply. For example,
  Kiro CLI takes its available tools from the installed agent. Get the user's
  explicit decision before running the sample. [Tool restrictions](../tool-restrictions.md#--auto-approve-vs---yolo)

### Rules for the agent

1. Stop at the first failed check and report the output. Follow expected mock
   failures in step 4 using their exit codes.
2. Ask before starting the disposable server, installing a profile, launching
   the sample, configuring credentials, publishing a workflow, or undoing
   setup. Those consent points are steps 2 through 7.
3. Hand steps 5 and 6 to the user. They enter secrets and run GitHub Actions.
   Report variable names only. Keep credentials out of prompts and logs.
4. Ask one question at a time. Use the exact provider, profile and session names.

> **User step.** Hand this step to the user and wait for them to confirm the
> result. A local smoke test leaves the hosted run pending.

## The steps at a glance

1. Probe the local runner and CAO build.
2. Start the server and check readiness.
3. Install a copy of the profile for the mock provider.
4. Smoke-test the runner, status JSON and cleanup.
5. The user optionally configures a provider secret.
6. The user publishes and runs the workflow.
7. Stop the disposable server and undo setup.

## 1. Probe the local runner

In the agreed disposable shell, set `CAO_API_PORT` to the chosen free port before
running these checks.

```bash
command -v cao
command -v cao-server tmux curl python3
tmux -V
cao --version
cao launch --help
cao install --help
cao session status --help
cao session list --help
cao shutdown --help
cao-server --help
test -x examples/basics/headless-ci/run.sh
test -x test/providers/fixtures/bin/mock_cli
```

**What you should see:** five executable paths, tmux 3.3 or later, and
`cao, version <version>`.
Each help command exits 0. Launch lists `--headless`, `--async`,
`--session-name` and `--yolo`. Session status lists `--workers` and `--json`,
session list lists `--json`, and shutdown lists `--session`. The server lists
`--port` and `--terminal`. Both `test -x` commands exit 0.

## 2. Start the private server

With the user's OK, create a scratch directory and start CAO. Put the fixture
on `PATH` before starting the server so its tmux panes can find it. The loop
checks readiness as in the example's Actions snippet.

```bash
: "${CAO_API_PORT:?Set CAO_API_PORT to the agreed free port}"
ci_dir=$(mktemp -d /tmp/cao-ci.XXXXXX)
export TMUX_TMPDIR="$ci_dir"
export PATH="$PWD/test/providers/fixtures/bin:$PATH"
command -v mock_cli
CAO_MOCK_CLI_SCRIPTED_PROMPTS=1 cao-server --terminal tmux >"$ci_dir/server.log" 2>&1 &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true; wait "$server_pid" 2>/dev/null || true' EXIT
for attempt in {1..30}; do
  if curl --fail --silent --max-time 1 "http://127.0.0.1:${CAO_API_PORT}/health" >/dev/null; then
    break
  fi
  if [ "$attempt" -eq 30 ]; then
    echo "cao-server did not become ready" >&2
    exit 1
  fi
  sleep 1
done
curl --fail --silent --max-time 1 "http://127.0.0.1:${CAO_API_PORT}/health"
```

**What you should see:** the path to `test/providers/fixtures/bin/mock_cli`, then
JSON with `"status":"ok"` and `"terminal_backend":"tmux"`. Its `version` should
match the CLI. If all 30 probes fail, the block prints
`cao-server did not become ready` and exits 1. Stop and report that result.

## 3. Install the mock profile

A launch uses its explicit `--provider` if supplied, then the installed
profile's `provider:`, then `kiro_cli`. The sample leaves the choice to the
profile. Install a copy with `provider: mock_cli` under the same profile name
in the disposable HOME. The repository fixture provides the entire mock CLI
and needs no credentials. [Mock provider](../mock-cli-provider.md)

```bash
awk '{print} /^name: ci_developer$/ {print "provider: mock_cli"}' \
  examples/basics/headless-ci/ci_developer.md >"$ci_dir/ci_developer.md"
cao install "$ci_dir/ci_developer.md"
```

**What you should see:** `✓ Agent 'ci_developer' installed successfully` and
`✓ Context file: <CAO home>/agent-context/ci_developer.md`.

With the unchanged profile on a runner without `kiro-cli`, the launch fails
with this line. Use the copy above for the credential-free path.

```text
Error: cao-server refused the launch (400): Kiro engine 'v2' cannot start because 'kiro-cli' was not found. Install Kiro CLI or select another provider.
```

## 4. Smoke-test the runner

After the user agrees to `--yolo`, run the sample and check its output and
cleanup. The four prompts below belong to the test fixture.

```bash
check_runner() {
  local expected="$1" timeout="$2" prompt="$3" code=0 sessions tmux_sessions
  CAO_CI_TIMEOUT="$timeout" CAO_CI_POLL_INTERVAL=1 \
    ./examples/basics/headless-ci/run.sh "$prompt" || code=$?
  printf 'runner exit: %s\n' "$code"
  [ "$code" -eq "$expected" ] || return 1
  sessions=$(cao session list --json) || return 1
  printf '%s\n' "$sessions"
  [ "$sessions" = '[]' ] || return 1
  tmux_sessions=$(tmux list-sessions) || return 1
  [ -z "$tmux_sessions" ]
}
check_runner 0 20 HEADLESS_CI_OK &&
check_runner 1 20 __mock_error__ &&
check_runner 1 20 "__mock_approval__ Allow?" &&
check_runner 124 1 __mock_sleep_8
```

The server started with `CAO_MOCK_CLI_SCRIPTED_PROMPTS=1` in step 2, so the
mock can report the unanswered prompt.

- Exit `0` means `idle` or `completed`. The mock prints `Last response:`
  followed by `HEADLESS_CI_OK`.
- Exit `1` means an error or a prompt awaiting input. Depending on when the
  error occurs, launch can fail first or the script prints
  `[ci] agent reached error`. For the scripted prompt it prints
  `[ci] agent is waiting for input — fail fast (CI cannot answer)` and the
  fixture shows `APPROVAL_REQUIRED: Allow?`.
- Exit `124` means the polling deadline expired. The timeout starts after
  launch confirms delivery. The sleeping fixture should print
  `[ci] timeout after 1s (last status: processing)`.
- The script runs `cao shutdown --session` for its own prefixed session on
  exit. The tmux daemon may remain available with zero sessions.

To see JSON before cleanup, make a separate named probe. The synchronous
launch waits for the mock response, so its status can be checked immediately.

```bash
cao launch --agents ci_developer --headless --session-name ci-status HEADLESS_CI_JSON_OK
cao session status cao-ci-status --workers --json
cao shutdown --session cao-ci-status
cao session list --json
```

**What you should see:** the four runner exits are `0`, `1`, `1`, and `124`.
Each prints `[]` after cleanup, with no private tmux sessions. The named probe
prints `Session created: cao-ci-status` and `HEADLESS_CI_JSON_OK`. Its JSON has
`"session": "cao-ci-status"`, a `"conductor"` with `"agent_profile":
"ci_developer"`, `"provider": "mock_cli"`, `"status": "completed"` and
`"last_output": "HEADLESS_CI_JSON_OK"`, and `"workers": []`. Cleanup prints
`✓ Shutdown session 'cao-ci-status'` followed by `[]`.

## 5. The user optionally configures a real provider

> **User step.** Skip this step for the mock workflow. For a separate Claude
> Code workflow, install `claude` on the runner and follow the
> [provider setup guide](providers.md#claude-code-claude_code). In GitHub, open
> **Settings → Secrets and variables → Actions → New repository secret**.
> Name it `ANTHROPIC_API_KEY` and enter the value yourself. Set
> `provider: claude_code` in the copy of `ci_developer.md`. Add this mapping
> to the step that starts `cao-server` and invokes the sample:
>
> ```yaml
> env:
>   ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
> ```

**What you should see:** GitHub lists the name `ANTHROPIC_API_KEY` and the step
references that name. Stop if the secret is unavailable in the event's context.
The mock workflow below uses no secret.

## 6. The user publishes and runs the mock workflow

> **User step.** This hosted check is pending until you run it. On your review
> branch, save the workflow below as `.github/workflows/cao-headless-ci.yml`.
> Review and publish it through the repository's usual process. Once it is on
> the default branch, open **Actions → CAO headless CI → Run workflow**.

The [example's GitHub Actions snippet](../../examples/basics/headless-ci/README.md#use-in-github-actions)
installs tmux if it is missing and checks `/health` up to 30 times before
installing the profile. It calls out installing the provider CLI on `PATH`
and configuring non-interactive authentication for the default Kiro profile.
This workflow uses the repository's mock fixture on `PATH`.

```yaml
name: CAO headless CI
'on': workflow_dispatch
permissions:
  contents: read
jobs:
  smoke:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
      - uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951
      - name: Install tmux
        run: |
          if ! command -v tmux >/dev/null; then
            sudo apt-get update
            sudo apt-get install -y tmux
          fi
      - name: Run credential-free smoke test
        shell: bash
        env:
          CAO_CI_TIMEOUT: 20
          CAO_CI_POLL_INTERVAL: 1
        run: |
          export PATH="$(uv tool dir --bin):$PWD/test/providers/fixtures/bin:$PATH"
          uv tool install --python 3.12 .
          ci_dir=$(mktemp -d /tmp/cao-ci.XXXXXX)
          export TMUX_TMPDIR="$ci_dir"
          cao-server --terminal tmux >"$ci_dir/server.log" 2>&1 &
          server_pid=$!
          trap 'kill "$server_pid" 2>/dev/null || true; wait "$server_pid" 2>/dev/null || true' EXIT
          for attempt in {1..30}; do
            if curl --fail --silent --max-time 1 "http://127.0.0.1:${CAO_API_PORT:-9889}/health" >/dev/null; then
              break
            fi
            if [ "$attempt" -eq 30 ]; then
              echo "cao-server did not become ready" >&2
              exit 1
            fi
            sleep 1
          done
          awk '{print} /^name: ci_developer$/ {print "provider: mock_cli"}' \
            examples/basics/headless-ci/ci_developer.md >"$ci_dir/ci_developer.md"
          cao install "$ci_dir/ci_developer.md"
          ./examples/basics/headless-ci/run.sh HEADLESS_CI_OK | tee "$ci_dir/result.log"
          grep -Fx HEADLESS_CI_OK "$ci_dir/result.log"
          test "$(cao session list --json)" = '[]'
```

**What you should see:** a successful `smoke` job. The job log shows
`[ci] agent reached completed` and a standalone `HEADLESS_CI_OK`. The last
command checks that no CAO sessions remain. Record the actual run link when
the user confirms.

## 7. Undo

With the user's OK, stop only the local server and tmux daemon started in
step 2. Confirm the session list is empty first. If the named probe still
exists, stop it with step 4's shutdown command before continuing.

```bash
test "$(cao session list --json)" = '[]' &&
tmux kill-server &&
kill "$server_pid" &&
{ wait "$server_pid" || true; } &&
trap - EXIT
```

Then dispose of the scratch directory and the dedicated HOME with the
user's OK. This removes the installed mock profile and its context. If the
user published the workflow, they remove it through their repository's
normal review process. If they created a repository secret, they remove
it in the same GitHub settings page.

**What you should see:** no remaining session or server on the agreed local
port. A repeat `curl --fail --silent --max-time 1` to the step 2 health URL
returns nonzero. If the user undid the remote changes too, the workflow and
secret name are absent from their respective GitHub pages.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `cao-server did not become ready` | The configured server did not answer during the readiness window | Check step 2's server log and port before retrying |
| `waiting_user_answer` | The provider is waiting for a login or another answer | Use the credential-free mock or hand provider setup to the user |
| `[ci] timeout after 1s (last status: processing)` | The mock task exceeded the polling budget | Expected for the fourth probe in step 4. Review the task budget for real runs. |

## FAQ

**What leaves the runner?** The mock echoes its prompt locally. A real provider
receives the prompt. GitHub retains workflow logs, so use a harmless smoke
prompt and keep credentials out of output.

## Report to the user

Report the CAO build, selected provider, four exit codes and cleanup checks.
Report the hosted run link once the user has one. Until then, mark the hosted
check as pending.
