---
feature: providers
title: Set up a provider for CAO
applies_to: GET /health "components"."claude"; cao install --provider; cao launch --provider; cao session list --json; tmux list-panes; provider CLIs claude, codex, kiro-cli, hermes, kimi, opencode, copilot, cursor-agent (or its agent alias), agy, qwen, mcode, omp and grok
user_steps: [2, 3, 4, 5, 6]
consent_before: [1, 3, 4, 5, 6, 7]
touches: [provider CLI install, provider login files, CAO home, ~/.kiro/agents, ~/.claude/settings.json, Hermes profile config, Kimi workspace trust, server launcher, ~/.aws/opencode, Copilot agent file, Antigravity MCP config, MiniMax auth copies, Grok auth link]
undo: true
---

# Set up a provider for CAO: a runbook an agent can follow

Hermes, Kimi Code and OpenCode (the second wave) and Copilot, Cursor, Antigravity, Qwen,
MiniMax, OMP and Grok (the third wave) use this standalone guide with a running CAO until
[Install CAO and launch a first supervisor](install.md) supports them.

**Why a runbook.** Sign-in prompts can block launch. The server and pane can pick different
executables, and a pane can reach idle without MCP tools. A shared tmux server can pass exported keys.

Check for [missing Hermes MCP](#hermes-hermes), [unusable Kimi trust](#kimi-code-kimi_cli)
and [OpenCode project overrides](#opencode-opencode_cli) before launching.

The steps are the same for every provider. The provider sections below give each step's
exact commands. Read your section before starting: [Claude Code](#claude-code-claude_code),
[Codex](#codex-codex), [Kiro CLI v2](#kiro-cli-v2-kiro_cli), [Hermes](#hermes-hermes),
[Kimi Code](#kimi-code-kimi_cli), [OpenCode](#opencode-opencode_cli), [Copilot](#copilot-copilot_cli),
[Cursor](#cursor-cursor_cli), [Antigravity](#antigravity-antigravity_cli), [Qwen](#qwen-code-qwen_cli),
[MiniMax](#minimax-code-mcode), [OMP](#oh-my-pi-omp) or [Grok](#grok-build-grok_cli).
Provider pages are also linked from the
[README](../../README.md#prerequisites).

## Before you start

- **The login is the user's.** It opens a browser or asks for a code or a key, so the agent
  hands it over and waits (step 2).
- **Prerequisites:** `python3` on `PATH`, a CAO install that passes [install.md](install.md) step 4 and an
  account for the provider. A running server that answers `/health` as in
  [install step 6](install.md#6-start-cao-server-and-check-health) is needed only from
  step 4 onward. If the prerequisites for the step you are on are missing, stop and ask.
  If you came from install step 5, do steps 1 to 3 now, then return to install step 6
  before doing step 4 here.
- **macOS or Linux.** On anything else, stop and ask.

### Rules for the agent

The operator is the person responsible for the server and its launch environment. The user is the person the agent works for. They may be the same person.

1. **Stop at the first failed check** and report it. Don't guess past a refusal.
2. **Ask for the user's explicit OK before** installing a CLI (step 1), a workspace-trust choice
   (step 3), creating or removing the check session or restarting the server (step 4), copies,
   writes and launch (step 5), sending a paid model prompt (step 6), and
   every undo (step 7).
3. **Logins, keys and consent are the user's.** Never type at their prompts or handle a
   token. Hand them the exact command (steps 2 and 3). The signed-in round trip is theirs (step 6).
4. **Never print secrets.** No bare `env` or `printenv`, no echoed values, no `cat` of a key
   file or of a provider's login file, no `cao env list`. Report variable names only.
5. **Use exact names** from this page or from the user, never a short name you heard. The
   provider ids are shown next to the provider names below.
6. **Ask one question at a time**, and don't ask again for something you already have.

> **User step.** Marks a step you hand to the user. Wait for them to say it's done.

**Check before use** marks vendor details to verify against current vendor docs and the installed build.
For Copilot through Grok below, it covers installation, sign-in, onboarding, account model discovery and help/version probes.

## The steps at a glance

1. Install the CLI.
2. Log in, outside CAO (the user's step).
3. The first run, in a normal terminal (the user's step).
4. Check the server and the pane find the same CLI (the operator's step).
5. Launch under CAO.
6. Confirm CAO's MCP tools show up.
7. Undo, if needed.

## 1. Install the CLI

With the user's OK, install the CLI the provider section names. Then probe it: the version,
and the flags CAO passes when it starts the CLI. The version alone can't tell you which
flags a build has.

**What you should see:** the provider section's version line, and every flag it lists.
A missing flag means this build of the CLI is too old or too new for this CAO: report it
and stop.

## 2. Log in, outside CAO

Log in in a normal terminal, never inside a CAO pane. Inside CAO, a sign-in screen just sits
in the pane, and anyone who can attach to that pane (the web UI included) can see it.

> **User step.** Give the user the login command from the provider section, to run in their
> own terminal. Wait for them to say it's done.

Prefer the CLI's own login over an exported key. The login is stored in a file under your
home folder, which the pane reads like any other process. CAO filters its explicit
forwarding, but the default tmux server's global environment is also inherited by panes;
an exported key present when tmux started can reach an agent. Before launch, if a tmux
server is running, check its global names only with
`tmux show-environment -g | grep -v '^-' | cut -d= -f1`. If no tmux server is running,
that command fails; the first launch inherits the server shell's environment instead.
If you started the server from this shell, run
`awk 'BEGIN { for (key in ENVIRON) print key }' | sort` in that shell;
if the user started it, ask them to check that shell's exported variable names. Have the
user address any private keys before launch. [Install step 10](install.md#10-attach-and-check-what-reached-the-pane)
checks the pane **after** launch, when exposure would already have happened.
Names starting `CLAUDE` or `CODEX_` (except the six Claude auth flags) are refused with
`cao launch --env`. Shell and interpreter startup variables are refused too; see
[the full rules](../tmux.md#forwarding-env-vars-to-spawned-agents).

**What you may check yourself:** the provider section's status command, where offered.
Otherwise ask the user to confirm sign-in. The agent never reads, writes or prints login material.

## 3. The first run, in a normal terminal

Every CLI asks questions the first time it runs: a theme, a trust prompt for the folder, an
offer to switch to something new. CAO answers the few it knows; any other one blocks the
pane until the launch times out.

> **User step.** In the project folder the agents will work in, the user runs the CLI once
> (the command is in the provider section), answers its first-run questions, sends one short
> prompt, sees a reply, and exits.

**What you should see:** the user reports a reply. Then the account works from that folder,
and nothing is left to answer the first time.

## 4. Check the server and the pane find the same CLI

For a tmux-only section, require the running server's `GET /health` to report `terminal_backend` exactly `tmux`, and stop
and ask on any other value or unverified response (see the
[approved restart procedure](snippets.md#restart-the-server-and-wait-for-health)).

> **User step.** In every launch mode, the operator runs the pane block in item 2 in the
> representative pane and does the comparison in item 3, and all results stay local.
> Who runs the server lookup (item 1)
> and creates the check session (item 2) depends on how the server starts:
>
> - **For install option A (the operator):** in the server's terminal, before starting `cao-server`,
>   the operator does the lookup and runs
>   `tmux new-session -d -s <name> -c <working-directory> -e "PATH=$PATH"`.
>   The operator then attaches with `tmux attach -t =<name>`.
> - **For install option B (the agent, after the operator's OK):** the agent runs the lookup in its
>   server launch shell and gives the operator only the resolved executable path. It shows this
>   command as written and runs it silently from its server launch shell:
>   `tmux new-session -d -s <name> -c <working-directory> -e "PATH=$PATH"`.
>   The operator then attaches with `tmux attach -t =<name>`.
> - **For a server that option A or B didn't start (one already running, or a service):** the
>   operator does the lookup in the server's launch environment. Then, with approval, the operator runs
>   `tmux new-session -s <name> -c <working-directory> -e "PATH=$PATH"`
>   from the server's launch environment and account.
>
> Both commands pass `PATH` without displaying its value.
>
> 1. In the server's launch environment and working directory, run `hash -r`, then
>    `command -v <cli>`. It must print an absolute path, one that starts with `/`.
>    `command -v` and this rule are POSIX, so the lookup works in Bash and zsh. In both, a function
>    prints its name and an alias prints its definition (Bash manual, `command`; zsh manual,
>    Shell Builtin Commands, `whence`).
> 2. Use a fresh representative pane on the intended tmux server. The `-e` flag needs tmux 3.2 or later.
>    Stop and ask if it is unavailable or the launch environment is unconfirmed.
>    `<working-directory>` is the project folder that `cao launch` will use (its `--working-directory`, or the folder it runs from).
>    CAO starts its panes there (`start_directory` in `TmuxClient.create_session`, `clients/tmux.py`).
>    Run the block below in the representative pane. It checks for an empty effective `default-command` and uses the session's Bash or zsh login shell.
>    Stop and ask if either lookup fails, finds an alias or function, or returns a non-absolute path.
> 3. Compare the two resolved executables locally and report only whether they agree.
> 4. With the user's OK, remove the check session after the comparison or if a check fails.
>    Run `tmux kill-session -t =<name>` on the same tmux server using the exact name you created.

For a service, use its account, environment and working directory for the server
lookup. If a launcher edit is needed, get separate approval, back up its configuration
locally and record how to restore and reapply it. Keep any configuration values local.

```bash
(
CLI='<CLI or profile executable from your section>'
command -v tmux >/dev/null || { echo "tmux is missing: stop and ask" >&2; exit 1; }
if [ -z "${TMUX_PANE:-}" ] ||
   ! default_command="$(tmux show-options -Av -t "$TMUX_PANE" default-command 2>/dev/null)"; then
  echo "run this inside a representative tmux pane: stop and ask" >&2
  exit 1
fi
if [ -n "$default_command" ]; then
  echo "default-command: set; stop and ask" >&2
  exit 1
fi
PANE_SHELL="$(tmux show-options -Av -t "$TMUX_PANE" default-shell 2>/dev/null)" || { echo "could not read the pane default-shell: stop and ask" >&2; exit 1; }
case "$(basename "$PANE_SHELL")" in
  bash|zsh) ;;
  *) echo "pane default-shell must be Bash or zsh: stop and ask" >&2; exit 1 ;;
esac
marker='--cao-path--'
resolved=''
if out="$("$PANE_SHELL" -lic 'printf "%s\n" "$2"; command -v "$1"' _ "$CLI" "$marker")" &&
   [[ "$out" == *"$marker"$'\n'* ]]; then
  resolved="${out#*"$marker"$'\n'}"
  resolved="${resolved%%$'\n'*}"
fi
if [[ "$resolved" != /* ]] || [ ! -f "$resolved" ] || [ ! -x "$resolved" ]; then
  echo "provider CLI must resolve to an absolute executable path: stop and ask" >&2
  exit 1
fi
printf '%s\n' "$resolved"
)
```

**What you should see:** both lookups return absolute paths to the same executable. Run the
provider's version check using the verified path. Stop and ask if either lookup fails,
the paths resolve to different executables, or the pane check reports
`default-command: set`. Keep the launch and pane environment values local.

If the server needs a restart, follow
[Restart the server and wait for `/health`](snippets.md#restart-the-server-and-wait-for-health).
For Claude Code, the server also reports whether it can find the CLI in `/health`.

## 5. Launch under CAO

From [install.md](install.md), use this section's source, backup and hash checks in step 8 and launch in step 9.

> **User step.** Hermes users run the [private MCP configuration](#hermes-hermes) before launch.
> Copilot, Antigravity, MiniMax and Grok users first confirm the provider-specific writes or links in their sections.

Before any write, have the operator confirm the server's effective settings path from its launch environment.
It is `settings.json` under the server's `CAO_HOME_DIR`, which defaults to the launch account's
`~/.aws/cli-agent-orchestrator` if the override is unset or empty.
Run `cao config path` in this shell and stop and ask unless it prints the confirmed path.
The operator must confirm the effective context directory is `<CAO home>/agent-context`, including any `agents.dirs.cao_installed` override, or stop and ask.
The hash and Undo require the flat `<CAO home>/agent-store/code_supervisor.md` after install.

Use the `SOURCE` column of `cao profile list` to pick a route. An empty profile directory inside the store can show as `local`. Stop if the target's stem or profile name differs from `code_supervisor`.

Get the user's OK for any reviewed copy, backups and install before making those writes. For either name route, require `cao config get agents.disabled_dirs` to succeed and exclude `<CAO home>/agent-store` (expand `~` and resolve paths before comparing).

- `local` with a regular, non-symlink flat store file: confirm `name: code_supervisor` with `cao profile show <absolute flat file>` and use `PROFILE_TARGET=code_supervisor`.
- `built-in` with no flat store file (including no dangling symlink): use `PROFILE_TARGET=code_supervisor`. The install creates the file, so the backup records its absence.
- Any other confirmed source or layout: review the intended profile and save a private copy named
  `code_supervisor.md`. Use `cao profile show <absolute reviewed file>` to confirm its name and set `PROFILE_TARGET` to that path.
  With the user's OK, delete only that copy when finished.

Stop and ask if the source or copy is unconfirmed.
Follow the [shared path-kind rule](snippets.md#back-up-settingsjson). In a new private folder the user chooses, back up each target or record its absence, including the Kiro agent file when applicable.
For Claude Code, capture only the key's prior state with [the settings procedure](#claude-settings-undo) before a launch that uses `--dangerously-skip-permissions` or `--permission-mode bypassPermissions`.

If using Kiro, **before the backup block**, check whether `CAO_AGENTS_DIR` or `KIRO_HOME`
is set. The backup, hash and undo below use `~/.kiro/agents`; if either name appears,
stop and ask the user rather than using those paths. This prints names, never values:

```bash
(
SET_KIRO_DIR_NAMES="$(awk 'BEGIN { for (key in ENVIRON) if (key == "CAO_AGENTS_DIR" || key == "KIRO_HOME") print key }')"
if [ -n "$SET_KIRO_DIR_NAMES" ]; then
  printf '%s\n' "$SET_KIRO_DIR_NAMES"
  echo 'Kiro directory override set: stop and ask'
  exit 1
fi
)
```

```bash
CAO_HOME=
SETTINGS="$(cao config path)" && [ -n "$SETTINGS" ] && CAO_HOME="$(dirname "$SETTINGS")"
BACKUP_DIR='<new private backup folder chosen by user>'
PROVIDER='<provider id from your section>'
(
set -e -o pipefail
[ -d "$CAO_HOME" ] && [ ! -L "$CAO_HOME" ] || { echo 'cannot confirm the CAO home: stop and ask'; exit 1; }
PARENT="$(dirname "$BACKUP_DIR")"
[ -d "$PARENT" ] && [ ! -L "$PARENT" ] || { echo 'check the backup parent: stop and ask'; exit 1; }
mkdir -m 700 "$BACKUP_DIR" || { echo 'backup folder exists or cannot be created: stop and ask'; exit 1; }
FILES=(agent-store/code_supervisor.md agent-context/code_supervisor.md)
[ "$PROVIDER" != kiro_cli ] || FILES+=(kiro-code_supervisor.json)
for NAME in "${FILES[@]}"; do
  if [ "$NAME" = kiro-code_supervisor.json ]; then SOURCE="$HOME/.kiro/agents/code_supervisor.json"; else SOURCE="$CAO_HOME/$NAME"; fi
  TARGET="$BACKUP_DIR/${NAME/\//-}"
  PARENT="$(dirname "$SOURCE")"
  for DIR in "$PARENT" "$(dirname "$PARENT")"; do
    { [ ! -e "$DIR" ] && [ ! -L "$DIR" ]; } || { [ -d "$DIR" ] && [ ! -L "$DIR" ]; } || { echo 'check the profile parent: stop and ask'; exit 1; }
  done
  if [ -f "$SOURCE" ] && [ ! -L "$SOURCE" ]; then
    cp -p "$SOURCE" "$TARGET"
    echo "$NAME existed; backup saved (contents not shown)"
  elif [ ! -e "$SOURCE" ] && [ ! -L "$SOURCE" ]; then
    touch "$TARGET.absent"
    echo "$NAME absent; absence recorded"
  else
    echo 'check the profile file: stop and ask'; exit 1
  fi
done
)
```

Choose the provider id and a new folder in an existing parent. Keep profile contents and backups local and private.

With the user's OK, install the profile for this provider and launch it with an explicit
`--provider`:

```bash
cao install "$PROFILE_TARGET" --provider "$PROVIDER"
```

Immediately after install, before another write, record a hash for each file it wrote
(including a newly created file). The hash files must not already exist. Write each
hash to a temporary file so a failed hash cannot leave an empty final hash file:

```bash
HASHES_OK=0
(
set -e -o pipefail
[ -d "$BACKUP_DIR" ] && [ ! -L "$BACKUP_DIR" ] || { echo 'check the backup folder: stop and ask'; exit 1; }
hash_file() {
  local source="$1" target="$2" temporary
  [ -f "$source" ] && [ ! -L "$source" ] || { echo 'check the post-install file: stop and ask'; return 1; }
  [ ! -e "$target" ] && [ ! -L "$target" ] || { echo 'post-install hash exists: stop and ask'; return 1; }
  temporary="$(mktemp "${target}.tmp.XXXXXX")" || { echo 'cannot create temporary hash: stop and ask'; return 1; }
  if ! python3 -c 'import hashlib, sys; from pathlib import Path; print(hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest())' "$source" > "$temporary"; then
    rm -f "$temporary"
    echo 'hash command failed: stop and ask'
    return 1
  fi
  if ! mv "$temporary" "$target"; then
    rm -f "$temporary"
    echo 'cannot save post-install hash: stop and ask'
    return 1
  fi
}
for NAME in agent-store/code_supervisor.md agent-context/code_supervisor.md; do
  LABEL="$(basename "$(dirname "$NAME")")-code_supervisor.md"
  hash_file "$CAO_HOME/$NAME" "$BACKUP_DIR/$LABEL.sha256" || exit 1
done
if [ "$PROVIDER" = kiro_cli ]; then
  hash_file "$HOME/.kiro/agents/code_supervisor.json" "$BACKUP_DIR/kiro-code_supervisor.json.sha256" || exit 1
fi
) && HASHES_OK=1
```

Only in this standalone provider flow, after the hash block succeeded, preview the policy:

```bash
test "$HASHES_OK" = 1 && cao launch --agents code_supervisor --provider "$PROVIDER" --headless --session-name "first-$PROVIDER" </dev/null
```

For the provider ids documented here, the preview stops
at `Proceed? [Y/n]: Error:` after printing the tool policy and creates nothing.
Providers without this confirmation gate, such as `mock_cli`, create a session at once;
do not use the command as a preview.
Show the user the policy. With their OK, run it again with `--auto-approve`, and
read the status:

```bash
cao launch --agents code_supervisor --provider "$PROVIDER" --headless --auto-approve --session-name "first-$PROVIDER"
cao session list --json
```

**What you should see:** `Session created: cao-first-<provider>`, and in the JSON that
session with `"provider"` set to yours and `"status": "idle"` inside its `"conductor"` object.

- `waiting_user_answer`: a prompt is open in the pane, a sign-in or a first-run question.
  Steps 2 and 3 weren't finished. The user attaches (`tmux attach -t cao-first-<provider>`)
  and looks; don't type into it yourself.
- `initialization timed out after 60s`: go back to step 4.

## 6. Confirm CAO's MCP tools show up

`code_supervisor` gets CAO's tools from `cao-mcp-server`. Follow the provider
section's MCP check. For Claude Code and Codex, CAO prefers the script next to
the server's interpreter, then the server's `PATH` (`utils/mcp_resolution.py`,
`resolve_cao_mcp_command`). For Kiro, `cao install` prefers the script on its `PATH`
in the persisted agent file, then the script next to its interpreter.

```bash
SESSION="cao-first-$PROVIDER"     # or cao-first, if you came from install.md
```

First do the provider section's MCP check. Then ask the agent which tools it can use.

Get the user's OK first: this is one prompt to the model.

```bash
cao session send "$SESSION" "Reply with one line: the names of your tools that come from cao-mcp-server, comma-separated." --timeout 300
```

**What you should see:** a reply that names `assign`, `handoff` and `send_message`. If they
are missing, the provider section's MCP check says where it broke.

### Second-wave supervisor round trip

> **User step.** The signed-in round trip is pending for the second- and third-wave providers (every provider
> here except Claude Code, Codex and Kiro CLI v2).
> Confirm the supervisor's provider with `cao session status "$SESSION"` and get approval for model calls and cost.
> Verify the enabled flat profile's provider as in [step 5](#5-launch-under-cao).
> For both workers, verify the live provider and actual pane working directory. Pass the approved directory only if the
> tool offers that input. Stop if either differs or you cannot verify it.
>
> ```bash
> cao session send "$SESSION" "Call assign with agent_profile=code_supervisor. Ask the worker to call send_message with ASSIGN_OK and finish without editing files or delegating. Return the worker ID immediately." --timeout 300
> cao session status "$SESSION" --workers
> ```
>
> Verify the worker and its `ASSIGN_OK` callback. The callback is a message in the
> supervisor's inbox. Set `WORKER_ID` to the worker's ID from `--workers`, then read it:
>
> ```bash
> SUPERVISOR_ID=$(cao session status "$SESSION" --json | python3 -c 'import json, sys; print(json.load(sys.stdin)["conductor"]["id"])')
> curl -sf "http://127.0.0.1:${CAO_API_PORT:-9889}/terminals/$SUPERVISOR_ID/inbox/messages?sender_id=$WORKER_ID&order=desc"
> curl -sf "http://127.0.0.1:${CAO_API_PORT:-9889}/terminals/$WORKER_ID/working-directory"
> ```
>
> Expect an entry whose `"message"` contains `ASSIGN_OK`, and the worker's pane cwd in
> `"working_directory"`. Stop on a refusal, a prompt or no verified callback within 300 seconds.
> Before handoff, open a second shell and set `SESSION` to the same session name. Repeat
> `cao session status "$SESSION" --workers` there while handoff is running and check the live worker's provider. Set
> `WORKER_ID` there to the handoff worker's ID and read its pane cwd with the `working-directory` command above.
>
> ```bash
> cao session send "$SESSION" "Call handoff with agent_profile=code_supervisor, timeout=180. Ask the worker to reply HANDOFF_OK without editing files or delegating. Report the returned result." --timeout 300
> ```
>
> Inspect the actual tool result for `HANDOFF_OK`: the user attaches to the supervisor's
> pane (`tmux attach -t "$SESSION"`) and reads the `handoff` result there without typing.
> No `cao` command shows a handoff's returned result (check before use). CAO removes the handoff worker
> once it answers, unless `terminal.keep_finished.enabled` is on: then it keeps a worker whose handoff succeeded idle until its keep window ends. Treat supervisor stdout alone
> as inconclusive. Stop if the CLI cannot show the result, the tool failed or evidence is missing. Report both markers and
> end through [Undo](#7-undo). A `mock_cli` run checks only CAO orchestration.

## 7. Undo

Each of these stops something or removes files, so get the user's OK.

1. Stop the session: `cao shutdown --session "cao-first-$PROVIDER"`.
   **What you should see:** `✓ Shutdown session 'cao-first-<provider>'`.
2. Get the user's OK to restore saved files and remove newly created files. Run this in
   the same shell with `CAO_HOME`, `BACKUP_DIR` and `PROVIDER` from step 5. It checks every
   post-install hash and saved copy or absence record first. The store backup restores the earlier provider id.
   If a guard fails, leave the files and backup in place and ask the user how to resolve it. Do not reinstall as an Undo step.

```bash
python3 - "$CAO_HOME" "$BACKUP_DIR" "$PROVIDER" <<'PY'
import hashlib
import pathlib
import re
import shutil
import sys

home, backup, provider = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
files = {
    "agent-store-code_supervisor.md": home / "agent-store/code_supervisor.md",
    "agent-context-code_supervisor.md": home / "agent-context/code_supervisor.md",
}
if provider == "kiro_cli":
    files["kiro-code_supervisor.json"] = pathlib.Path.home() / ".kiro/agents/code_supervisor.json"
def regular(path):
    return path.is_file() and not path.is_symlink()
def missing(path):
    return not path.exists() and not path.is_symlink()
def folder(path):
    return path.is_dir() and not path.is_symlink()
if not folder(backup) or not folder(backup.parent):
    raise SystemExit("check the backup folder: stop and ask")
for label, path in files.items():
    saved, absent, digest = (backup / (label + suffix) for suffix in ("", ".absent", ".sha256"))
    if not ((regular(saved) and missing(absent)) or (missing(saved) and regular(absent) and absent.stat().st_size == 0)):
        raise SystemExit(f"need a saved copy or absence record for {label}: stop and ask")
    if not (folder(path.parent) and folder(path.parent.parent) and regular(path) and regular(digest)):
        raise SystemExit("check the post-install file and hash: stop and ask")
    expected = digest.read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise SystemExit("later edits detected: leave files unchanged and ask the user")
for label, path in files.items():
    saved = backup / label
    if saved.is_file():
        shutil.copy2(saved, path)
    else:
        path.unlink()
for label in files:
    for suffix in ("", ".absent", ".sha256"):
        (backup / (label + suffix)).unlink(missing_ok=True)
if not any(backup.iterdir()):
    backup.rmdir()
print("guarded undo complete; backup copies deleted")
PY
```

   If the user chooses to keep the current state, delete only the named backup entries with their OK:

```bash
python3 - "$BACKUP_DIR" <<'PY'
import pathlib
import sys

backup = pathlib.Path(sys.argv[1])
if not all(path.is_dir() and not path.is_symlink() for path in (backup, backup.parent)):
    raise SystemExit("check the backup folder: stop and ask")
for label in ("agent-store-code_supervisor.md", "agent-context-code_supervisor.md",
              "kiro-code_supervisor.json"):
    for suffix in ("", ".absent", ".sha256"):
        (backup / (label + suffix)).unlink(missing_ok=True)
if not any(backup.iterdir()):
    backup.rmdir()
print("private backup copies deleted (contents not shown)")
PY
```

   This also applies to Kiro when called from install step 12; the same undo
   restores or removes the agent-store and agent-context profile files.
3. If Claude Code was launched, use [the key-only undo](#claude-settings-undo),
   not a copy of the entire settings file. Another CAO Claude launch with
   `--dangerously-skip-permissions` sets the key again.

The user handles provider logout and CLI uninstall.

### Claude settings undo

CAO adds `skipDangerousModePermissionPrompt: true` to `~/.claude/settings.json` only
for a launch with `--dangerously-skip-permissions`, and only when the key is missing.
Which launches carry the flag, what CAO never overwrites, and how the file can still end
with `true` that CAO did not write: [Permission Bypass](../claude-code.md#permission-bypass).

Before the first Claude launch that uses the flag or `--permission-mode bypassPermissions`,
with the user's OK, capture only the prior state of `skipDangerousModePermissionPrompt`
into a private file. The record never prints values. A file that isn't valid JSON, or
isn't a JSON object, makes the capture stop: stop and ask the user before launching,
because the launch waits at Claude Code's "Settings Error" dialog until a person
answers it (the options are listed under
[Permission Bypass](../claude-code.md#permission-bypass)). CAO leaves such a file as
it is, so there is nothing to undo. Do not overwrite
an earlier record.
If `~/.claude` does not exist, complete the provider's first run (step 3) before
capturing the key state; if it is still missing, stop and ask rather than creating
the directory just for the record.

```bash
python3 - "$HOME/.claude/settings.json" "$HOME/.claude/settings.json.before-cao-setup" <<'PY'
import json
import os
import pathlib
import sys

settings, record = map(pathlib.Path, sys.argv[1:])


def reject(constant):
    raise SystemExit("settings is not valid JSON: stop and ask")


def big_int(text):
    # Valid JSON, but Python refuses an integer of more than 4300 digits.
    try:
        return int(text)
    except ValueError:
        return float("inf")


data = json.loads(settings.read_text(), parse_constant=reject, parse_int=big_int) if settings.exists() else {}
if not isinstance(data, dict):
    raise SystemExit("settings is not a JSON object: stop and ask")
state = {"file_existed": settings.exists(),
         "present": "skipDangerousModePermissionPrompt" in data,
         "value": data.get("skipDangerousModePermissionPrompt")}
descriptor = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(descriptor, "w") as stream:
    json.dump(state, stream)
print("prior key state saved (value not shown)")
PY
```

At undo, with the user's OK, check that CAO's `true` is still there and change
only that key. If another writer changed the key, stop and ask; other keys may
have changed and are preserved. If the file was originally absent and the
resulting object is empty, remove the file with the user's OK; otherwise keep
its mode and any other keys. The private record is deleted only after success.
A later CAO Claude launch with `--dangerously-skip-permissions` sets the key again. If the user elects to keep the
current key, delete the record with their OK instead using
`python3 -c 'from pathlib import Path; Path.home().joinpath(".claude/settings.json.before-cao-setup").unlink(missing_ok=True)'`.

```bash
python3 - "$HOME/.claude/settings.json" "$HOME/.claude/settings.json.before-cao-setup" <<'PY'
import json
import os
import pathlib
import stat
import sys
import tempfile

settings, record = map(pathlib.Path, sys.argv[1:])


def reject(constant):
    raise SystemExit("settings is not valid JSON: stop and ask")


def big_int(text):
    # Valid JSON, but Python refuses an integer of more than 4300 digits.
    try:
        return int(text)
    except ValueError:
        return float("inf")


state = json.loads(record.read_text())
data = json.loads(settings.read_text(), parse_constant=reject, parse_int=big_int)
key = "skipDangerousModePermissionPrompt"
if not isinstance(data, dict) or data.get(key) is not True:
    raise SystemExit("key changed or settings invalid: leave unchanged and ask")
if state["present"]:
    data[key] = state["value"]
else:
    data.pop(key)
if not state["file_existed"] and not data:
    settings.unlink()
else:
    mode = stat.S_IMODE(settings.stat().st_mode)
    descriptor, temporary = tempfile.mkstemp(dir=settings.parent, prefix=".cao-settings-undo-")
    try:
        with os.fdopen(descriptor, "w") as stream:
            try:
                json.dump(data, stream, indent=2, allow_nan=False)
            except ValueError:
                raise SystemExit(
                    "settings holds a number JSON can't write back: leave unchanged and ask"
                )
        os.chmod(temporary, mode)
        os.replace(temporary, settings)
    finally:
        pathlib.Path(temporary).unlink(missing_ok=True)
record.unlink()
print("key restored; private record deleted (values not shown)")
PY
```

---

## Claude Code (`claude_code`)

From [Claude Code](../claude-code.md) and `providers/claude_code.py`.

**1. Install.** `npm install -g @anthropic-ai/claude-code` (needs Node and npm), or
Anthropic's native installer (**check before use**: Anthropic's setup docs; download the
script and let the user read it, never pipe it into a shell). Probe:

```bash
claude --version              # e.g. "2.1.332 (Claude Code)"
claude --help | grep -o -- '--dangerously-skip-permissions\|--mcp-config\|--strict-mcp-config\|--disallowedTools' | sort -u
```

**What you should see:** a version line, and all four flags. CAO passes
`--dangerously-skip-permissions` (or `--permission-mode` when the profile sets
`permissionMode`), `--mcp-config` with `--strict-mcp-config`, and one `--disallowedTools`
per blocked tool (`_build_claude_command`).

**2. Log in** (user step). In their own terminal:

```bash
claude auth login       # or run `claude` and sign in on its first screen
```

[Claude Code](../claude-code.md) also names `claude setup-token`, which "Set[s] up a
long-lived authentication token (requires Claude subscription)" (its `--help`). That token
is the user's; the agent never sees it. If it ends up in an environment variable, note that
names starting `CLAUDE` don't reach a CAO pane, apart from the six `CLAUDE_CODE_USE_*` and
`CLAUDE_CODE_SKIP_*` flags. Those six, with the `AWS_*` variables, are what Claude Code on
Amazon Bedrock uses, and they do reach it.

**Check** (shows the state, not the token or the account):

```bash
claude auth status --json | python3 -c 'import json, sys; d = json.load(sys.stdin); print("loggedIn:", d.get("loggedIn"), "authMethod:", d.get("authMethod"))'
```

**What you should see:** `loggedIn: True` and an `authMethod` other than `none`.
`loggedIn: False` (and exit status 1 from `claude auth status`) means step 2 isn't done.

**3. First run** (user step): `claude` in the project folder. CAO starts Claude Code with
`--dangerously-skip-permissions`, which skips the folder trust question, and answers the
bypass-permissions and Bedrock model-upgrade dialogs itself (Claude Code page, "How CAO knows
Claude Code has started"). Any other first-run question needs this run.

**4. `PATH`.** After passing step 4's comparison, also check the server's `claude` lookup:

```bash
curl -sf "http://127.0.0.1:${CAO_API_PORT:-9889}/health" | python3 -c 'import json, sys; print("claude:", json.load(sys.stdin)["components"]["claude"])'
```

**What you should see:** `claude: ok`. `claude: unavailable` means a launch would fail after
about two minutes with `Failed to create session: Claude Code initialization timed out after 60s`.

**6. MCP tools, no model call.** CAO writes the MCP configuration for each Claude Code
terminal to a file in CAO's home and deletes it when the terminal goes. Print only the server
names in it:

```bash
TID="$(cao session list --json | python3 -c 'import json, sys; print(next(s["conductor"]["id"] for s in json.load(sys.stdin) if s["session"] == sys.argv[1]))' "$SESSION")"
python3 - "${CAO_HOME_DIR:-$HOME/.aws/cli-agent-orchestrator}/tmp/$TID.mcp.json" <<'EOF'
import json, sys
print(sorted(json.load(open(sys.argv[1]))["mcpServers"]))  # names only; the entries carry env
EOF
```

**What you should see:** a list that includes `'cao-mcp-server'`. In the pane, the user can
also run `/mcp`, which lists `cao-mcp-server` as connected.

**Silent failures.** A newer Claude Code whose spinner CAO doesn't match yet leaves the status
stuck: compare `claude --version` with the Claude Code page's troubleshooting. Claude Code's
own `SendMessage` and similar built-ins are removed from every restricted agent, so an answer
never goes nowhere (Claude Code page, "Tool Restrictions").

**7. Undo.** `cao install` writes no Claude Code file, but a launch with
`--dangerously-skip-permissions` can add a key to `~/.claude/settings.json`, and a launch
that asks for bypass mode can make Claude Code write it when its dialog is accepted. Restore it
as in step 7 above; logging out
(`claude auth logout`) is the user's.

## Codex (`codex`)

From [Codex CLI](../codex-cli.md) and `providers/codex.py`.

**1. Install.** `npm install -g @openai/codex` (needs Node and npm). Probe:

```bash
codex --version               # e.g. "codex-cli 0.155.1"; CAO needs 0.150 or later
codex --help | grep -o -- '--no-alt-screen\|--disable\|--dangerously-bypass-approvals-and-sandbox\|-c, --config' | sort -u
```

**What you should see:** a version of 0.150 or later, and all four flags. CAO passes
`--no-alt-screen`, `--disable shell_snapshot`, `--yolo` (the short form of
`--dangerously-bypass-approvals-and-sandbox`) unless the profile sets `codexProfile`, and one
`-c` override per setting, MCP servers included (Codex CLI page, "Launch Flags" and "MCP
Server Integration"). Before 0.150, Codex lacks the `omit_tools_from` key that keeps CAO's
tools out of its deferred tool search, and a supervisor reports that `cao-mcp-server`
"failed to start".

**2. Log in** (user step). In their own terminal:

```bash
codex login                   # opens a browser
codex login --device-auth     # on a machine without a browser: prints a code to enter elsewhere
```

`--device-auth` is the form [Remote CAO](../remote.md) uses. With an API key instead, the
user runs `codex login --with-api-key`, which reads the key from stdin (its `--help`). An
exported `OPENAI_API_KEY` can reach a CAO pane through the tmux server's global
environment or the pane's shell, even though CAO does not explicitly forward it.
Check the names-only tmux environment as in step 2; prefer the CLI's own login.
`CODEX_*` names are refused by `cao launch --env`.

**Check:**

```bash
codex login status
```

**What you should see:** exit status 0 and a line that isn't `Not logged in`. `Not logged in`
(exit status 1) means step 2 isn't done.

**3. First run** (user step): `codex` in the project folder. Launched under CAO without a
login, Codex leaves its sign-in menu on screen, and CAO can't answer it: the status reads
`waiting_user_answer`. That pane can be attached through the web UI, so do the login here,
not there (Codex CLI page, security note).

**4. `PATH`.** Step 4's check, with `CLI=codex`.

**6. MCP tools, no model call.** CAO passes the MCP server as `-c mcp_servers.cao-mcp-server.*`
overrides on Codex's command line. Find the Codex process under the pane's shell and print
only the matching key names:

```bash
PANE_PID="$(tmux list-panes -t "$SESSION" -F '#{pane_pid}' | head -n 1)"
for pid in $(pgrep -P "$PANE_PID"); do
  ps -o args= -p "$pid" | grep -o 'mcp_servers\.cao-mcp-server\.[a-z_]*' | sort -u
done
```

**What you should see:** lines such as `mcp_servers.cao-mcp-server.command`,
`mcp_servers.cao-mcp-server.omit_tools_from` and `mcp_servers.cao-mcp-server.tool_timeout_sec`.
`grep -o` prints only the key names, not the values on that command line. Nothing printed: the
CLI in the pane isn't the one CAO started (go back to step 4). In the pane, the user can also
run `/mcp` (**check before use**: Codex's slash commands).

**Silent failures.** Model ids depend on the login (Codex CLI page). `--yolo` makes Codex's
own sandbox settings inert; to contain a worker, see that page's `codexProfile` and
`use_worktree` notes.

**7. Undo.** `cao install` writes no Codex file. Logging out (`codex logout`) is the user's.

## Kiro CLI v2 (`kiro_cli`)

From [Kiro CLI](../kiro-cli.md), `providers/kiro_cli.py` and `providers/kiro_capabilities.py`.
This is the v2 engine, CAO's default. The v3 engine is a preview with its own guide,
[Set up the Kiro CLI v3 engine](kiro-v3.md); don't follow Kiro's offer to switch.

**1. Install.** Follow Kiro's instructions (**check before use**:
<https://kiro.dev/docs/getting-started/installation/>). Probe the way CAO does before every
launch, with `kiro-cli --help` and `kiro-cli chat --help` (`kiro_capabilities.py`):

```bash
kiro-cli --version            # e.g. "kiro-cli 3.5.0"
kiro-cli chat --help </dev/null | grep -o -- '--agent-engine\|--trust-all-tools' | sort -u
```

**What you should see:** a version line, `--agent-engine` and `--trust-all-tools`. CAO runs
`kiro-cli chat --agent-engine v2 --trust-all-tools [--model <m>] --agent <name>` (Kiro CLI
page, "Launch Command"). Without `--agent-engine`, CAO refuses the v2 launch.

**2. Log in** (user step). In their own terminal:

```bash
kiro-cli login                # its --help lists --license (free or pro), --identity-provider, --region and --social
```

**Check:**

```bash
kiro-cli whoami
```

**What you should see:** exit status 0 and a line that says the user is logged in. `Not logged in`
(exit status 1) means step 2 isn't done. CAO's own end-to-end tests use the same check
(`test/e2e/conftest.py`).

**3. First run** (user step): `kiro-cli chat` in the project folder.

**4. `PATH`.** Step 4's check, with `CLI=kiro-cli`. Without `kiro-cli` on the server's `PATH`,
the launch is refused at once with
`Kiro engine 'v2' cannot start because 'kiro-cli' was not found. Install Kiro CLI or select another provider.`

**5. The agent file.** Kiro can't launch without an installed agent, so `cao install` writes
one: `✓ kiro_cli agent: ~/.kiro/agents/code_supervisor.json`. Check that `CAO_AGENTS_DIR` and
`KIRO_HOME` are unset (names only), then read the file's MCP entries:

```bash
awk 'BEGIN { for (key in ENVIRON) print key }' | grep -x 'CAO_AGENTS_DIR\|KIRO_HOME' || echo "neither is set"
(
TOOL_BIN="$(uv tool dir --bin)" || exit 1
python3 - "$HOME/.kiro/agents/code_supervisor.json" "$TOOL_BIN/cao-mcp-server" <<'EOF'
import json, sys
from pathlib import Path
spec = json.load(open(sys.argv[1]))
command = Path(spec["mcpServers"]["cao-mcp-server"]["command"]).resolve(strict=True)
installed = Path(sys.argv[2]).resolve(strict=True)
print("servers:", sorted(spec["mcpServers"]))
print("command:", command)
print("install:", installed)
print("tools:", spec["tools"])
EOF
)
```

**What you should see:** `neither is set`; `servers:` includes `cao-mcp-server`; `command:`
and `install:` print the same path (CAO writes the `cao-mcp-server` it finds on the `PATH`
when you run `cao install`); `tools:` includes `@cao-mcp-server`.

- A `command:` from another install: `cao install` ran from a shell whose `PATH` found
  another CAO. Fix the `PATH` ([install.md step 4](install.md#4-check-the-cao-on-your-path-is-the-one-you-installed)),
  then install again.
- A `.kiro/agents/code_supervisor.json` in the project folder wins over the installed one
  (Kiro CLI page, troubleshooting 7). Check with `ls .kiro/agents 2>/dev/null` there, and ask
  the user before launching if it's present.

**6. MCP tools, no model call.** Step 5's agent file is that check. Never add `--legacy-ui`,
in a wrapper script or anywhere else: it selects Kiro's v1 engine, which gives the agent no
MCP tools while the log still says `✓ cao-mcp-server loaded` (Kiro CLI page, troubleshooting 6).

**Silent failures.** CAO refuses a launch where Kiro started another agent
(`agent "<name>" not found, using "kiro_default"`), with `Kiro agent '<name>' was not found`
or `Kiro started agent 'kiro_default' instead of '<name>'`. The fix is
`cao install <name> --provider kiro_cli` (Kiro CLI page, troubleshooting 7). In a workflow
step, Kiro can stop at an interactive prompt ([Workflows](../workflows.md)).

**7. Undo.** Use step 5's pre-install backup and post-install hash in the
[guarded undo](#7-undo). If the hash differs, leave the file untouched and ask the user.
Logging out (`kiro-cli logout`) is the user's.

## Hermes (`hermes`)

See the [Hermes provider page](../hermes.md). `hermesProfile` selects an
executable wrapper. Without it CAO uses `hermes`. CAO launches with
`--yolo` and `--accept-hooks`, so review the selected profile's hooks and
tools before launch consent. CAO has no native Hermes deny list.

**1. Install check.** Use the [vendor instructions](https://github.com/NousResearch/hermes-agent)
(**check before use** for installation, version and help probes). Use the exact wrapper name if selected.

```bash
hermes --version
hermes chat --help
```

**What you should see:** a version and help for `--yolo`, `--accept-hooks`,
`--source` and `--model`. Stop if the chosen command lacks a needed flag.

**2–3. Sign in and first run** (user steps). The user follows the vendor's
model sign-in instructions (**check before use**) and runs `hermes chat`
or the selected wrapper with `chat` in the intended folder. Wait for the
user to confirm a reply and exit. Keep sign-in and profile contents private.

**4. Paths.** Use the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli)
for `hermes` or the wrapper. Have the user confirm the absolute
`cao-mcp-server` path belongs to the running CAO install.

**5. MCP configuration** (before [shared launch](#5-launch-under-cao)).

> **User step.** Confirm the config selected by your Hermes command (**check before use** for the vendor's default path). Your verified path is authoritative. Approve both private copies before running this whole block in your own Bash terminal:
>
> ```bash
> HERMES_CONFIG='<operator-confirmed absolute Hermes config path>'
> [ -f "$HERMES_CONFIG" ] && [ ! -L "$HERMES_CONFIG" ] &&
>   HERMES_EDIT="$(mktemp -d "$HERMES_CONFIG.cao.XXXXXXXX")" &&
>   cp -- "$HERMES_CONFIG" "$HERMES_EDIT/original.yaml" &&
>   cp -- "$HERMES_CONFIG" "$HERMES_EDIT/candidate.yaml"
> ```
>
> On exit 0, edit only the candidate using the [absolute-path MCP example](../hermes.md#mcp-configuration). Keep `CAO_TERMINAL_ID` literal and stop and ask if the entry exists.
> Close the editor, fingerprint the candidate, and review the exact diff in this terminal:
>
> ```bash
> hermes_sha() { python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$1"; }
> HERMES_SHA="$(hermes_sha "$HERMES_EDIT/candidate.yaml")" &&
>   diff -U0 "$HERMES_EDIT/original.yaml" "$HERMES_EDIT/candidate.yaml"
> ```
>
> Expect exit 1 and only the MCP edit. Keep the diff, fingerprint and contents in your terminal. Approve the active write separately, then run:
>
> ```bash
> [ -n "${HERMES_SHA:-}" ] && [ ! -L "$HERMES_CONFIG" ] &&
>   cmp -s "$HERMES_CONFIG" "$HERMES_EDIT/original.yaml" &&
>   python3 - "$HERMES_EDIT/candidate.yaml" "$HERMES_CONFIG" "$HERMES_SHA" <<'PY'
> import hashlib, sys
> from pathlib import Path
> candidate, config, approved = sys.argv[1:]
> data = Path(candidate).read_bytes()
> if hashlib.sha256(data).hexdigest() != approved:
>     raise SystemExit("Hermes candidate changed: stop and ask")
> Path(config).write_bytes(data)
> if Path(config).read_bytes() != data:
>     raise SystemExit("Hermes active config differs: stop and ask")
> PY
> ```
> Stop and ask again on failure. Keep the reviewed fingerprint through Undo.

Set `PROVIDER=hermes` and follow [shared launch](#5-launch-under-cao).

**6. MCP check.** The [shared MCP check](#6-confirm-caos-mcp-tools-show-up) must list `assign`. The user first confirms the selected profile's MCP entry privately. If `assign` is missing, stop and have the user privately recheck the selected profile, executable and terminal binding.

**7. Undo.** Follow [shared Undo](#7-undo). With the user's OK, use the same terminal and fingerprint:
`[ -n "${HERMES_SHA:-}" ] && [ "$(hermes_sha "$HERMES_EDIT/candidate.yaml")" = "$HERMES_SHA" ] && [ ! -L "$HERMES_CONFIG" ] && [ "$(hermes_sha "$HERMES_CONFIG")" = "$HERMES_SHA" ] && cp -- "$HERMES_EDIT/original.yaml" "$HERMES_CONFIG"`.
On failure, preserve the files and ask again. Verify restoration with `cmp -s` against the original and get approval before removing the private copies.

## Kimi Code (`kimi_cli`)

This path is for Kimi Code. See [Kimi CLI](../kimi-cli.md) for the legacy CLI.

**1. Install check.** Follow the vendor method for Kimi Code
(**check before use**) in the [provider prerequisites](../kimi-cli.md#prerequisites).

```bash
kimi --version
kimi --help
```

**What you should see:** a version and help with `--auto`, `--agent-file`
and `--output-format`, without `--mcp-config` or `--mcp-config-file`. CAO selects the
dialect by capabilities. Stop if those flags do not identify Kimi Code.

**2. Sign in** (user step). The user runs `kimi login` in their own
terminal and confirms device-code sign-in without sharing the code.

**3. First run and trust** (user step). Ask the user to choose A or B
explicitly. Trust can start project MCP commands and load project
`AGENTS.md`. Explain this before asking.

- **A. Trust each folder.** Confirm server auto-trust is off. Stop and ask the user to resolve any active or unconfirmed opt-in before proceeding. The user runs `kimi` in the intended directory
  with the same Kimi home the launch pane will see and chooses **Trust
  this folder** or **Trust and continue**. CAO snapshots the decision
  so it applies to that folder. Repeat only for other approved folders.
- **B. Allow server-wide trust.** Stop and ask if there is no already trusted folder for the user's first run. The user runs `kimi` there for the first reply. With their explicit OK, set
  `CAO_KIMI_CODE_TRUST_WORKSPACE=1` in the running server's launcher and follow
  the [approved restart procedure](snippets.md#restart-the-server-and-wait-for-health).
  CAO can then trust any launched folder, including unreviewed folders,
  after matching the dialog to the pane's cwd. New trust stays in that worker's home.

Stop unless the user chooses and receives a first-run reply. Keep B's prior launcher state for Undo.

**4. Paths and home.** Follow the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli)
with `CLI=kimi`. Have the operator verify the pane's `KIMI_CODE_HOME` or
its default `~/.kimi-code` locally. A configured override must be absolute.
Share agreement and variable names only.

See [Per-Worker KIMI_CODE_HOME](../kimi-cli.md#per-worker-kimi_code_home) for copies, links and trust snapshots. The agent never reads Kimi config or credentials.

**5–6. Launch and verify.** Set `PROVIDER=kimi_cli` and follow
[shared launch](#5-launch-under-cao) from the approved workspace. The operator checks logs locally and reports only `kimi_dialect_resolved`, `kimi_runtime_home_built` or `kimi_runtime_home_trust_skip`, the dialect label and whether `cao-mcp-server` is listed. Expect `dialect=code` and a built runtime home.
Stop and ask on a skipped, truncated or `not-a-directory` trust snapshot.
Follow the [shared MCP check](#6-confirm-caos-mcp-tools-show-up) and use the first assigned worker in the [round trip](#second-wave-supervisor-round-trip) to check trust. Verify its callback and directory before handoff. Stop on a trust prompt or refusal.

**7. Undo.** Follow [shared Undo](#7-undo). CAO removes the stopped
worker's runtime home on cleanup. The user reverses the trust granted
in A or restores the prior launcher setting in B using the
[approved restart procedure](snippets.md#restart-the-server-and-wait-for-health). The user handles source-home cleanup.

## OpenCode (`opencode_cli`)

**1. Install check.** Use the [provider prerequisites](../opencode-cli.md#prerequisites)
(**check before use**). Require a full `major.minor.patch` version and probe the interface it selects:

```bash
opencode --version
```

- **1.x:** `opencode --help` must list `--agent` and `--model`. CAO uses
  the full TUI. External-directory or loop prompts can still block it.
- **2.x:** `opencode mini --help` must also list `--standalone`. CAO runs
  Mini in standalone mode so the MCP subprocesses belong to this worker.

Stop on another major, a failed probe or a missing flag. Launch flags
do not widen the installed permissions on either generation.

**2. Credentials** (user step). The user follows
[OpenCode's auth instructions](https://opencode.ai/docs/auth) (**check before use**)
for their model in OpenCode's own configuration. The agent never reads,
writes or prints the personal config or login files.

**3. First run** (user step). Run `opencode` on v1 or
`opencode mini --standalone` on v2 in the user's terminal in the intended
folder. Wait for a reply and a clean exit. If a project `opencode.json`
conflicts with CAO's MCP wiring, stop and have the user resolve it.

**4. Paths.** Follow the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli)
with `CLI=opencode`. Require the same executable and step 1's version
and interface.

**5. Install and launch.** Before install, have the operator confirm that the CLI and server resolve CAO's managed `OPENCODE_CONFIG_DIR` (`~/.aws/opencode` in each process's home) to the same absolute path. Stop and ask if it differs, cannot be verified or already exists, including as a dangling link. Record the absent target.
Set `PROVIDER=opencode_cli` and follow [shared launch](#5-launch-under-cao).
Run installs sequentially. Expect the agent under `agents/` in that exact target. In its managed `opencode.json`, have the user privately confirm `mcp.cao-mcp-server` and `agent.code_supervisor.tools["cao-mcp-server*"]` set to `true` for the grant.

**First launch.** The pane can stay blank for 5–30 seconds while
OpenCode installs `@opencode-ai/plugin` dependencies into the managed tree. Wait for
CAO's ready result. Expect the full TUI on v1 or scrollback Mini on v2.
Stop on a startup error, permission prompt or the 120-second provider
initialization timeout. Have the user inspect the pane privately and
resolve the cause before retrying.

**6. MCP check.** Follow [shared MCP verification](#6-confirm-caos-mcp-tools-show-up).
If `assign` is missing, stop and have the user recheck step 3 or the installed grant.

**7. Undo.** Follow [shared Undo](#7-undo) and confirm the test session
is gone. Use the recorded step 5 target. If this run created it, have the user confirm
nobody else uses it and there are no later changes to keep. With their
OK, move only that tree to a new private archive directory the user
chooses. Verify the old path is absent. Stop and ask on any uncertainty.

## Copilot (`copilot_cli`)

See [Copilot CLI prerequisites](../copilot-cli.md#prerequisites).

**1. Install check.** Run `copilot --version` and `copilot --help`. Require a version and `--agent`, `--allow-all`,
`--autopilot`, `--config-dir` and `--add-dir`. Include `--model` if the profile selects a model and check the
[restriction flags](../copilot-cli.md#required-copilot-cli-flags) for a restricted grant.
Require `--additional-mcp-config` on help stdout. CAO checks the server's help stdout and silently skips MCP injection
when it omits the flag, even if the pane reaches idle. Stop on a failed probe or missing flag.

**2–3. Login and first run.** The user runs `copilot login` and then `copilot` in
[shared steps 2–3](#2-log-in-outside-cao). Before launch, approve the folder and CAO's automatic handling of recognized
trust prompts.

**4. Paths.** Use the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli) with
`CLI=copilot`. Require the operator's login, invoking CLI, server and target pane to agree on the absolute
Copilot home. CAO passes the server's `~/.copilot` as `--config-dir`. Stop if agreement is unverified.

**5. Install and launch.** Set `PROVIDER=copilot_cli` and follow [shared launch](#5-launch-under-cao).
Before install, the operator confirms `agents/code_supervisor.agent.md` is absent in that exact home, including
as a dangling link. Use the [shared path-kind rule](snippets.md#back-up-settingsjson). Record any absent parent
directories and approve the file and directory creation before install.
Expect the install to report that exact regular file. Have the operator record its digest privately before
preview or launch. Stop on any mismatch.

**6. MCP check** (pending user step). Have the operator confirm the inline `--additional-mcp-config` includes
`cao-mcp-server` for this terminal and report yes/no only. Follow the
[shared MCP check](#6-confirm-caos-mcp-tools-show-up) and [round trip](#second-wave-supervisor-round-trip).
Stop if a tool is missing or CAO reports `Copilot initialization timed out after 60 seconds`.

**7. Undo.** Follow [shared Undo](#7-undo). With approval, the user removes the recorded Copilot agent file only if its
path and digest still match. Otherwise preserve it and ask. With approval, the user removes only recorded empty parent
directories created by this run.

## Cursor (`cursor_cli`)

See [Cursor CLI](../cursor-cli.md) for install and login.

**1. Install check.** Prefer `cursor-agent`. Use `agent` only if the alias is absent. Set `CLI` to the selected
name and run:

```bash
"$CLI" --version
"$CLI" --help
```

Expect `--force`, `--plugin-dir` and `--approve-mcps`, plus `--model` if selected in the profile. The fallback
must print a banner containing `agent` followed by whitespace and `YYYY.M.D` (an optional suffix is fine). Stop
on a failed probe, missing flag or unexpected fallback banner.

**2–3. Login, first run and trust.** The user runs `"$CLI" login` and then `"$CLI"` in [shared steps 2–3](#2-log-in-outside-cao).

> **User step.** At `Workspace Trust Required`, confirm the displayed directory. If you approve it, press `a`
> for `Trust this workspace`. If you refuse, press `q` for `Quit`.
> Stop if the directory differs, the dialog repeats or you refuse.

CAO leaves this decision to the user. `--force` covers tool approvals, and CAO omits `--trust` in the
interactive REPL.

**4. Paths.** Follow the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli).
Confirm both contexts choose the same executable and use the login's effective native home.
Stop if either comparison is unconfirmed. Report agreement only.

**5. Launch.** Before [shared launch](#5-launch-under-cao) with `PROVIDER=cursor_cli`, keep a second terminal open. While
launch is pending, the user runs `tmux attach -t cao-first-cursor_cli` there as soon as the session exists.
Only the user answers the trust prompt, using the directory check above. Stop and ask on refusal, repeat or timeout.
Expect idle after the composer appears.

**6. MCP check** (pending user step). The operator privately checks `<CAO home>/tmp/<terminal-id>-cursor-plugins/plugin.json`
for this terminal's `cao-mcp-server` and reports yes/no. See the [generated plugin manifest](../cursor-cli.md#agent-profile-integration).
Follow the [shared MCP check](#6-confirm-caos-mcp-tools-show-up) and [round trip](#second-wave-supervisor-round-trip).
Stop on missing tools or an MCP approval dialog.

**7. Undo.** Use [shared Undo](#7-undo). CAO removes its plugin directory. The user handles native trust changes.

## Antigravity (`antigravity_cli`)

See [Antigravity CLI](../antigravity-cli.md). tmux only (see [step 4](#4-check-the-server-and-the-pane-find-the-same-cli)).

**1. Install check.** Follow the [provider prerequisites](../antigravity-cli.md#prerequisites). Run `agy --version` and
`agy --help`. Expect a version and `--dangerously-skip-permissions`, `--model`
and `-i` (`--prompt-interactive`). Stop on a failed probe or missing flag.

**2–3. Sign in and first run.** In [shared steps 2–3](#2-log-in-outside-cao), the user runs `agy` and completes
[sign-in and onboarding](../antigravity-cli.md#prerequisites).
The user runs `agy models`. CAO passes the profile's model verbatim. Stop if it isn't listed. Example strings:
`"Gemini 3.1 Pro (High)"`, `"Gemini 3.5 Flash (High)"`, `"Claude Sonnet 4.6 (Thinking)"`.

**4. Paths.** Use the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli) with
`CLI=agy`. The user verifies the login, CLI, server and pane agree on the home and that `agy` reads
`~/.gemini/config/mcp_config.json` there (**check before use**). Stop on disagreement.

**5. Approve the shared MCP write** before [shared launch](#5-launch-under-cao).
> **User step.** Review the shared file privately. Use the [path-kind rule](snippets.md#back-up-settingsjson).
> Stop if the parent directory is missing, the JSON root or an existing `mcpServers` is invalid, or servers
> or writers are unreviewed. The root and any existing `mcpServers` must be objects. Approve a private
> copy of the file or a record of its absence before making either. Review every server that will start and
> approve CAO's write separately. CAO can accept the workspace trust dialog and skips tool approvals. Approve
> only the intended folder and bootstrap model call.

Set `PROVIDER=antigravity_cli` and use shared launch. CAO tracks [shared MCP entries](../antigravity-cli.md#mcp-servers)
via `caoTerminalIds`. Each `agy` starts all entries and inherits its own `CAO_TERMINAL_ID`. Keep the shared file and bindings private.

**6. MCP check** (pending user step). Have the operator check the generated `cao-mcp-server-<digest>` entry and
the terminal's ownership privately. Report yes/no only.
Expect the `? for shortcuts` ready footer and follow the [shared MCP check](#6-confirm-caos-mcp-tools-show-up)
and [supervisor round trip](#second-wave-supervisor-round-trip). Stop if readiness or tools cannot be verified.

**7. Undo.** Follow [shared Undo](#7-undo). CAO releases each stopped terminal's registrations and removes entries with
their last owner. The user verifies this run's terminal IDs are absent from `caoTerminalIds`, entries with other owners
remain, and entries with no owners are gone. The user handles restoration and private records with approval. Before restoring
the copy or removing a file created by this run, confirm no later edits or other owners will be lost. Stop and ask on
uncertainty.

## Qwen Code (`qwen_cli`)

See [Qwen CLI install instructions](../qwen-cli.md#install-and-authenticate). tmux only (see
[step 4](#4-check-the-server-and-the-pane-find-the-same-cli)).

**1. Install check.** Run:

```bash
qwen --version
qwen --help
```

Expect Qwen 0.28 or later and `--json-file`, `--approval-mode`, `--mcp-config`, `--append-system-prompt` and
`--exclude-tools`. Also check `--model` if the profile sets a model. Stop on a failed probe, older version or
missing flag.

**2–3. Login and first run.** In [shared steps 2–3](#2-log-in-outside-cao), the user runs `qwen` and completes
[native sign-in](../qwen-cli.md#install-and-authenticate).
CAO can answer Qwen's theme and folder-trust prompts, so get the user's approval for that folder before launch.
The authentication picker needs the user outside CAO.

**4. Paths.** Use the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli) with
`CLI=qwen`. Have the operator verify that the server and pane resolve the same native `QWEN_HOME` (normally
`~/.qwen`, **check before use**) as their standalone login. Stop if unconfirmed. Report agreement only.

**5. Launch.** Set `PROVIDER=qwen_cli` and follow [shared launch](#5-launch-under-cao).
CAO writes a private `--mcp-config` file and `--json-file` journal. Confirm screen status is enabled and keep the journal
private (see [Qwen status notes](../qwen-cli.md#status-and-response-handling)).

**6. MCP check** (pending user step). The operator checks the server's `cao_qwen_mcp_*.json` named by `--mcp-config`
for this terminal's MCP entry and reports yes/no. Follow the [shared MCP check](#6-confirm-caos-mcp-tools-show-up) and [round trip](#second-wave-supervisor-round-trip).
Use `mcp__cao-mcp-server__send_message` for the callback. CAO passes `--exclude-tools send_message` to prevent
the native tool from intercepting it. Stop on an auth picker, missing tools or an unacknowledged dispatch.

**7. Undo.** Follow [shared Undo](#7-undo). CAO cleans up its MCP file and journal. The user handles native configuration edits.

## MiniMax Code (`mcode`)

See [MiniMax Code install instructions](../minimax-code.md#install-and-authenticate). tmux only (see
[step 4](#4-check-the-server-and-the-pane-find-the-same-cli)).

**1. Install check.** Run `mcode --version`. Expect a MiniMax Code version. Stop on a failed probe or an unknown CLI.

**2–3. Login and first run.** The user runs `mcode login` and then `mcode` in [shared steps 2–3](#2-log-in-outside-cao).
The agent never reads, writes or prints MiniMax authentication files or native config.

**4. Paths.** Use the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli) with
`CLI=mcode`. The user verifies the same absolute source home for login, server and pane (`MINIMAX_DATA_DIR` or
`~/.minimax`, **check before use**). If unconfirmed, stop and ask. Report agreement only.

**5. Launch.**
> **User step.** Before approval, privately check the path kinds of each existing source below, its parents and everything
> inside `cli-auth/`. Stop and ask on any symlink, special file or unexpected path kind. Share only the check result.
> Approve CAO copying `config.yaml`, `local-runtime.auth.json` and `cli-auth/` when present, and approve the bootstrap
> model call before launch. Stop if the source or permission to copy is unconfirmed.

Set `PROVIDER=mcode` and follow [shared launch](#5-launch-under-cao). CAO puts the copies and
[MCP Plugin](../minimax-code.md#authentication-and-plugin-isolation) in its private `MINIMAX_DATA_DIR` and can set
`defaultModel` in the copy.
Expect `CAO_MCODE_READY` and a settled bootstrap. Stop on a login screen, approval prompt or timeout.

**6. MCP check** (pending user step). Have the operator check the generated Plugin for this terminal's
`cao-mcp-server` and report yes/no. Follow the [shared MCP check](#6-confirm-caos-mcp-tools-show-up) and [round trip](#second-wave-supervisor-round-trip). Stop on missing tools.

**7. Undo.** Follow [shared Undo](#7-undo). CAO removes its private terminal data directory. The user owns source-home edits.

## Oh My Pi (`omp`)

See [Oh My Pi prerequisites](../omp-cli.md#prerequisites). tmux only (see [step 4](#4-check-the-server-and-the-pane-find-the-same-cli)).

**1. Install check.** Run `omp --version` and `omp --help`. Use 17.2.10 or a documented 18.x build. Require `--config`,
`--append-system-prompt`, `--extension` and `--model` if selected. Stop on a failed probe, unverified version or missing
flag.

**2–3. Authenticate and first run.** The user runs `omp` and completes native auth in [shared steps 2–3](#2-log-in-outside-cao).

**4. Paths.** Follow the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli) with
`CLI=omp`. Have the operator confirm the server and pane agree on the native configuration roots the user
tested (normally `~/.omp/agent/` and the project's `.omp/`, **check before use**). Stop on disagreement.

**5. Launch.** Set `PROVIDER=omp` and follow [shared launch](#5-launch-under-cao).
CAO writes its [paste overlay and role context](../omp-cli.md#native-configuration-is-preserved) under
`<CAO home>/tmp/omp/<terminal-id>/`. Native config and approvals still apply. Stop on a stuck composer or approval prompt.

**6. MCP check** (pending user step). The extension's `.mcp.json` is delivered via `--extension`. Native
same-name entries take precedence.
The user privately confirms the entry resolves to this CAO and isn't shadowed. Report yes/no and stop on a conflict. Follow the
[shared MCP check](#6-confirm-caos-mcp-tools-show-up) and [round trip](#second-wave-supervisor-round-trip).

**7. Undo.** Follow [shared Undo](#7-undo). CAO removes its per-terminal files. The user handles native configuration edits.

## Grok Build (`grok_cli`)

Use the official Grok Build executable from the [Grok CLI prerequisites](../grok-cli.md#prerequisites). tmux only (see
[step 4](#4-check-the-server-and-the-pane-find-the-same-cli)).

**1. Install check.** Run:

```bash
grok --version
grok --help
```

Expect an official Grok Build version (status calibrated on 1.0.0), `--no-alt-screen`, `--rules` and
`--no-subagents`. Check `--model` if selected and the [permission arguments](../grok-cli.md#runtime-behavior) for the
selected grant. Require `--disable-web-search` for a restricted grant without `web_fetch`.
Stop on a failed probe, unknown CLI or missing flag.

**2–3. Login and first run.** The user runs `grok login`, `grok models` and `grok` in
[shared steps 2–3](#2-log-in-outside-cao). Confirm the desired model is listed.

**4. Paths.** Use the [operator-local comparison](#4-check-the-server-and-the-pane-find-the-same-cli) with
`CLI=grok`. Have the user confirm the server resolves the same source `GROK_HOME` (or `~/.grok`,
**check before use**) as the standalone login. The CAO pane will use a separate generated home. Stop if the
source is unconfirmed and report agreement only.

**5. Launch.** Before approval, the user privately checks for conflicting project MCP, LSP or hooks and verifies that
source `auth.json` is a regular file. Stop and ask on a pre-existing link or unconfirmed target.
With approval, CAO creates a link to `auth.json` from its private home. Keep `grokNativeWorkflows` off and follow
[shared launch](#5-launch-under-cao) with `PROVIDER=grok_cli`. CAO refuses directory trust. Stop on that
prompt. The user resolves project config before retrying.

**6. MCP check** (pending user step). The operator privately checks `cao-mcp-server` and this terminal's identity in `config.toml`
in the terminal home under `<CAO home>/grok/terminals/` and reports yes/no (see [private Grok home](../grok-cli.md#mcp-isolation)).
Follow the [shared MCP check](#6-confirm-caos-mcp-tools-show-up) and [round trip](#second-wave-supervisor-round-trip).
Stop on missing tools.

**7. Undo.** Follow [shared Undo](#7-undo). CAO removes its generated home and auth link. The user owns source-home and project edits.

---

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Status `waiting_user_answer` right after launch | A sign-in or first-run screen in the pane | Steps 2 and 3, in a normal terminal |
| `initialization timed out after 60s` | The CLI isn't on the server's or the pane's `PATH`, or it waits at a first-run question | Steps 4 and 3 |
| `claude: unavailable` in `/health` | `claude` isn't on the server's `PATH` | Claude Code, step 4 |
| `Kiro engine 'v2' cannot start because 'kiro-cli' was not found` | No `kiro-cli` on the server's `PATH`, or no `--provider` given | Pass `--provider`, or Kiro step 4 |
| A supervisor says `cao-mcp-server` failed to start, on Codex | Codex older than 0.150 | Codex step 1 |
| A Kiro agent says it has no `assign` or `handoff` tool | `--legacy-ui` reached the command line (v1 engine) | Kiro step 6 |
| `Hermes initialization timed out after 120 seconds` | The selected Hermes command did not reach a ready state | Hermes steps 1–4 |
| `Kimi Code is asking to trust this folder and CAO will not answer it.` | Kimi raised a trust dialog without server opt-in | Kimi step 3, the user's choice |
| `OpenCode CLI initialization timed out after 120 seconds` | OpenCode did not reach the ready state | OpenCode step 5, inspect the pane with the user |
| `Copilot initialization timed out after 60 seconds` | Copilot did not become ready | Copilot steps 1–5 |
| `Cursor CLI initialization timed out after 30 seconds` | Cursor did not become ready | Cursor steps 3–5. The user checks trust in the pane |
| An agent can't see an exported key, or sees an unexpected one | CAO's explicit forwarding is filtered, but the tmux global environment and pane shell can add keys | Step 2: check tmux's global names and use the CLI's own login |
| `--env key '<name>' uses a blocked prefix (CLAUDE, CODEX_, __MISE_) reserved for provider env` | `cao launch --env` refuses those names | Use the CLI's own login |

## FAQ

**Can the agent do the whole thing?** Everything except the login, the first run, the server and pane check in step 4,
the signed-in round trip in step 6, and the OKs.

**Why didn't OpenCode's launch flag change permissions?** CAO says
`Note: --yolo has no runtime effect on opencode_cli.` Review the installed policy.

**Why did Qwen stop after a prompt?** With `Qwen has not acknowledged the current dispatch`,
have the user check whether the input was submitted before retrying (Qwen step 6).

**What leaves this machine?** The CLI install, the login (between the user and the provider),
and the prompts the agents send to the provider.

**Why log in outside CAO?** Inside CAO the sign-in screen waits in a pane nobody is watching,
and that pane can be attached from the web UI.

## Report to the user

When done, tell the user in plain words: the provider and CLI version, every check that
passed, the steps they did (login, first run and server and pane check) and any user steps still pending, and that the CLI must stay on the server's
`PATH`: after a CLI upgrade that moves it, run step 4 again.
