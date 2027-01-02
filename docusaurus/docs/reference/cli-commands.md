---
sidebar_position: 1
---

# CLI Commands

Complete reference for all CAO CLI commands.

## Global Options

```bash
cao [command] --help    # Show help for any command
cao --version           # Show version
```

## Entry Points

| Binary | Description |
|--------|-------------|
| `cao` | Main CLI |
| `cao-server` | API server (default port 9889) |
| `cao-mcp-server` | MCP server |
| `cao-ops-mcp-server` | Ops MCP server |
| `cao-stop-hook` | Claude Code Stop hook for [backlog wakes](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/backlog.md#handing-work-to-the-conductor) |
| `cao-telemetry-receiver` | Local receiver for [Claude Code log metadata](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/telemetry.md) |

## Command Overview

| Command | Description |
|---------|-------------|
| `cao launch` | Launch a session with an agent profile |
| `cao session` | Manage CAO sessions (list, status, send) |
| `cao setup` | Browse packaged setup guides (list, show) |
| `cao shutdown` | Shutdown sessions |
| `cao profile` | Manage agent profiles (list, show, find, preview, validate, remove, templates, create) |
| `cao schedule` | Manage scheduled flows (add, list, remove, disable, enable, run) |
| `cao config` | Configuration management |
| `cao init` | Initialize CAO |
| `cao install` | Install agent profiles |
| `cao env` | Environment management |
| `cao mcp-server` | Start MCP server inline |
| `cao info` | Show system info |
| `cao memory` | Memory management |
| `cao skills` | Skills management |
| `cao terminal` | Terminal management |
| `cao workflow` | Workflow management |
| `cao workplace` | Set CAO up to work through a list (init). See [the backlog](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/backlog.md#set-it-up-with-three-commands) |
| `cao worktrees` | List and remove leftover CAO-managed git worktrees in the current repository (`clean`) |
| `cao update` | Update CAO to the latest version |
| `cao decisions` | Manage launch decisions (status, set, tier, off, enable, list, match, …) |
| `cao act` | Check what a push or a pull request would make public, by your rules, and save a pull request for a person to read (check, propose, status, reject, rules) |
| `cao fleet` | Inspect and tear down a *remote* fleet's workers (status, shutdown) |
| `cao worker` | Talk to one worker in a remote fleet (list, status, send, sessions, attach, logs, release) |
| `cao flow` | **[Deprecated]** Alias for `schedule` |

Every command in this table acts on this machine — its `cao-server`, its config, or its sessions — except `cao fleet` and `cao worker`, which address a remote cluster through that cluster's worker broker. `cao worktrees clean` also acts on this machine, on the git repository containing the current directory, and does not use `cao-server`. The fleet commands are configured entirely by environment and never fall back to the local server.

---

## cao launch

Launch a session with an agent profile. This is the primary command for starting agent work.

```bash
cao launch [MESSAGE] --agents PROFILE [OPTIONS]
```

### Options

| Option | Description |
|--------|-------------|
| `--agents TEXT` | Agent profile to launch **(required)** |
| `--session-name TEXT` | Name of the session (default: auto-generated) |
| `--headless` | Launch in detached mode (no interactive terminal) |
| `--provider TEXT` | Provider to use (default: profile provider or `kiro_cli`) |
| `--engine [v2\|v3\|kas]` | Kiro engine (`kiro_cli` only; default: the profile's engine, else `v2`; `kas` is an alias of `v3`). v3 is in preview: see [Kiro v3](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/kiro-cli.md#kiro-v3-preview) |
| `--allowed-tools TEXT` | Override allowedTools (repeatable) |
| `--async` | With `--headless` and a message: return once the message is confirmed delivered to the agent, without waiting for the task to finish. This wait covers provider startup, so it is not instant. Exits non-zero if delivery fails or is not confirmed in time. Check the terminal before you launch again |
| `--auto-approve` | Skip confirmation prompt |
| `--yolo` | **[DANGEROUS]** Unrestricted tool access |
| `--working-directory TEXT` | Working directory (default: current directory) |
| `--memory` | Also launch a memory_manager terminal |
| `--env KEY=VALUE` | Forward environment variable to session (repeatable) |
| `--workplace NAME` | Make the new agent the conductor of this [backlog workplace](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/backlog.md#set-it-up-with-three-commands). Always asks first |

### Examples

```bash
# Launch with a profile and an initial message
cao launch "Fix the failing tests in src/" --agents code-reviewer

# Launch in headless (detached) mode
cao launch "Run the full test suite" --agents test-runner --headless

# Launch with a custom session name
cao launch "Deploy to staging" --agents deployer --session-name staging-deploy

# Launch with a specific provider
cao launch "Refactor the auth module" --agents refactorer --provider claude_code

# Launch with environment variables forwarded
cao launch "Build the project" --agents builder --env AWS_REGION=us-west-2 --env STAGE=beta

# Launch asynchronously: returns once the message is delivered, then the task runs in the background
cao launch "Generate weekly report" --agents reporter --headless --auto-approve --async

# Launch with memory manager
cao launch "Research this codebase" --agents explorer --memory
```

---

## cao session

Manage active CAO sessions.

:::note[Session names include the `cao-` prefix]
`cao launch --session-name my-session` creates a session named `cao-my-session`.
The subcommands below take the full prefixed name; `cao session list` shows the
exact values.
:::

### cao session list

List all active sessions.

```bash
cao session list [--json]
```

| Option | Description |
|--------|-------------|
| `--json` | Output in JSON format |

### cao session status

Show status of a specific session.

```bash
cao session status SESSION_NAME [--terminal ID] [--workers] [--json]
```

| Option | Description |
|--------|-------------|
| `--terminal ID` | Show status of a specific terminal within the session |
| `--workers` | Include worker status |
| `--json` | Output JSON. With `--terminal`, the selected terminal uses the top-level `terminal` key. The default session status uses `conductor`. |

### cao session send

Send a message to a running session.

```bash
cao session send SESSION_NAME MESSAGE [--terminal ID] [--async] [--timeout N]
```

| Option | Description |
|--------|-------------|
| `--terminal ID` | Target a specific terminal within the session |
| `--async` | Send and return immediately without waiting for response |
| `--timeout N` | Timeout in seconds to wait for response |

### Examples

```bash
# List all sessions
cao session list

# List sessions in JSON format
cao session list --json

# Check status of a session
cao session status cao-my-session

# Check status including workers
cao session status cao-my-session --workers

# Send a follow-up message to a session
cao session send cao-my-session "Now run the integration tests"

# Send a message to a specific terminal
cao session send cao-my-session "Check the logs" --terminal a1b2c3d4

# Send asynchronously
cao session send cao-my-session "Generate the report" --async

# Send with a timeout
cao session send cao-my-session "Run benchmarks" --timeout 300
```

---

## cao shutdown

Shutdown one or all sessions.

```bash
cao shutdown --all
cao shutdown --session NAME
```

| Option | Description |
|--------|-------------|
| `--all` | Shutdown all active sessions |
| `--session NAME` | Shutdown a specific session by name |

### Examples

```bash
# Shutdown all sessions
cao shutdown --all

# Shutdown a specific session
cao shutdown --session cao-staging-deploy
```

---

## cao profile

Manage agent profiles. Profiles define agent behavior, tools, and configuration.

### cao profile list

List all installed profiles.

```bash
cao profile list [--json]
```

| Option | Description |
|--------|-------------|
| `--json` | Output in JSON format: a list of objects with `name`, `source`, and `description` fields, sorted by name. Prints `[]` when no profiles are installed. |

### cao profile show

Display the full contents of a profile.

```bash
cao profile show NAME_OR_PATH
```

### cao profile preview

Inspect an installed worker's tool grants, delegation limits and workflow step
arguments as JSON. Run this local check with the server's CAO installation and
home. Use the lookup name after `--`. The command does not launch a provider or
approve a workflow.

```bash
cao profile preview --provider mock_cli -- reviewer
cao profile preview --provider mock_cli --step-tools-json '[]' -- reviewer
```

| Option | Description |
|--------|-------------|
| `--provider PROVIDER` | Required. Sets the provider in `step_args` without changing the profile's policy. |
| `--step-tools-json JSON` | Supply an existing step's `allowed_tools` override as a JSON array of tool names. An empty array requests no tools. |

The preview shows the worker's own policy. When a CAO terminal starts the workflow, CAO refuses the step if the worker's `allowedTools` exceed that terminal's delegation ceiling. Otherwise, CAO caps the worker's `delegateTools` at that ceiling.

In an operator shell without `CAO_TERMINAL_ID`, `cao workflow run` sends no caller ID. The worker's policy applies with no extra caller cap. See [Preview a workflow worker](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/agent-profile.md#preview-a-workflow-worker) for the policy checks.

### cao profile validate

Validate a profile for correctness.

```bash
cao profile validate NAME_OR_PATH
```

### cao profile remove

Remove an installed profile.

```bash
cao profile remove NAME [-y]
```

| Option | Description |
|--------|-------------|
| `-y` | Skip confirmation prompt |

### cao profile find

Search profiles by keyword.

```bash
cao profile find QUERY [--limit N] [--json]
```

| Option | Description |
|--------|-------------|
| `--limit N` | Maximum results to return (default: 10) |
| `--json` | Output in JSON format |

### cao profile templates

List available profile templates.

```bash
cao profile templates
```

### cao profile create

Create a new profile from a template.

```bash
cao profile create --template NAME --config FILE [--output-dir DIR]
```

| Option | Description |
|--------|-------------|
| `--template NAME` | Template to base the profile on, namespaced e.g. `aws/sqs-monitor` **(required)**. Run `cao profile templates` to list. |
| `--config FILE` | Configuration file for profile creation **(required)** |
| `--output-dir DIR` | Directory to write the profile to |

### Examples

```bash
# List all installed profiles
cao profile list

# Show a profile's configuration
cao profile show code-reviewer

# Validate a profile file
cao profile validate ./my-profile.md

# List available templates
cao profile templates

# Create a new profile from a template
cao profile create --template aws/sqs-monitor --config ./my-config.json

# Create a profile with a custom output directory
cao profile create --template aws/stepfunction --config ./config.json --output-dir ./agents

# Remove a profile (with confirmation)
cao profile remove old-profile

# Remove a profile without confirmation
cao profile remove old-profile -y
```

---

## cao schedule

Manage scheduled flows. Flows are automated sequences of agent operations that can run on a schedule.

### cao schedule add

Add a new scheduled flow from a file.

```bash
cao schedule add FILE_PATH
```

### cao schedule list

List all scheduled flows.

```bash
cao schedule list
```

### cao schedule remove

Remove a scheduled flow.

```bash
cao schedule remove NAME
```

### cao schedule disable

Disable a scheduled flow (keeps configuration but stops execution).

```bash
cao schedule disable NAME
```

### cao schedule enable

Re-enable a disabled scheduled flow.

```bash
cao schedule enable NAME
```

### cao schedule run

Manually trigger a scheduled flow.

```bash
cao schedule run NAME
```

### Examples

```bash
# Add a new scheduled flow
cao schedule add ./flows/nightly-tests.md

# List all scheduled flows
cao schedule list

# Manually run a flow
cao schedule run nightly-tests

# Disable a flow temporarily
cao schedule disable nightly-tests

# Re-enable it
cao schedule enable nightly-tests

# Remove a flow entirely
cao schedule remove nightly-tests
```

---

## cao config

Configuration management for CAO settings.

```bash
cao config
```

---

## cao init

Initialize CAO in the current directory or environment.

```bash
cao init
```

---

## cao install

Install an agent profile. `AGENT_SOURCE` is required and may be a built-in
profile name, a local `.md` path, or a URL on an allowlisted host
(`github.com`, `raw.githubusercontent.com` by default).

```bash
cao install AGENT_SOURCE [--provider PROVIDER] [--env KEY=VALUE] [--engine v2|v3|kas]
```

| Option | Description |
|--------|-------------|
| `--provider PROVIDER` | Provider to install for. Precedence: this flag, then the profile's `provider:` frontmatter, then `kiro_cli` |
| `--env KEY=VALUE` | Substitute a value into `${VAR}` placeholders in the profile (repeatable) |
| `--engine [v2\|v3\|kas]` | Kiro engine the agent file is for (`kiro_cli` only; `kas` is an alias of `v3`). `v3` writes one universal file both engines load; `v2` writes a v2-only file. Default: the profile's engine, else the installed file's format |

```bash
# Install a built-in profile
cao install code_supervisor

# Install from a local file
cao install ./my-agent.md

# Install for a specific provider
cao install developer --provider claude_code

# Install a Kiro agent for the v3 engine (preview)
cao install reviewer --provider kiro_cli --engine v3
```

---

## cao update

Update CAO to the latest version. Automatically detects how CAO was installed (git, PyPI registry, or local) and runs the appropriate upgrade command.

```bash
cao update
```

### Behavior by install method

| Install source | What `cao update` does |
|----------------|------------------------|
| PyPI (`uv tool install cli-agent-orchestrator`) | Runs `uv tool upgrade cli-agent-orchestrator` |
| PyPI with version pin (`==2.3.0`, `<3.0`) | Runs `uv tool install 'cli-agent-orchestrator[<extras>]@latest' --upgrade --with …` (unpins, and passes CAO's extras and each `--with` package back), or stops before uv runs when it cannot carry one |
| Git (`uv tool install git+...`) | Runs `uv tool upgrade cli-agent-orchestrator --reinstall` |
| Local directory / editable | Prints guidance (cannot auto-update a local install) |

After updating, restart any running `cao-server` to pick up the new version.

Packages you added to CAO's tool environment with `--with`, such as a decider, are kept by the
unpinned PyPI path and the git path, where uv reuses its install receipt. The version-pinned
path writes a new receipt, so `cao update` passes CAO's extras and each recorded package back.
It exits non-zero before uv runs, and prints the receipt path with a command to finish by hand,
when it cannot do that: a git, URL, editable or marker entry, a wheel or directory that is gone,
or index settings recorded while any package is carried. A local install prints guidance and
carries nothing. Check your packages after an update; see
[the setup runbook](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/ephemeral-agents-agent-setup.md#3-install-the-decider-into-the-servers-python).

### Examples

```bash
# Update CAO
cao update

# If installed from git, it will fetch the latest commits:
# $ uv tool upgrade cli-agent-orchestrator --reinstall
```

---

## cao decisions

Manage launch decisions: whether a decider may choose a delegated agent's model size, effort or
CLI. Every decision point is off by default. See
[Launch decisions](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/decisions.md)
for what each point does and what a decider receives.

| Subcommand | What it does |
|------------|--------------|
| `status` | Show effective local settings, installed deciders and their recent outcomes |
| `set POINT STATE [--decider NAME]` | Set `model.route`, `effort.route`, `provider.route` or `task.features` to `off`, `shadow` or `on` |
| `off` | Turn every point off and wait for in-flight decider requests |
| `enable NAME` / `disable NAME` / `show NAME` | Run an installed decider's consent, revoke or status command (consent needs an interactive terminal) |
| `tier PROVIDER TIER [MODEL] [--unset]` | Map a provider's `small`, `medium` or `large` tier to a model id |
| `table POINT OPTION --profile NAME \| --role NAME` | Set the built-in `fixed_table` decider's answer |
| `exclude --add NAME \| --remove NAME` | Keep an installed profile on its own model |
| `tune [--on-timeout-ms N] [--threshold X] [--retention-days N]` | Change the timeout, confidence threshold or record retention |
| `list [--point P] [--since T] [--limit N]` | List content-free decision records, newest first |
| `purge [--before T \| --all] [--rotate-key]` | Delete records, optionally rotating the hash key |
| `match show \| check \| explain` | Show, check and explain the local model catalog |

```bash
cao decisions status
cao decisions set model.route shadow --decider fixed_table
cao decisions off
```

---

## cao act

Check what an outward action would make public, and save a pull request that an agent wants to open,
so that a person can read it. Nothing is sent. Off by default: switch it on with `cao config set act.enabled true`. See
[Outward actions](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/act.md) for the
output, the exit codes and the limits.

| Subcommand | What it does |
|------------|--------------|
| `check KIND --workplace NAME --repo OWNER/NAME [OPTIONS]` | Measure `open_pr` or `push_branch` and send nothing |
| `propose open_pr --workplace NAME --repo OWNER/NAME --base BRANCH --branch BRANCH --title-file FILE [OPTIONS]` | Save a pull request for a person to read |
| `status [ID [--online]]` | List the proposals that wait, or show one in full. `--online` compares it with GitHub as it is now; exit code 3 means that something is unknown |
| `reject ID [--reason TEXT]` | End a proposal that waits |
| `rules [confirm] --workplace NAME` | Show your rules for a workplace, or confirm them in a terminal |

```bash
cao act rules --workplace shop
cao act check open_pr --workplace shop --repo acme/shop --base main --local-base origin/main \
  --branch fix/login --title-file title.txt --body-file body.txt
cao act check push_branch --workplace shop --repo acme/shop --base main --branch fix/login --online
cao act propose open_pr --workplace shop --repo acme/shop --base main --branch fix/login \
  --title-file title.txt --body-file body.txt
cao act status
cao act status 7b82b771 --online
cao act reject 7b82b771 --reason "Too big"
```

---

## cao env

Manage environment settings for CAO sessions.

```bash
cao env
```

---

## cao mcp-server

Start an MCP server inline (within the current process).

```bash
cao mcp-server
```

---

## cao info

Display information about the current CAO session (database path, active session context). For version info, use `cao --version`.

```bash
cao info
```

---

## cao memory

Memory management for agent sessions.

```bash
cao memory
```

---

## cao skills

Skills management for agent capabilities.

```bash
cao skills
```

---

## cao terminal

Terminal management for multi-terminal sessions.

```bash
cao terminal
```

---

## cao workflow

Workflow management for complex multi-step operations.

```bash
cao workflow
```

---

## cao worktrees clean

List leftover CAO-managed git worktrees, or remove them with `--yes`.

```bash
cao worktrees clean          # dry run: list only
cao worktrees clean --yes    # remove them
```

The command acts on the git repository containing the current directory, and
only ever touches worktrees under that repository's `.cao/worktrees/`
directory (including CAO worktrees nested inside one of them, which are
removed before their parent). Run inside a CAO worktree, it covers only the
worktrees nested in that worktree. Outside a git repository it exits with an
error telling you to run it inside one.

`--yes` force-removes each listed worktree, discarding any uncommitted or
untracked files in it. Branches are only safe-deleted (`git branch -d`): a
`cao/<terminal_id>` branch with unmerged commits is kept and reported, never
force-deleted.

Skipped, in both dry run and `--yes`:

- Worktrees of live terminals, and parents containing a live nested worktree.
  A terminal counts as live while its record exists in the CAO database,
  including a live terminal whose working directory is inside the worktree.
  If a worktree is always skipped because of a stale record, shut that
  session down first (`cao shutdown`, see above), then run the command again.
- Detached-HEAD worktrees whose HEAD commit is on no branch, so those commits
  are not discarded.
- Worktrees created in the last two minutes, which may belong to a terminal
  that is still starting up.

If the terminal database cannot be read, live worktrees cannot be ruled out:
a dry run warns about this, and `--yes` refuses to remove anything.

If a worktree cannot be removed (for example it is locked), it is left in
place, any parent containing it is also kept, and the command exits non-zero.

---

## cao fleet

Inspect and tear down a CAO fleet's workers. A *fleet* is a cluster that runs one
agent per worker, each with its own `cao-server`; these commands reach it through
the fleet's worker broker over HTTP and know nothing about Kubernetes.

Both `cao fleet` and `cao worker` read the same two variables and take no other
configuration:

```bash
export CAO_ELASTIC_BROKER_URL=http://127.0.0.1:9890   # a port-forward is enough
export CAO_ELASTIC_BROKER_TOKEN=...
```

Without both, every subcommand exits with `No fleet configured.` — neither group
ever falls back to the `cao-server` on this machine. See
[Environment Variables](environment-variables.md#remote-fleets-env-var-only).

:::warning[`cao shutdown` and `cao fleet shutdown` are different commands]
`cao shutdown` stops tmux sessions on **this machine**. `cao fleet shutdown`
releases workers in a **remote cluster**, and the agent sessions inside them go
with the workers.
:::

### cao fleet status

Summarise the fleet: whether the broker is reachable, and what it is holding.

```bash
cao fleet status [--json]
```

| Option | Description |
|--------|-------------|
| `--json` | Output in JSON format |

A settled count is not an error count. `completed` and `released` are the normal
end of a task; `terminated`, `failed` and `expired` are the three the broker
records a reason for, and `cao worker list --all` prints those reasons.

### cao fleet shutdown

Release every live worker in the fleet.

```bash
cao fleet shutdown [--yes] [--json]
```

| Option | Description |
|--------|-------------|
| `--yes`, `-y` | Skip the confirmation prompt |
| `--json` | Output in JSON format (requires `--yes`) |

This deletes the workers and their sessions; nothing is resumable afterwards. It
does **not** touch the supervisor, the panel, or the cluster itself — those are
deployed and removed by the cluster's own manifests, so this command cannot leave
you without the fleet you would use to make new workers.

`--json` cannot ask for confirmation without corrupting its own output, so it
requires `--yes`; the two together are the only unattended form. The exit code is
non-zero if any worker could not be released, in both modes.

### Examples

```bash
# Is the broker there, and what is it holding?
cao fleet status

# Release everything, interactively
cao fleet shutdown

# Release everything from a script, and fail the step if any worker survived
cao fleet shutdown --yes --json
```

---

## cao worker

Inspect and talk to one worker in a remote fleet. These are `cao session`'s verbs
pointed at a single worker, and they name no scheduler: a worker is addressed the
same way whatever the fleet runs it as. Configuration is the two variables under
[`cao fleet`](#cao-fleet).

### cao worker list

List the workers the broker knows about.

```bash
cao worker list [--all] [--json]
```

| Option | Description |
|--------|-------------|
| `--all` | Include settled leases and the reason each settled |
| `--json` | Output in JSON format |

Settled leases are hidden by default and are the interesting rows when a
delegation claimed success and produced nothing: the broker's ledger records why
a worker is gone, which a deleted pod cannot answer and the supervisor's own
transcript does not contain.

### cao worker status

Show a worker's lease and what its agent is doing.

```bash
cao worker status WORKER_ID [--json]
```

| Option | Description |
|--------|-------------|
| `--json` | Output in JSON format |

Two sources, and both are needed: the lease says whether the cluster still
considers the worker alive, the terminal says whether the agent inside it is
working. They disagree in exactly the case worth catching — a Ready pod whose
agent finished minutes ago without saying so.

### cao worker send

Send a message to a worker's agent and print its reply.

```bash
cao worker send WORKER_ID MESSAGE [--async] [--timeout N]
```

| Option | Description |
|--------|-------------|
| `--async` | Send and return immediately, without waiting for the reply |
| `--timeout N` | Seconds to wait for the agent to finish (default 300; ignored with `--async`) |

Done-detection is the same logic a local `cao session send` uses, with the status
read through the broker rather than re-implemented, so a worker running a provider
that idles mid-turn is not reported as hung.

### cao worker sessions

List the sessions and terminals inside a worker.

```bash
cao worker sessions WORKER_ID [--json]
```

| Option | Description |
|--------|-------------|
| `--json` | Output in JSON format |

### cao worker attach

Talk to a worker's agent turn by turn until you exit.

```bash
cao worker attach WORKER_ID
```

### cao worker logs

Print a worker's container log — the smallest thing that makes a worker which
failed to boot diagnosable without handing the caller `kubectl`.

```bash
cao worker logs WORKER_ID [-n LINES] [-f]
```

| Option | Description |
|--------|-------------|
| `-n`, `--tail LINES` | Lines to show (default 200) |
| `-f`, `--follow` | Stream new lines as they arrive |

### cao worker release

Release one worker, deleting it and the session it was running.

```bash
cao worker release WORKER_ID
```

### Examples

```bash
# What is live right now?
cao worker list

# Why did that worker disappear?
cao worker list --all

# Ask one worker a question and wait for its answer
cao worker send a1b2c3d4 "summarise what you changed"

# Fire and forget
cao worker send a1b2c3d4 "keep going" --async

# Follow a worker that never became ready
cao worker logs a1b2c3d4 -f

# Hand one worker back without touching the rest of the fleet
cao worker release a1b2c3d4
```

---

## Providers

CAO supports multiple agent providers. Specify a provider with the `--provider` flag on `cao launch`.

| Provider | Description |
|----------|-------------|
| `kiro_cli` | Kiro CLI (default) |
| `claude_code` | Claude Code |
| `codex` | OpenAI Codex |
| `kimi_cli` | Kimi CLI |
| `copilot_cli` | GitHub Copilot CLI |
| `opencode_cli` | OpenCode CLI |
| `omp` | Oh My Pi |
| `hermes` | Hermes |
| `cursor_cli` | Cursor CLI |
| `antigravity_cli` | Antigravity CLI |
| `qwen_cli` | Qwen Code |
| `grok_cli` | Grok Build CLI |
| `mcode` | MiniMax Code |
| `vibe` | Mistral Vibe |

### Example

```bash
# Launch with Claude Code as the provider
cao launch "Analyze this codebase" --agents analyst --provider claude_code

# Launch with Codex
cao launch "Write unit tests" --agents test-writer --provider codex
```

---

## Deprecated Commands

| Command | Replacement |
|---------|-------------|
| `cao flow` | Use `cao schedule` instead |
