---
feature: kiro-v3
title: Set up the Kiro CLI v3 engine
applies_to: cao install and launch --engine v3, cao profile list, cao config get and set, GET /health, GET /terminals/{id}
user_steps: [2, 4, 6]
consent_before: [4, 5, 6, 7]
touches: [settings.json and backup for the operator checklist, CAO profile and context, Kiro agent file, CAO session]
undo: false
---

# Set up the Kiro CLI v3 engine

Ask your agent to “set up a Kiro v3 preview session with a restricted reviewer.”

**What usually lies**

- Install can succeed without running Kiro CLI. Launch can still refuse an
  unlisted or pending version.
- A hand edit or Kiro's upgrader can change the installed agent file. If Kiro
  skips an incompatible file, its `Default` agent has read, write, shell and
  web tools. CAO checks the installed file and then the running agent before
  sending any task.
- A clean launch folder can inherit configuration from a parent's `.kiro/`.
- Slow MCP servers can outlast `provider_init_timeout`. On a loaded machine
  with that setting above about 90 seconds, the client can report a failure
  while the server goes on to start the agent.

## Before you start

- **“Status: preview, pending the operator checklist.”** Use v2 for real work.
  Read [Kiro v3 (preview)](../kiro-cli.md#kiro-v3-preview) before approving a
  preview launch.
- On Linux or macOS, use a local CAO server under the same user, a supported
  terminal backend, and a user-chosen project without sensitive files. Have
  Kiro CLI installed and available to both the shell and the server. See
  [Install CAO](install.md) and [Kiro provider setup](providers.md#kiro-cli-v2-kiro_cli)
  for prerequisites and user sign-in. Use the v3 commands on this page for
  install and launch.

### Rules for the agent

1. Stop at the first failed check and report the exact refusal. Use its fix
   with the user's OK before any write or restart.
2. Get the user's OK before backing up or changing settings in step 4,
   backing up and installing the profile in step 5, starting the signed-in
   smoke in step 6, or undoing anything in step 7.
3. Hand the server executable comparison, operator opt-in, sign-in,
   confirmation prompts, live launch and smoke prompt to the user. Wait for
   their result.
4. Report variable names only. Keep backups, profile contents, logs and pane
   captures local. Ask one question at a time and use exact profile and
   session names.

## The steps at a glance

1. Identify the server and its CLI.
2. Probe the commands and Kiro CLI version.
3. Check the shell, server and workspace.
4. The operator opts in if the version is listed and pending.
5. Install and check the restricted profile.
6. The user launches and verifies the running agent.
7. Undo.

## 1. Identify the server and its CLI

Follow [Find the server's Python](snippets.md#find-the-servers-python) and keep
`CAO_PY` for the later checks. Have the operator confirm that the server and
this shell use the same CAO home, Kiro home and profile paths. If the server is
stopped, have the operator start it as described in the
[shared startup procedure](snippets.md#restart-the-server-and-wait-for-health),
then repeat the interpreter check. Run the same health request whether the
server was already running or just started:

```bash
(
  health="$(curl -fsS --max-time 5 "http://127.0.0.1:${CAO_API_PORT:-9889}/health")" || exit 1
  printf '%s\n' "$health" |
    python3 -c 'import json, sys; sys.exit(json.load(sys.stdin).get("status") != "ok")' || exit 1
  printf '%s\n' '{"status":"ok"}'
)
```

**What you should see** is the same resolved `cao` path twice in the shared
check and `{"status":"ok"}` from the health command. Stop if the request fails
or the target paths are unconfirmed.

## 2. Probe the commands and version

In the intended launch directory, run:

```bash
cao install --help
cao launch --help
cao config get --help
cao config set --help
cao profile list --help
cao session list --help
cao session status --help
cao session send --help
cao shutdown --help
kiro-cli --version
kiro-cli chat --help </dev/null
```

> **User step.** Run this comparison locally from the install shell, from the
> environment used to start `cao-server`, and from the shell used for new
> agent panes. Use the server's configured launch environment if it starts
> through a service manager. Report whether the results agree, or share only
> the resolved executable paths and versions so the agent can compare them.
>
> ```bash
> (
>   kiro_executable="$(command -v kiro-cli)" || exit 1
>   test -x "$kiro_executable" && printf '%s\n' "$kiro_executable" && "$kiro_executable" --version
> )
> ```

Compare the agreed version with the
[supported kiro-cli versions](../kiro-cli.md#supported-kiro-cli-versions).
Proceed for a measured row. For a listed pending row, collect the read-only
checks in step 3 and hand off step 4 before installing. For an unlisted or
unreadable version, stop. Use a listed measured build or v2. The pending
opt-in does not admit an unlisted version for an installed-agent launch.
[Kiro CLI observed admission](../kiro-cli.md#observed-admission-operator-only)
applies only to ephemeral helpers.

**What you should see** is exit 0 for the help commands, `--engine [v2|v3|kas]`
for install and launch, `--json` for session list and status, `--timeout`
for send, and `--session` for shutdown. The Kiro version line has the form
`kiro-cli <version>`. Chat help advertises `v3` for `--agent-engine` and
lists `--trust-all-tools` and `--trust-workspace`. The operator's command
prints the executable path and `kiro-cli <version>` on separate lines. Stop
if the path or version differs, or if any probe fails.

## 3. Check directory overrides and the workspace

Run the names-only check in the install shell. Have the operator also check
the startup environment of `cao-server` and any environment that would reach
the launch. For tmux, use the names-only procedure in [the install guide](install.md#10-attach-and-check-what-reached-the-pane).
Do not inspect the running server's process environment. Ask the operator to
unset either name wherever it appears, then recheck. If the operator must
restart CAO, follow [the shared restart procedure](snippets.md#restart-the-server-and-wait-for-health)
and present the exact stop and start actions when asking for the operator's OK.

```bash
(
  overrides="$(awk 'BEGIN { for (key in ENVIRON) if (key == "KIRO_HOME" || key == "CAO_AGENTS_DIR") print key }' | sort)"
  if [ -n "$overrides" ]; then
    printf '%s\n' "$overrides"
    exit 1
  fi
  printf '%s\n' 'KIRO_HOME and CAO_AGENTS_DIR are unset'
)
```

From the project directory, run CAO's read-only workspace check with the
interpreter from step 1. It walks the physical directory and every ancestor,
skipping the user's own home directory. It allows the content directories
`steering/`, `specs/`, `skills/` and the file `AGENTS.md`. It refuses
workspace configuration, unknown entries and symlinks, including symlinks
inside those content directories.

```bash
"$CAO_PY" - <<'PY'
from pathlib import Path

from cli_agent_orchestrator.providers.kiro_workspace import check_kiro_workspace

check_kiro_workspace(str(Path.cwd()))
print("Kiro v3 workspace check passed")
PY
```

**What you should see** is `KIRO_HOME and CAO_AGENTS_DIR are unset` and
`Kiro v3 workspace check passed`. If the first command prints either
variable name, stop. If the second check refuses, use the reported path to
find an unaffected worktree or have the user move the conflicting
configuration aside and record its original location. Recheck from the
actual directory you will launch in.

## 4. Let the operator opt in for a listed pending version

Skip this step for a measured version. For a listed pending version, stop
unless the operator is running the
[live checklist](../kiro-cli.md#pending-versions-operator-only). With their
OK, first follow [Back up settings.json](snippets.md#back-up-settingsjson).
Save the printed backup or absence marker path for step 7 and retain that
file until the operator decides whether to roll back.

> **User step.** From the same CAO home as the server, the operator runs:
>
> ```bash
> cao config set kiro.v3_allow_unverified_versions true
> cao config get kiro.v3_allow_unverified_versions
> ```

**What you should see** is `true` from each command. Only JSON `true` enables
this setting. There is no dedicated server settings API for this key. The
server reads it on admission, and step 6 checks the live `launch_notes`
warning. Stop until the operator confirms the write.

In the offline rehearsal, Kiro CLI 3.9.0 stopped at strict version admission
and a 3.1.0 stand-in exercised the opt-in through preflight, with the real
3.1.0 binary and signed-in launch still pending.

## 5. Install and check the restricted profile

Before backing up or installing, use the `SOURCE` CAO lists for `reviewer` as
a discovery hint:

```bash
cao profile list | awk '$1 == "reviewer" { print $1, $2 }'
```

- `reviewer built-in` uses the name install. For `reviewer local`, use the
  name install only if `agent-store/reviewer.md` in the CAO home from step 1
  is a regular file without a symlink. An empty `agent-store/reviewer/`
  directory can also produce `reviewer local`. If the flat file is missing
  or fails that check, have the operator independently confirm the intended
  `reviewer.md` and use the explicit file import below.
- `reviewer custom` means a profile from an extra directory. Use
  `cao config get agents.extra_dirs` locally to find the configured directories.
  For an extra or provider directory, use the explicit file import below.
  That import creates the agent-store copy the hash check needs.

Have the operator verify the source and its restricted grant. For a file
import, verify the file is named `reviewer.md` and declares `name: reviewer`.
If the source or exact file is unclear, stop before backing up or installing.
Use only the backup and hash blocks from the
[provider backup and post-install hash checks](providers.md#5-launch-under-cao)
with `PROVIDER=kiro_cli` and `reviewer` in place of `code_supervisor`.
Use that procedure with the default agent-context location. If the operator
configured a different location, stop until they identify the actual files
to back up and hash. Keep the hashes for Undo.

```bash
cao install reviewer --provider kiro_cli --engine v3
```

For the explicit file import, use the reviewed absolute path:

```bash
cao install '/absolute/path/to/reviewer.md' --provider kiro_cli --engine v3
```

After the chosen install succeeds, check the generated file:

```bash
"$CAO_PY" - "$HOME/.kiro/agents/reviewer.json" <<'PY'
import json
import sys
from pathlib import Path

agent = json.loads(Path(sys.argv[1]).read_text())
permissions = agent.get("permissions") if isinstance(agent, dict) else None
if (
    not isinstance(agent, dict)
    or agent.get("name") != "reviewer"
    or not isinstance(agent.get("allowedTools"), list)
    or "*" in agent["allowedTools"]
    or not isinstance(agent.get("excludedTools"), list)
    or not isinstance(permissions, dict)
    or not isinstance(permissions.get("rules"), list)
    or "kiroUpgrade" in agent
):
    raise SystemExit("Kiro v3 reviewer file check failed")
print("Kiro v3 reviewer file check passed")
PY
```

**What you should see** is `✓ Agent 'reviewer' installed successfully`,
`✓ Context file: <path>`, `✓ kiro_cli agent: <home>/.kiro/agents/reviewer.json`
and `Kiro v3 reviewer file check passed`. The file import also prints
`✓ Copied agent from file to local store`. Complete the provider guide's
post-install hash check now and confirm `HASHES_OK=1` for all three files.
Install validates against CAO's pinned schemas.
The server still has to admit the installed binary and attest the pane.

## 6. The user launches and verifies the running agent

Check `cao session list --json` for an unused session name. The commands use
`kiro-v3-setup` and its stored name `cao-kiro-v3-setup`. If it already
exists, have the user pick another name and use it throughout. Do not retry
a timed-out launch until the session list and server log show what happened.

> **User step.** If you need to sign in, run `kiro-cli login` in your own
> terminal and finish the prompts there.
> From the checked project, run the launch, read the policy and answer
> `Proceed?` yourself. The smoke prompt goes to Kiro and may incur usage.
>
> ```bash
> cao launch --agents reviewer --provider kiro_cli --engine v3 --headless --session-name kiro-v3-setup
> cao session send cao-kiro-v3-setup 'Reply with exactly Kiro v3 smoke OK. Use no tools and write no files.' --timeout 300
> cao session status cao-kiro-v3-setup --json
> ```
>
> Run the last two commands only after the launch succeeds. If a refusal
> appears, stop and bring the exact message back to the agent.

**What you should see** is `Session created: cao-kiro-v3-setup`,
`Terminal created: reviewer-<id>`, and the one-line reply `Kiro v3 smoke OK`.
The status JSON should show `conductor.agent_profile` as `reviewer`,
`conductor.provider` as `kiro_cli`, and the same reply in
`conductor.last_output`. For a pending build, the CLI should also print:

```text
  WARNING: kiro_v3_unverified_version_admitted: kiro-cli <version> is pending operator verification; this v3 launch was admitted only by the operator opt-in kiro.v3_allow_unverified_versions.
```

After the user confirms, cross-check the terminal record with the ID from
`conductor.id`:

```bash
"$CAO_PY" - '<conductor.id>' <<'PY'
import sys

from cli_agent_orchestrator.constants import API_BASE_URL
from cli_agent_orchestrator.utils import api_http

response = api_http.get(f"{API_BASE_URL}/terminals/{sys.argv[1]}", timeout=5)
response.raise_for_status()
terminal = response.json()
if terminal.get("engine") != "v3" or terminal.get("identity_verified") is not True:
    raise SystemExit("CAO did not record a verified v3 agent")
print("engine=v3 identity_verified=true")
PY
```

**What you should see** is `engine=v3 identity_verified=true`. The recorded
engine, verified identity and smoke reply must all agree.

## 7. Undo

With the user's OK, stop only the session you created and check the list.

```bash
cao shutdown --session cao-kiro-v3-setup
cao session list --json
```

Use the [hash-guarded profile undo](providers.md#7-undo) with the same
`reviewer` and `kiro_cli` substitutions from step 5. It restores prior files
or removes files that were absent before setup. Stop if a hash differs.
A repair or reinstall can change these hashes. Keep the original backups
and have the operator review any changed files before undoing them.
If step 4 changed settings, get the user's approval for the stop and start actions in
the [shared restart plan](snippets.md#restart-the-server-and-wait-for-health)
before stopping the server, then follow [settings Undo](snippets.md#back-up-settingsjson)
with the path saved in step 4. If other settings changed since the backup,
have the operator restore only the pending-version key to its prior state.
If the user moved workspace configuration in step 3, have them return it
to its recorded path after stopping the preview session.

**What you should see** is `✓ Shutdown session 'cao-kiro-v3-setup'` and no
session of that name in the list. The profile undo prints
`guarded undo complete; backup copies deleted`. After settings Undo,
`cao config get kiro.v3_allow_unverified_versions` must
return the original value (`null` if the key was absent). The user owns
Kiro sign-out. Undo cannot recall the prompt sent to Kiro.

## Symptom → fix

The [provider refusal table](../kiro-cli.md#when-a-v3-launch-is-refused)
has 16 rows covering 15 distinct rules. The last two cases share
`kiro_v3_mcp_not_ready`. The text below shows the server detail (or a
representative detail where the rule has variants). The CLI adds
`Error: cao-server refused the launch (400):` for an HTTP 400.
Angle brackets stand for the values printed by CAO.

| Rule | Server detail after the rule and colon | Fix |
| --- | --- | --- |
| `kiro_v3_unsupported_version` | `Kiro engine 'v3' is not supported on kiro-cli <version>. CAO supports v3 only on kiro-cli 2.35.1, 2.36.0, 2.37.0, 2.37.1, 3.0.0, 3.1.0, each with a pinned engine schema. Retry with engine 'v2', or use a supported kiro-cli version.` | Use a measured listed version or v2 (step 2). |
| `kiro_v3_unverified_version` | `kiro-cli <version>'s v3 engine schema was derived statically and is pending operator verification, so CAO does not launch v3 on it. Retry with engine 'v2'.` | Use v2, or hand step 4 to the operator for the checklist. |
| `kiro_v3_unrestricted` | `an unrestricted ('*') launch is not supported on Kiro engine 'v3'; restrict the agent's allowedTools, or retry with engine 'v2'.` | Review and narrow the grant, then reinstall (step 5). |
| `kiro_v3_home_unsupported` | `KIRO_HOME is set to a directory other than ~/.kiro for this launch (the server log names it); Kiro engine 'v3' runs only with the default Kiro home in this release. Unset it, or retry with engine 'v2'.` | Clear the override in the server and launch environments (step 3). |
| `kiro_v3_agents_dir_unsupported` | ``CAO_AGENTS_DIR makes `cao install` write Kiro agent files to a directory other than ~/.kiro/agents (the server log names it), but Kiro engine 'v3' loads agents only from ~/.kiro/agents, so the file CAO checks would not be the one Kiro runs. Unset CAO_AGENTS_DIR for cao-server and `cao install`, reinstall the agent with --engine v3, or retry with engine 'v2'.`` | Clear the override in both places (step 3), then reinstall (step 5). |
| `kiro_v3_not_installed` | ``no Kiro v3 agent file for '<name>' in the directory `cao install` writes (the server log names it). Install it for v3: `cao install <name> --provider kiro_cli --engine v3`.`` | Install the exact requested profile (step 5). |
| `kiro_v3_agent_unreadable` | ``the Kiro v3 agent file for '<name>' in the directory `cao install` writes could not be read (<exception type>; the server log names the path). Remove whatever is there, then install it for v3: `cao install <name> --provider kiro_cli --engine v3`.`` | Inspect the named filesystem entry, have the user move it aside, then reinstall (step 5). |
| `kiro_v3_bad_effort` | `kiroConfig.effort must be a lowercase level such as low, medium or high. Fix the profile's kiroConfig.effort, or retry with engine 'v2'.` | Use a plain level accepted by the model, or omit effort. |
| `kiro_v3_bad_cwd` | `a Kiro v3 launch needs a working directory to check.` or `the pane's working directory could not be read for the re-check` | Launch from an existing project directory the server and its pane can read (step 3). |
| `kiro_v3_invalid:<check>` | ``the Kiro v3 agent file for '<name>' failed validation (<findings>). Reinstall it: `cao install <name> --provider kiro_cli --engine v3`.`` It may append `Kiro's upgrader left <backup names> beside it (the server log names the directory).` | Keep any upgrader backup, confirm the intended grant and reinstall (step 5). |
| `kiro_v3_workspace_config:<entry>` | For `agents`: `a .kiro/ in the launch directory or one of its parents holds Kiro workspace configuration (agents), which Kiro v3 would load once the workspace is trusted (the server log names the path). Remove it, launch from a worktree without it, or retry with engine 'v2'.` Unknown entries use `an entry CAO does not know` in place of `Kiro workspace configuration`. | Use the server log to identify the ancestor and repeat step 3. |
| `kiro_v3_trust_dialog` | `kiro-cli showed the workspace-trust dialog although CAO passed --trust-workspace, so the flag was not honoured. CAO does not answer it; no task was sent.` If declined: `kiro-cli showed the workspace-trust dialog although CAO passed --trust-workspace, and it was declined, so Kiro exited. CAO never answers that dialog; no task was sent.` | Stop and report the dialog with the Kiro version and checked directory. |
| `kiro_v3_startup_dialog` | `kiro-cli showed a startup dialog CAO does not answer on v3; it was not answered and no task was sent.` Also `kiro-cli is waiting for an answer at startup on a screen CAO does not recognize for v3; it was not answered and no task was sent.` | Have the user inspect the prompt and report it if it persists. |
| `kiro_startup_fullscreen_dialog` | `kiro-cli showed the 'Fullscreen is here' picker at startup; it was not answered and no task was sent. Run 'kiro-cli settings chat.startFullscreen false' and relaunch.` | Run `kiro-cli settings chat.startFullscreen false` in the Kiro home the terminal uses, then relaunch. |
| `kiro_v3_tools_mismatch` | For example, `no complete /tools panel on screen` or `the installed grant now exceeds this launch's: <tools>`. | Reinstall if the grant changed. For pane layout and scrolling, follow [the /tools checks](../kiro-cli.md#how-cao-reads-a-long-tool-list). |
| `kiro_v3_mcp_not_ready` | For example, `MCP servers still loading after 61.5 s (13 opens of /mcp): ['cao-mcp-server']`. An ungranted server in the agent file produces `the installed file configures ungranted servers <servers>`. | For an ungranted server, review the grant and reinstall (step 5). For slow startup, check the MCP server with [the MCP timeout procedure](../kiro-cli.md#how-long-cao-waits-for-mcp-servers). If the client reports `Failed to connect to cao-server:` during a slow launch, check the named session and server log before retrying. Match the client and server `provider_init_timeout` using the server's `/health` field and the client's `cao config get server.provider_init_timeout`. |

## FAQ

**Can the agent do the whole thing?** The user owns the checklist opt-in,
sign-in, live launch, smoke prompt and approvals in the numbered steps.

**What leaves this machine?** The user sends the smoke prompt to the
configured Kiro service. Use a project approved for that service and keep
profile files, settings and logs local.

## Report to the user

Report the CAO and Kiro versions, the matching version row, checks and
refusals, and whether the user enabled the checklist setting. Include the
session name and verified terminal ID or the pending user step, and point to
Undo.
