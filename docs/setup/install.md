---
feature: install
title: Install CAO and launch a first supervisor
applies_to: cao --version; cao install --provider; cao launch --provider --headless --auto-approve --session-name; cao session list --json; cao session send; cao shutdown --session; GET /health with "status" and "components"
user_steps: [2, 5, 6, 7, 10]
consent_before: [2, 3, 4, 6, 7, 8, 9, 11, 12]
touches: [system packages, uv tool environment, ~/.local/bin, shell rc files, CAO home, provider config, ~/.claude/settings.json, tmux]
undo: true
---

# Install CAO and launch a first supervisor: a runbook an agent can follow

This page is for the case where you ask your agent to "install CAO for me" or "get CAO
running on this machine". It is written so the agent can follow it step by step, and plain
enough for you to read along.

**Why a runbook.** Most of the ways a first install goes wrong are silent:

- without `--provider`, CAO uses the installed profile's recorded provider; if there is
  none, it defaults to Kiro CLI and can fail when only Claude Code or Codex is installed;
- the `cao` on your `PATH` can belong to another install than the `cao-server` you started,
  so the CLI talks to a server running different code;
- `cao-server` starts provider CLIs with **its own** `PATH`. A CLI your shell finds can be
  missing for the server, and a Claude launch can wait about two minutes before timing out;
- CAO filters the variables it explicitly forwards, but the shared tmux server's global
  environment also reaches panes and may contain exported keys;
- a provider that isn't logged in sits on its sign-in screen inside the pane, which looks
  like a hang;
- `cao-server` runs in the foreground: closing its terminal stops orchestration, **not**
  the agents still running in tmux.

Each step below ends with a check, so a failure shows up at that step.

For what CAO is, see the [README](../../README.md). For the providers, this guide hands over
to [Set up a provider for CAO](providers.md). This page only covers getting CAO installed and
one supervisor answering.

## Before you start

- **This is for a machine without a running CAO.** If step 1 finds a `cao-server` already
  answering, stop and ask: updating is [Updating CAO](../updating.md), not this guide.
- **A Claude Code launch can add one key to `~/.claude/settings.json`.** CAO adds
  `skipDangerousModePermissionPrompt: true` only for a launch with
  `--dangerously-skip-permissions`, when the key is missing and the file is usable (see
  `providers/claude_code.py`, `_ensure_skip_bypass_prompt_setting`). This also suppresses
  the warning for your own `claude --dangerously-skip-permissions` runs. Which launches
  carry the flag, what CAO never overwrites, and how the file can still end with `true`:
  [Permission Bypass](../claude-code.md#permission-bypass). Step 9 backs up the key's prior
  state first; step 12 explains how to restore it. This guide also installs packages,
  changes `PATH`, writes CAO's home and a profile, and starts a server.
- **Prerequisites:** Use Bash on macOS or Linux. Have `python3` on `PATH`, plus
  `curl` and `lsof`, before preflight. For a checkout or a source install, also
  have Git and CA certificates for HTTPS. On minimal Ubuntu or Debian images,
  have the user run this line as root. On a machine with `sudo`, the user can
  prefix each `apt-get` command with `sudo`. Run the rest of the guide as a normal
  user.

  ```bash
  apt-get update && apt-get install -y python3 curl lsof ca-certificates git sudo
  ```

  For missing packages on other systems, have the user use the system package
  manager. If `python3` is missing when you run preflight, follow the Python
  instructions in step 2. A provider account is needed from step 5 onward
  for the first supervisor launch.
- **The first launch talks to a model.** The smoke test in step 11 sends one short prompt,
  which your provider account pays for.

### Rules for the agent

The operator is the person responsible for the server and its launch environment. The user is the person the agent works for. They may be the same person.

1. **Stop at the first failed check** and report it. Don't guess past a refusal.
2. **Ask for the user's explicit OK before** installing anything (steps 2 and 3),
   editing shell rc files (step 4), starting or restarting the server (steps 6 and 7),
   writing the agent profile (step 8), launching (step 9), sending the smoke-test prompt
   (step 11) and every undo (step 12).
3. **Logins, keys and `sudo` are the user's.** Never type at their prompts or handle a
   token or a password. Hand them the exact command (before preflight and in
   steps 2, 5 and 10).
4. **Never print secrets.** No bare `env` or `printenv`, no echoed values, no `cat` of a key
   file, no `cao env list`. Report variable names only
   (`awk 'BEGIN { for (key in ENVIRON) print key }' | sort`).
5. **Use exact names** from this page or from the user, never a short name you heard.
6. **Ask one question at a time**, and don't ask again for something you already have.
7. **Never stop a process you didn't start.** Find processes by port, never by matching
   command-line text.

> **User step.** Marks a step you hand to the user. Wait for them to say it's done.

**Check before use** marks a command this page can't verify offline (a vendor's install
link). Check it against the vendor's current docs first.

