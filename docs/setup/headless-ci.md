---
feature: headless-ci
title: Run a CAO agent in headless CI
applies_to: cao launch, install, session status, shutdown and GET /health with the tmux backend
user_steps: [5, 6]
consent_before: [2, 3, 4, 5, 6, 7]
touches: [disposable CAO home, tmux sessions, workflow file, optional GitHub environment and secret]
undo: false
---

# Run a CAO agent in headless CI

Ask your agent to “set up a credential-free CAO smoke test for GitHub Actions.”
Use the [headless CI example](../../examples/basics/headless-ci/README.md) to
run one agent and pass its result to the runner.

**Why a runbook.** Most of the ways a headless CI setup goes wrong are silent.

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
- Follow the prerequisites and steps 1–4 of the [installation guide](install.md#1-preflight).
  The mock run needs no provider account. To test the checked-out build, use this
  command from the repository root in place of the install command in step 3.
  Then run the executable and path checks in install steps 3 and 4.

  ```bash
  uv tool install --reinstall .
  ```

- Agree on an unused loopback port for the local run. Step 1 opens a private
  shell from the repository root. Use that shell through Undo.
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
3. Hand steps 5 and 6 to the user. They configure the GitHub environment, enter
   its secret and run GitHub Actions. Report variable names only. Keep credentials
   out of prompts and logs.
4. Ask one question at a time. Use the exact provider, profile and session names.

> **User step.** Marks a step you hand to the user. Wait for them to say it's done.

## The steps at a glance

1. Probe the local runner and CAO build.
2. Start the server and check readiness.
3. Install a copy of the profile for the mock provider.
4. Smoke-test the runner, status JSON and cleanup.
5. The user optionally configures a provider secret in a default-branch GitHub environment.
6. The user publishes and runs the workflow.
7. Stop the disposable server and undo setup.

## 1. Probe the local runner

From the repository root, replace the port placeholder and open a clean Bash
shell. The new shell gets its own HOME, CAO home and tmux socket directory.
`env -i` clears inherited variables such as `TMUX` and takes the new
`CAO_HOME_DIR` from the command. Run the remaining local commands inside this
shell.

```bash
ci_port='<agreed unused port>'
ci_dir=$(mktemp -d /tmp/cao-ci.XXXXXX) &&
mkdir -m 700 "$ci_dir/home" "$ci_dir/cao" "$ci_dir/tmux" &&
env -i HOME="$ci_dir/home" PATH="$PATH" USER="$(id -un)" SHELL="$(command -v bash)" \
  TERM="${TERM:-xterm}" LANG="${LANG:-C}" CAO_HOME_DIR="$ci_dir/cao" \
  TMUX_TMPDIR="$ci_dir/tmux" CAO_API_HOST=127.0.0.1 CAO_API_PORT="$ci_port" \
  ci_dir="$ci_dir" bash --noprofile --norc
```

Verify the port is still free before doing any CAO work. Stop if the bind fails.

```bash
command -v cao
command -v cao-server tmux curl python3 realpath
python3 -c 'import os, socket; listener = socket.socket(); listener.bind(("127.0.0.1", int(os.environ["CAO_API_PORT"])))'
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

**What you should see:** six executable paths, a successful port check with
no output, tmux 3.3 or later, and `cao, version <version>`.
Each help command exits 0. Launch lists `--headless`, `--async`,
`--session-name` and `--yolo`. Session status lists `--workers` and `--json`,
session list lists `--json`, and shutdown lists `--session`. The server lists
`--port` and `--terminal`. Both `test -x` commands exit 0.

## 2. Start the private server

With the user's OK, start CAO in the private shell. Put the fixture on `PATH`
first so its tmux panes can find it. The readiness loop follows the
[mock workflow in step 6](#6-the-user-publishes-and-runs-the-mock-workflow).

```bash
export PATH="$PWD/test/providers/fixtures/bin:$PATH"
command -v mock_cli
CAO_MOCK_CLI_SCRIPTED_PROMPTS=1 cao-server --terminal tmux >"$ci_dir/server.log" 2>&1 &
server_pid=$!
ci_server_running() {
  jobs -pr | grep -Fxq "$server_pid"
}
stop_ci_server() {
  local attempt=0
  if ci_server_running || jobs -ps | grep -Fxq "$server_pid"; then
    kill -TERM "$server_pid" 2>/dev/null || true
    kill -CONT "$server_pid" 2>/dev/null || true
    while [ "$attempt" -lt 30 ] && kill -0 "$server_pid" 2>/dev/null; do
      sleep 1
      attempt=$((attempt + 1))
    done
    if kill -0 "$server_pid" 2>/dev/null; then
      echo "cao-server did not stop within 30 seconds" >&2
      return 1
    fi
  fi
}
trap stop_ci_server EXIT
wait_for_ci_server() {
  local attempt health
  for attempt in {1..30}; do
    if health=$(curl --fail --silent --max-time 1 "http://127.0.0.1:${CAO_API_PORT}/health"); then
      printf '%s\n' "$health"
      return 0
    fi
    if [ "$attempt" -lt 30 ]; then
      sleep 1
    fi
  done
  echo "cao-server did not become ready" >&2
  stop_ci_server
  return 1
}
wait_for_ci_server
```

**What you should see:** the path to `test/providers/fixtures/bin/mock_cli`, then
JSON with `"status":"ok"` and `"terminal_backend":"tmux"`. Its `version` should
match the CLI. If all 30 probes fail, the block prints
`cao-server did not become ready`, attempts to stop the private server, and
returns status 1. Report the failure and use the still-open shell to run
[Undo](#7-undo) before retrying.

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

- Exit `0` means `idle` or `completed`. `run.sh` prints `Last response:` from
  `cao session status`, followed by `HEADLESS_CI_OK`.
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

> **User step.** Skip this step for the mock workflow. Run the credentialed
> workflow only on reviewed, trusted code and refs. Keep provider secrets out
> of any job that executes untrusted pull request code, including a
> `pull_request_target` job that checks out that code. The sample uses
> `--yolo`, which gives the agent unrestricted CAO tool access in the job.
>
> For a separate Claude Code workflow, install `claude` on the runner and
> follow the [provider setup guide](providers.md#claude-code-claude_code).
> In GitHub, open **Settings → Secrets and variables → Actions** and check
> the repository secret names for `ANTHROPIC_API_KEY`. If it exists, stop and
> leave it in place for the user to review. Resume this step only if the name
> is absent or you created that repository secret for this guide. If you
> created it, delete it yourself after adding the environment secret below.
>
> In **Settings → Environments**, use a dedicated environment called
> `cao-headless-ci`. Set **Deployment branches and tags** to **Selected
> branches and tags** and add only the default branch. Under **Environment
> secrets**, stop and leave `ANTHROPIC_API_KEY` in place if the name is already
> listed. Otherwise add it as an environment secret and enter the value
> yourself. Record the secret name and whether you created the environment for
> Undo. [Limit the secret to the default branch](../../.github/pr-review/README.md#2-limit-the-secret-to-the-default-branch)
>
> Set `provider: claude_code` in the copy of `ci_developer.md`. Add the
> environment at job level, alongside `runs-on` and `steps`.
>
> ```yaml
> environment: cao-headless-ci
> ```
>
> Add this mapping to the step that starts `cao-server` and invokes the sample.
>
> ```yaml
> env:
>   ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
> ```

**What you should see:** GitHub lists the `cao-headless-ci` environment with
only the default branch in its deployment branch rule and `ANTHROPIC_API_KEY`
in its environment secret names. The job references the environment and the
step references the secret name. Stop if the secret is unavailable in the
event's context. The mock workflow below uses no secret.

## 6. The user publishes and runs the mock workflow

> **User step.** This hosted check is pending until you run it. Check for
> `.github/workflows/cao-headless-ci.yml` on your review branch, in your
> working tree, and on the repository's default branch. If the file already
> exists in any of those places, stop and leave it in place. Otherwise save
> the workflow below at that path on your review branch and record the file
> you created for Undo. Review and publish it through the repository's usual
> process. Once it is on the default branch, open **Actions → CAO headless CI
> → Run workflow**.

The
[example's GitHub Actions snippet](../../examples/basics/headless-ci/README.md#use-in-github-actions)
installs tmux if missing and checks `/health` up to 30 times before installing
the profile. The README covers adding the provider CLI to `PATH` and configuring
non-interactive authentication for the default Kiro profile.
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
          CAO_TUI_AUTOBUILD: 0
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

With the user's OK, run this in the same private shell to remove the private
setup directory (its HOME, CAO home, mock profile, context and server log),
after they read `"$ci_dir/server.log"` if they wish. If its server is still
running, first check that CAO lists no sessions. If the named probe
still exists, stop it with step 4's shutdown command before continuing.
An absent private tmux socket is expected if no agent has started.

```bash
undo_ci() {
  local sessions socket
  if ci_server_running; then
    sessions=$(cao session list --json) || return 1
    if [ "$sessions" != '[]' ]; then
      echo "private CAO sessions remain" >&2
      return 1
    fi
  fi

  stop_ci_server || return 1
  if curl --silent --max-time 1 "http://127.0.0.1:${CAO_API_PORT}/health" >/dev/null; then
    echo "a server still answers on the agreed port" >&2
    return 1
  fi

  if [ "$TMUX_TMPDIR" != "$ci_dir/tmux" ] ||
     [ "$(realpath -e -- "$TMUX_TMPDIR")" != "$TMUX_TMPDIR" ]; then
    echo "tmux directory is outside the private setup directory" >&2
    return 1
  fi
  socket="$TMUX_TMPDIR/tmux-$(id -u)/default"
  if [ -e "$socket" ] || [ -L "$socket" ]; then
    if [ ! -S "$socket" ] || [ "$(realpath -e -- "$socket")" != "$socket" ]; then
      echo "tmux socket is outside the private setup directory or invalid" >&2
      return 1
    fi
    sessions=$(tmux -S "$socket" list-sessions -F '#{session_name}') || return 1
    if [ -n "$sessions" ]; then
      echo "sessions remain on the private tmux socket" >&2
      return 1
    fi
    tmux -S "$socket" kill-server || return 1
  fi
  trap - EXIT
  echo "private CAO server and tmux stopped"

  if [[ ${ci_dir:-} != /tmp/cao-ci.* || ${ci_dir%/*} != /tmp ||
        ! -d "$ci_dir" || -L "$ci_dir" ]]; then
    echo "refusing to remove a path outside the private setup directory" >&2
    return 1
  fi
  rm -r -- "$ci_dir" || return 1
  [[ ! -e "$ci_dir" && ! -L "$ci_dir" ]] || return 1
  echo "private setup directory removed"
}
undo_ci
```

Undo removes the dedicated HOME, CAO home, mock profile and context from
step 1. The user removes the workflow file recorded in step 6 through the
repository's normal review process. In **Settings → Environments →
`cao-headless-ci`**, the user removes the environment secret recorded in step 5
and verifies that its name is absent from the environment's secret list. The
user then removes the environment if they created it for this guide.

**What you should see:** `private CAO server and tmux stopped` and
`private setup directory removed`. A repeat health request to the step 2 URL
returns nonzero. If the user removed the workflow recorded in step 6, verify
that `.github/workflows/cao-headless-ci.yml` is absent on the default branch.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `cao-server did not become ready` | The configured server did not answer during the readiness window | Check step 2's server log and port, then run Undo before retrying from step 1 |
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
