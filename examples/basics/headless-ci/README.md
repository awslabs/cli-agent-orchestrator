# Headless / CI Example

This example shows how to drive a single CAO agent from a CI runner — non-interactively, with a timeout on the task, and with an exit code CI can act on. It launches with `--headless --async --yolo`, wrapped in a polling loop; `--yolo` removes every tool restriction, so read [`--auto-approve` vs `--yolo`](../../../docs/tool-restrictions.md#--auto-approve-vs---yolo) before reusing it. With an initial message, `cao launch --async` sends that message and returns once the server confirms it reached the agent, which includes the time the provider takes to start. The agent then continues in the background.

## What this demonstrates

- Spawning an agent with `cao launch --headless --async`.
- Polling `cao session status --workers --json` until the conductor and every delegated worker settle. The JSON lists the conductor first and then `workers`.
  - The runner keeps polling while any worker is still `processing` (or in another non-terminal state), and fails on a worker `error` or `waiting_user_answer`.
  - It exits 0 only after two consecutive polls show the conductor `idle` or `completed` and no worker busy. One poll is not enough: a worker's status stays latched at `idle` until it starts a new task, and a conductor can read `idle` before a worker's result reaches it.
  - Limit: two polls narrow that window but do not close it. A worker that takes longer than one poll interval to start its next task can still read as settled.
- Mapping CAO terminal states to shell exit codes (`0` for success, `1` for error, unanswered prompt, or three consecutive `cao session status` failures, `124` for timeout — matches GNU `timeout`).
- Cleaning up the tmux session on exit (success or failure).

```mermaid
sequenceDiagram
    participant CI as 🏗 CI runner
    participant CAO as 🔌 cao-server
    participant Agent as 🤖 ci_developer
    CI->>CAO: cao launch --headless --async --yolo
    CAO->>Agent: spawn in tmux (session=cao-ci-$$)
    CAO-->>CI: returns once delivery is confirmed
    loop every CAO_CI_POLL_INTERVAL (default 5s)
        CI->>CAO: cao session status --workers --json
        CAO-->>CI: status JSON
    end
    Note over Agent: works, then conductor and workers settle
    CI->>CAO: cao session status (final)
    CI->>CAO: cao shutdown --session (cleanup)
    CI->>CI: exit 0
```

## Files

- [`run.sh`](run.sh) — the runnable script. `set -euo pipefail`, polling timeout via `CAO_CI_TIMEOUT` (default 600s). That timeout starts when `cao launch` returns and does not bound the launch itself. The launch waits for the provider to start and for the server to confirm delivery, for up to an allowance `cao launch` sizes from `provider_init_timeout` (the profile's override when larger, else `server.provider_init_timeout` or `CAO_PROVIDER_INIT_TIMEOUT`, default 60s): 430s at the default. Size a CI step timeout to cover both. EXIT trap shuts down the session.
- [`ci_developer.md`](ci_developer.md) — minimal `role: developer` profile tuned for one-shot non-interactive execution. Always ends with a single-line summary, never asks follow-up questions.

## Setup

```bash
# 1. Start the CAO server (once)
cao-server

# 2. Install the profile
cao install examples/basics/headless-ci/ci_developer.md
```

## Run

```bash
# Default prompt (prints the date)
./examples/basics/headless-ci/run.sh

# Custom prompt
./examples/basics/headless-ci/run.sh "Read pyproject.toml and report the package name."

# Tight timeout
CAO_CI_TIMEOUT=60 ./examples/basics/headless-ci/run.sh "Quick task"
```

**Exit codes:**

| Code | Meaning |
|------|---------|
| `0` | Conductor reached `idle` or `completed`, and no delegated worker is still running, on two consecutive polls. |
| `1` | The conductor or a delegated worker reached `error`, stalled at `waiting_user_answer` (CI cannot answer), or `cao session status` failed three consecutive polls (for example the server is down or the session was deleted); a single failed poll is tolerated. `cao launch` failing or not confirming delivery also exits 1 (`set -e` stops the script). |
| `124` | Polling exceeded `CAO_CI_TIMEOUT` seconds (default 600), counted from when `cao launch` returns. The time `cao launch` spent waiting for the provider to start is not counted. |

## Use in GitHub Actions

On an Ubuntu runner, put CAO, the provider CLI, `uv` (which provides `uvx`),
and `git` on `PATH` before these steps. The shipped profile defaults to Kiro CLI.
For non-interactive authentication, pass the `KIRO_API_KEY` secret as
`KIRO_API_KEY` in the `Spawn CAO agent` step's `env`. See
[Kiro API key setup](../../../.github/pr-review/README.md#1-add-the-secret-of-the-engine).
Store the secret in a GitHub environment whose deployment branches are limited
to the default branch, and set `environment: <name>` on the job, so only a run
from the default branch can read it. See
[Limit the secret to the default branch](../../../.github/pr-review/README.md#2-limit-the-secret-to-the-default-branch).
To use a different provider, set `provider:` in `ci_developer.md` before running
`cao install`. See the [provider setup guide](../../../docs/setup/providers.md).

The health probe uses `CAO_API_HOST` (default `127.0.0.1`) and probes `0.0.0.0`
as `127.0.0.1`. The default allowlist contains `localhost` and `127.0.0.1`.
For any other `CAO_API_HOST`, add the host to the comma-separated
`CAO_ALLOWED_HOSTS` in the `Spawn CAO agent` step's `env`.

```yaml
- name: Install tmux
  run: |
    if ! command -v tmux >/dev/null; then
      sudo apt-get update
      sudo apt-get install -y tmux
    fi

- name: Spawn CAO agent
  env:
    CAO_CI_TIMEOUT: 300
    KIRO_API_KEY: ${{ secrets.KIRO_API_KEY }}  # Kiro CLI only
  run: |
    cao-server &
    health_host="${CAO_API_HOST:-127.0.0.1}"
    if [ "$health_host" = 0.0.0.0 ]; then
      health_host=127.0.0.1
    fi
    for attempt in {1..30}; do
      if curl --fail --silent --max-time 1 "http://${health_host}:${CAO_API_PORT:-9889}/health" >/dev/null; then
        break
      fi
      if [ "$attempt" -eq 30 ]; then
        echo "cao-server did not become ready" >&2
        exit 1
      fi
      sleep 1
    done
    cao install examples/basics/headless-ci/ci_developer.md
    ./examples/basics/headless-ci/run.sh "Audit dependencies for unused imports."
```

## See also

- [`--auto-approve` vs `--yolo`](../../../docs/tool-restrictions.md#--auto-approve-vs---yolo) — what each launch flag skips and what it removes.
- [`test/e2e/test_headless_ci.py`](../../../test/e2e/test_headless_ci.py) — e2e test that invokes this script.