## The steps at a glance

1. Preflight: what is already here.
2. Install the prerequisites: Python, uv and tmux 3.3+.
3. Install CAO.
4. Check the `cao` on your `PATH` is the one you installed.
5. Get one provider ready (the login is the user's).
6. Start `cao-server` and check `/health`.
7. Check the server runs this install, and can find the provider.
8. Install the `code_supervisor` profile for that provider.
9. Launch with an explicit `--provider`.
10. Attach, and check what reached the pane.
11. Smoke test.
12. Stop, and undo.

## 1. Preflight

Read-only. Run it in the shell you will start `cao-server` from:

```bash
uname -s                                   # Darwin or Linux
command -v uv && uv --version
if command -v python3; then
  uv python find '>=3.11' 2>/dev/null || python3 --version
else
  echo 'python3 missing: follow step 2'
fi
tmux -V
command -v lsof
command -v cao && cao --version
if command -v curl; then
  PORT="${CAO_API_PORT:-9889}"
  curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" || echo "nothing answers on port $PORT"
else
  echo 'curl missing: install the preflight packages and retry'
fi
```

**What you should see:** `Darwin` or `Linux`; paths for `python3`, `curl` and `lsof`; and
`nothing answers on port 9889` (or the port you set). Record any missing uv,
Python 3.11+, tmux 3.3+ or `cao`. Steps 2 and 3 cover those installs.

- If `curl` or `lsof` is missing, have the user install the preflight packages
  above and repeat the check.
- If preflight prints `python3 missing: follow step 2`, install a system
  `python3` using step 2. If it is still missing when you repeat the check, report
  `python3 missing: stop and ask` and check the shell with the user.
- A JSON line with `"service": "cli-agent-orchestrator"` means a CAO server already runs here.
  Stop and ask the user: they may want [Updating CAO](../updating.md), or a second server on
  another port (set `CAO_API_PORT` in every shell that uses it).
- `cao` already on the `PATH` with no server running: ask the user whether to keep that
  install or replace it. Step 4 checks which one wins.
- Anything other than `Darwin` or `Linux`: stop.

## 2. Install the prerequisites

Install only what step 1 found missing. Each install changes the system, so get the user's
OK first. A command that needs `sudo` is a **user step**: the password is theirs.

**uv.** Use the vendor's instructions (**check before use**:
<https://docs.astral.sh/uv/getting-started/installation/>). Prefer a package manager
(`brew install uv` on macOS). If the user picks the standalone installer, download the
script to a file, let them read it, and let them run it: never pipe a download into a shell.
uv's installer puts `uv` in `~/.local/bin`. Open a new shell or follow the
installer's instructions to add it to `PATH` before the checks below.

**Python 3.11 or later.** CAO needs 3.11+ (`requires-python = ">=3.11"` in
`pyproject.toml`). If preflight could not find `python3`, have the user install
it with the system package manager. On Ubuntu or Debian, use the package line
above. The guide's checks need a `python3` command on `PATH`.
Once that command is available, run `uv python find '>=3.11'`. If it finds no
suitable interpreter, install a newer system Python or let uv fetch one:

```bash
uv python install 3.12
```

**tmux 3.3 or later.** On macOS, `brew install tmux`. On Linux, the distribution's package
is fine if it's 3.3 or later (Ubuntu 24.04 ships 3.4; older releases can ship less). If the
package is too old, the repo's [`tmux-install.sh`](../../tmux-install.sh) tries the package
manager and then builds from source. It runs `sudo`, so it's a user step, and it offers to
replace `~/.tmux.conf` (the user answers that prompt).

> **User step.** For anything that needs `sudo`, such as this Debian or Ubuntu example:
>
> ```bash
> sudo apt-get install -y tmux
> ```

**Check:** run step 1's commands again, then the tmux version test:

```bash
python3 - "$(tmux -V)" <<'EOF'
import re, sys
m = re.search(r"(\d+)\.(\d+)", sys.argv[1])
print("tmux ok" if m and (int(m[1]), int(m[2])) >= (3, 3) else "tmux too old: need 3.3 or later")
EOF
uv python find '>=3.11'
```

**What you should see:** `tmux ok`, and a path to a Python 3.11 or later.
`No interpreter found` means no suitable Python: go back to the Python part.

**What tmux passes to agents.** CAO uses the default, shared tmux server. Its **global
environment** reaches every pane, in addition to the variables CAO explicitly forwards
from the server (`clients/tmux.py`,
`_ESSENTIAL_ENV_KEYS` and `_forwarded_server_env`): `HOME`, `PATH`, `SHELL`, `USER`, `LANG`,
`LC_ALL`, `LC_CTYPE`, `TERM`, `SSH_AUTH_SOCK`, `DISPLAY`, `XDG_RUNTIME_DIR`, `QWEN_HOME`,
`QWEN_RUNTIME_DIR`, `DO_NOT_TRACK`, the six `CLAUDE_CODE_USE_*` and `CLAUDE_CODE_SKIP_*`
auth flags, and names starting `CAO_`, `KIRO_`, `MISE_` or `AWS_` (values under 2048
bytes). Other variables, including `ANTHROPIC_API_KEY` and `OPENAI_API_KEY`, can arrive
through tmux's global environment (inherited when tmux first started), through the pane's
shell rc files, or via
`cao launch --env KEY=VALUE`. Names starting `CLAUDE` (other than those six flags), `CODEX_`
or `__MISE_` are refused even with `--env`; loader, shell and interpreter startup
variables, including `AWS_CONFIG_FILE` and `AWS_SHARED_CREDENTIALS_FILE`, are also
refused. The full rules are in
[Forwarding env vars to spawned agents](../tmux.md#forwarding-env-vars-to-spawned-agents).
That's why [the provider guide](providers.md) uses each CLI's own login rather than an
exported key. Step 10 checks both CAO's forwarded slice and tmux's global environment;
stop if either contains a key the user did not intend to share with agents. Claude Code
may use an inherited `ANTHROPIC_API_KEY` instead of the user's subscription login.

## 3. Install CAO

Get the user's OK, then install CAO as a uv tool. Ask which source they want:

```bash
# The current main branch (what the README installs):
uv tool install git+https://github.com/awslabs/cli-agent-orchestrator.git@main --upgrade

# Or the latest tagged release from PyPI:
uv tool install cli-agent-orchestrator --upgrade
```

**What you should see:** uv reports the installed executables. Current builds
include `cao`, `cao-mcp-server`, `cao-ops-mcp-server`, `cao-server`, `cao-stop-hook`
and `cao-telemetry-receiver`. The receiver collects Claude Code log metadata locally.
Older builds may have fewer entries.

```bash
uv tool list --show-paths
```

**What you should see:** `cli-agent-orchestrator v<version> (<path>)`, then its
executables, each under the folder `uv tool dir --bin` prints (`~/.local/bin` by default).

- `No interpreter found` or a Python version error: step 2's Python check didn't pass.
- A warning that ends `is not on your PATH`: go on to step 4, which fixes it.

## 4. Check the `cao` on your `PATH` is the one you installed

```bash
# Run in Bash.
hash -r && (
[ "$(type -t -- cao)" = file ] && CLI="$(command -v cao)" && TOOL_BIN="$(uv tool dir --bin)" && [ -n "$TOOL_BIN" ] && [ -f "$TOOL_BIN/cao" ] || { echo "check the CLI and uv tool paths: stop and ask" >&2; exit 1; }
python3 -c 'from pathlib import Path; import sys; print(*(Path(p).resolve(strict=True) for p in sys.argv[1:]), sep="\n")' "$CLI" "$TOOL_BIN/cao" && "$CLI" --version
)
```

**What you should see:** the same path twice, under `$(uv tool dir)/cli-agent-orchestrator/`,
and `cao, version <version>`.

- `check the CLI and uv tool paths: stop and ask`: verify that `cao` resolves to a file and that
  `uv tool dir --bin` succeeds and contains `cao`. If only the uv bin folder is missing from
  `PATH`, get the user's OK to run `uv tool update-shell` (it edits shell rc files), then open
  a new terminal and check again.
- Two different paths: another `cao` comes first on the `PATH` (an older pipx or venv
  install, say). Show the user both paths and ask which to keep. Don't remove either
  yourself.

## 5. Get one provider ready

Ask the user which provider to use: Claude Code (`claude_code`), Codex (`codex`) or Kiro CLI
(`kiro_cli`). Keep the exact provider id: every later step passes it as `--provider`.
Ask for the project folder the agents will use, check `test -d '<project folder>'`, and
keep that exact path for the provider's first run and step 9. Never guess a folder.

Then follow [Set up a provider for CAO](providers.md) for that provider up to and including
its **first run** step. That covers installing the CLI, **the user's login**, and a first
run in a normal terminal. Come back here before its "launch under CAO" step.

> **User step.** Hand the login and first-run commands in the provider guide to the user.
> Wait until they confirm both are done.

**What you should see:** the provider guide's first-run check passed, and you
know the folder that holds the CLI (for example `~/.local/bin`).

## 6. Start `cao-server` and check `/health`

`cao-server` runs in the foreground until it's stopped. Stopping it does **not** stop the
tmux sessions or provider CLIs: stop agents with `cao shutdown --session …` before stopping
the server (step 12). It starts each provider CLI with **its own** environment, so start it from a
shell where step 5's CLI resolves. Ask the user how they want to run it:

- **A. In a terminal they keep open** (best for a first run; they can watch its log). This is
  the user's to do:

  > **User step.** In a new terminal, where the provider's CLI is on the `PATH`, do the
  > [provider step 4](providers.md#4-check-the-server-and-the-pane-find-the-same-cli) lookup
  > and create its detached check session **before** starting the server:
  >
  > ```bash
  > hash -r
  > command -v '<provider CLI>'     # substitute claude, codex or kiro-cli; must print a path starting with /
  > tmux new-session -d -s '<name>' -c '<working-directory>' -e "PATH=$PATH"
  > cao-server
  > ```
  >
  > `<working-directory>` is the project folder from step 5. For `<name>`, pick a new session name
  > that does not start with `cao-` (CAO names its own sessions `cao-…`).
  >
  > `command -v` and the absolute-path rule are POSIX, so the lookup works in Bash and zsh. In both,
  > a function prints its name and an alias prints its definition (Bash manual, `command`; zsh
  > manual, Shell Builtin Commands, `whence`). If the result doesn't start with `/`, stop and ask.
  >
  > Leave that terminal open. Keep the lookup result local for the provider comparison in step 7.

- **B. In the background, started by the agent**, with the user's OK. Its log goes to a file
  in CAO's log folder:

  ```bash
  LOG="$HOME/.aws/cli-agent-orchestrator/logs/cao-server.foreground.log"
  mkdir -p "$(dirname "$LOG")"
  nohup cao-server >>"$LOG" 2>&1 </dev/null &
  echo "started cao-server, pid $!"
  ```

  Keep the pid: it is how step 12 stops this server and nothing else.

Either way, use the wait loop in
[Restart the server and wait for `/health`](snippets.md#restart-the-server-and-wait-for-health).
On this first start there is no earlier process to restart or compare: run the snippet's
check block after starting. The operator checks the process start time and keeps
the process arguments local. Step 7 checks the interpreter match.
Never replace the loop with a fixed `sleep`. Then request `/health` on the same port.

**What you should see:** one JSON object with `"status": "ok"`,
`"service": "cli-agent-orchestrator"`, `"version"` equal to what `cao --version` printed, and
`"terminal_backend": "tmux"`.

- `no answer`: read the end of the server's log (option B's file, or the user's terminal)
  and report it.
- The server exits with a line starting `cao: another server (PID <pid>, port <port>, started <time>) already owns` (the CAO home is on the next line):
  a CAO server already uses this CAO home. Go back to step 1; don't stop that server.
- `address already in use`: another program holds the port. Go back to step 1.
- A different `"version"`: the server isn't this install. Step 7 shows which one it is.

## 7. Check the server runs this install, and can find the provider

Follow [Find the server's Python](snippets.md#find-the-servers-python). Keep process arguments local.
Require the discovery message `CAO /health verified on port <port>` and step 4's CLI path on both of the last two lines.
Stop if discovery reports the uv fallback.

For every provider, follow the [server and pane `PATH` check](providers.md#4-check-the-server-and-the-pane-find-the-same-cli).

> **User step.** The operator compares the lookup in the launch environment and working directory with the lookup in the representative pane.
> For option A, the operator already ran the lookup and created the check session in the server's terminal in step 6.
> For option B, after the operator's OK, the agent shows and runs the detached check-session command in provider step 4 from the shell that started the server.
> The operator uses `tmux attach -t =<name>` for the pane lookup.
> Ask only whether the two lookups agree.

For Claude Code, also check the server component:

```bash
curl -sf "http://127.0.0.1:${CAO_API_PORT:-9889}/health" | python3 -c 'import json, sys; print("claude:", json.load(sys.stdin)["components"]["claude"])'
```

**What you should see:** `claude: ok`. If unavailable, correct the launch environment and use the [approved restart procedure](snippets.md#restart-the-server-and-wait-for-health):
the operator stops option A, the agent stops only its own option B process, then rerun steps 6 and 7.

## 8. Install the `code_supervisor` profile for that provider

Before any write, follow the source check in [provider step 5](providers.md#5-launch-under-cao).
Use its source and enabled-store checks to choose `PROFILE_TARGET`, including the built-in name route on a fresh install.
For every provider, use the linked backup and post-install hash procedure and run its backup block
before installing into the verified CAO home. Retain the private backup, absence records and hashes for step 12.

Install the profile for the provider from step 5:

```bash
PROVIDER='<claude_code | codex | kiro_cli>'
cao install "$PROFILE_TARGET" --provider "$PROVIDER"
```

Run the linked hash block immediately after install. Continue to step 9 after it
succeeds.

**What you should see:**

```text
✓ Agent 'code_supervisor' installed successfully
✓ Context file: <CAO home>/agent-context/code_supervisor.md
```

When `PROFILE_TARGET` is a file (the reviewed-copy route, a `.md` path), the output starts with
one more line, `✓ Copied agent from file to local store`, before the two above
(`cli/commands/install.py`).
For `kiro_cli` the output ends with one more line, `✓ kiro_cli agent: ~/.kiro/agents/code_supervisor.json`.
Kiro reads that file, and the provider guide checks it in its
[Kiro section](providers.md#kiro-cli-v2-kiro_cli).

- `Error: Invalid value for '--provider': '<id>' is not one of ...`: the provider id isn't
  exact. Use one of the three ids above.

## 9. Launch with an explicit `--provider`

**Always pass `--provider` to make your choice explicit.** Without it, CAO uses the
profile's recorded provider (set by `cao install --provider`), then defaults to `kiro_cli`
only if none is recorded. If that selects Kiro on a machine without Kiro, it fails with:

```text
Error: cao-server refused the launch (400): Kiro engine 'v2' cannot start because 'kiro-cli' was not found. Install Kiro CLI or select another provider.
```

Launch from the project folder the agents should work in. CAO asks for confirmation after it
prints the tool policy, and an agent's shell can't answer that prompt. So first show the user
the policy with a run that stops at the prompt and creates nothing for the three documented
providers (`claude_code`, `codex`, `kiro_cli`). Providers without this confirmation gate,
such as `mock_cli`, create a session at once; never preview them:

```bash
cd '<project folder>'
cao launch --agents code_supervisor --provider "$PROVIDER" --headless --session-name first </dev/null
```

**What you should see:** `Agent 'code_supervisor' launching on <provider>:`, then the
`Allowed:`, `Blocked:`, `Delegates:`, `Enforcement:` and `Directory:` lines, and finally
`Proceed? [Y/n]: Error:` with exit status 1. No session exists yet (`cao session list`
prints `No active sessions`). Show the user those lines.

With the user's OK to that policy, launch for real. `--auto-approve` only answers that prompt.

For `claude_code`, get the user's OK **before** recording the prior key state or
launching. Follow [the key-only capture procedure](providers.md#claude-settings-undo)
before launch. If the file isn't valid JSON, or isn't a JSON object, the capture stops
on it: stop and ask the user before launching, because the launch waits at Claude
Code's Settings Error dialog until a person answers it (the options are listed under
[Permission Bypass](../claude-code.md#permission-bypass)). CAO leaves such a file as it is,
so there is nothing to undo.
The file can also end with `true` that CAO did not write, because Claude Code records it
when its bypass dialog is accepted. The rules are in
[Permission Bypass](../claude-code.md#permission-bypass).

`--auto-approve` doesn't change the policy:

```bash
cao launch --agents code_supervisor --provider "$PROVIDER" --headless --auto-approve --session-name first
cao session list --json
```

**What you should see:** `Session created: cao-first` and `Terminal created: code_supervisor-<id>`;
then a JSON list with `"session": "cao-first"` and a `"conductor"` object whose
`"provider"` is yours and whose `"status"` is `idle` (statuses are lowercase in JSON).

- `waiting_user_answer`: the provider shows a prompt in the pane, almost always its sign-in
  or a first-run question. Go to step 10 and have the user look. Don't type into it yourself.
- `(500): Failed to create session: ... initialization timed out after 60s`: the CLI didn't
  start in the pane. Rerun step 7's `PATH` check, and the provider guide's first run.
- The user would rather work in the session than have it detached: they can run the same
  launch without `--headless` and `--auto-approve` in their own terminal. It asks
  `Proceed?`, then attaches.

## 10. Attach, and check what reached the pane

> **User step.** In a terminal of their own:
>
> ```bash
> tmux attach -t cao-first
> ```
>
> They should see the provider's prompt, not a sign-in screen. To leave without stopping
> it: Ctrl-b, then d.

The [web UI](../web-ui.md) at `http://localhost:9889` is the other way in, on an install from
PyPI: the bundle ships in the released wheel. `web_ui/` is build output that git doesn't
track, so an install built from source, such as the `@main` line in step 3, has no bundle,
and `/` answers `404`. Use `tmux attach` there.

**What you may check yourself:**

```bash
tmux has-session -t cao-first && echo "session is up"
tmux show-environment -t cao-first | grep -v '^-' | cut -d= -f1 | sort
tmux show-environment -g | grep -v '^-' | cut -d= -f1 | sort
```

**What you should see:** `session is up`, then only variable **names** (tmux escapes
newlines in values, and `cut` drops the values). The first list is CAO's session slice;
the second is the shared tmux server's global environment. Both can reach the pane, as
can variables set by its shell. If either lists a key the user didn't intend to share,
stop and ask before continuing. A name absent from the first list may still arrive through
tmux or the pane's shell; the provider guide says which names matter.

Then confirm CAO's MCP tools reached the supervisor: follow the provider guide's
[MCP tools check](providers.md#6-confirm-caos-mcp-tools-show-up).

## 11. Smoke test

Get the user's OK: this sends one prompt to the model.

```bash
cao session send cao-first "Reply with one line: the names of your tools that come from cao-mcp-server, comma-separated." --timeout 300
cao session status cao-first --json
```

**What you should see:** a one-line reply that names `assign`, `handoff` and `send_message`.
Then read it in a second place: the JSON's `"conductor"` object has a `"status"` of
`completed` or `idle`, and its `"last_output"` holds the same reply. The user can see it
in the attached pane too.

- `Terminal ... is currently processing. Wait for it to finish before sending.`: wait
  until status is idle or completed, then rerun the `cao session send` command above.
- A reply without `assign` and `handoff`: the supervisor has no CAO tools. Go to the provider
  guide's MCP tools check.

When both agree, CAO is installed and a supervisor answers.

## 12. Stop, and undo

Each of these stops something or removes files, so get the user's OK for each.

1. **Stop the session:**

   ```bash
   cao shutdown --session cao-first
   cao session list
   ```

   **What you should see:** `✓ Shutdown session 'cao-first'`, then `No active sessions`.

2. **Stop the server.** Option A: the user presses Ctrl-C in its terminal. Option B: stop the
   pid step 6 printed, only if it's still the process on the port:

   ```bash
   PORT="${CAO_API_PORT:-9889}"
   PID="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t | head -n 1)"
   [ "$PID" = '<pid from step 6>' ] && kill "$PID" || echo "the listener is not the server you started: stop and ask"
   ```

   **What you should see:** nothing, and then step 1's `nothing answers on port 9889`.

3. **Undo the installed profile** (if the user wants to undo it). For every provider,
   with the user's OK, use [the hash-guarded undo](providers.md#7-undo). It restores or
   removes the agent-store and agent-context profile files, including the recorded
   provider, and the Kiro agent file if applicable. If any post-install hash differs,
   leave all those files alone and ask the user. If preserving the CAO home without
   undoing the profile, say clearly that the profile and its recorded provider remain
   installed. Step 9's key-state record remains until undo.

4. **Undo the Claude Code key** (if a Claude Code launch set it, or Claude Code recorded it). The
   `~/.claude/settings.json` file stays unless it did not exist before CAO and is
   empty after removing the key; in that case the undo removes the file. With the
   user's OK, use [the key-only undo](providers.md#claude-settings-undo). It checks
   that the key still has CAO's value, then restores or deletes only that key,
   preserving later edits to other settings. If the key changed, leave the file and ask the user. A
   later CAO Claude launch with `--dangerously-skip-permissions` sets the key again.

5. **Uninstall CAO** (only if the user wants CAO gone):

   ```bash
   uv tool uninstall cli-agent-orchestrator
   ```

   This removes the installed commands and leaves CAO's home folder
   (`~/.aws/cli-agent-orchestrator/`, with its database, logs, memory and installed profile),
   the Kiro agent file `~/.kiro/agents/code_supervisor.json` if Kiro was installed, and
   the shared tmux server CAO may have started (with `exit-empty off` and an increased
   `history-limit`). With the user's OK and after checking for other CAO sessions or tmux
   users, the user decides whether to delete these files or run `tmux kill-server`; never
   kill a shared tmux server on their behalf.

These are **the user's** steps: removing uv, Python or tmux if step 2 installed them, undoing
`uv tool update-shell`'s rc-file lines, and logging out of the provider.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `cao-server refused the launch (400): Kiro engine 'v2' cannot start because 'kiro-cli' was not found` | No `--provider`, so the default `kiro_cli` was used | Pass `--provider` (step 9) |
| `(500): Failed to create session: Claude Code initialization timed out after 60s` after about two minutes | `claude` isn't on the server's `PATH`, or Claude Code is waiting at a first-run screen | Step 7's `/health` check; the provider guide's first run |
| `Proceed? [Y/n]: Error:` and exit 1 | The launch confirm ran without a terminal to answer it | Expected in step 9's preview; pass `--auto-approve` only after the user's OK |
| Status `waiting_user_answer` right after launch | A sign-in or first-run screen in the pane | Step 10: the user attaches and completes it |
| `Failed to connect to cao-server` | The server isn't running, or runs on another port | Step 6; set `CAO_API_PORT` in this shell too if the user picked a port |
| `check the CLI and uv tool paths: stop and ask` or two different `cao` paths | The CLI or uv tool path failed a check, or another install comes first | Step 4 |
| An agent can't see an exported key, or sees an unexpected one | CAO forwards a filtered slice, but the shared tmux global environment and pane shell can add keys | Check both names-only lists in step 10; use the CLI's own login rather than exported keys |
| Server stops while agents remain active | tmux sessions outlive `cao-server` | Restart only with the user's OK; stop agents with `cao shutdown --session …` before stopping the server |

## FAQ

**Can the agent do the whole thing?** Everything except the provider login, any `sudo`, the
server and pane comparison in step 7, the attach and the OKs.

**What leaves this machine?** The installs download packages from PyPI (and from GitHub for
the `@main` source). The smoke test sends one prompt to your provider. CAO itself listens on
`127.0.0.1` only.

**Why `--headless` and a session name?** So an agent can launch without a terminal of its
own, and every later command names the same session. The user attaches in step 10.

## Report to the user

When done, tell the user in plain words: which CAO version and source were installed, the
provider used, every check that passed, every user step they did, how the server is running
(closing its terminal stops CAO, not agents' tmux sessions), and how to stop it and
undo. Remind them to pass `--provider` to make the intended provider explicit.
