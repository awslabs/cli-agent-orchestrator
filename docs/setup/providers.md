---
feature: providers
title: Set up a provider for CAO
applies_to: GET /health "components"."claude"; cao install --provider; cao launch --provider; cao session list --json; tmux list-panes; provider CLIs claude, codex, kiro-cli, hermes, kimi and opencode with the flags each section probes
user_steps: [2, 3, 4, 5, 6]
consent_before: [1, 3, 4, 5, 6, 7]
touches: [provider CLI install, provider login files, CAO home, ~/.kiro/agents, ~/.claude/settings.json, Hermes profile config, Kimi workspace trust, server launcher, ~/.aws/opencode]
undo: true
---

# Set up a provider for CAO: a runbook an agent can follow

Hermes, Kimi Code and OpenCode use this standalone guide with a running CAO until
[Install CAO and launch a first supervisor](install.md) supports them.

**Why a runbook.** Most of the ways a provider setup goes wrong are silent:

- a provider that isn't logged in shows its sign-in screen inside CAO's pane, and that looks
  like a hang until the launch times out;
- `cao-server` looks for the CLI on **its own** `PATH`, and the pane runs it from a login
  shell's `PATH`. A CLI your shell finds can be missing for either one;
- CAO filters explicit forwarding, but the shared tmux server's global environment may
  pass an exported key into the pane;
- an agent can start fine but without CAO's MCP tools, and then it can't `assign` or
  `handoff` anything.

Check for [missing Hermes MCP](#hermes-hermes), [unusable Kimi trust](#kimi-code-kimi_cli)
and [OpenCode project overrides](#opencode-opencode_cli) before launching.

The steps are the same for every provider. The provider sections below give each step's
exact commands. Read your section before starting: [Claude Code](#claude-code-claude_code),
[Codex](#codex-codex), [Kiro CLI v2](#kiro-cli-v2-kiro_cli), [Hermes](#hermes-hermes),
[Kimi Code](#kimi-code-kimi_cli) or [OpenCode](#opencode-opencode_cli).
For the remaining providers, use their own pages linked from the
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
2. **Ask for the user's explicit OK before** installing a CLI (step 1), a Kimi trust choice
   (step 3), creating or removing the check session or restarting the server (step 4), backing
   up or installing a profile and launching (step 5), sending a paid model prompt (step 6), and
   every undo (step 7).
3. **Logins, keys and consent are the user's.** Never type at their prompts or handle a
   token. Hand them the exact command (steps 2 and 3). The signed-in second-wave round trip is theirs (step 6).
4. **Never print secrets.** No bare `env` or `printenv`, no echoed values, no `cat` of a key
   file or of a provider's login file, no `cao env list`. Report variable names only.
5. **Use exact names** from this page or from the user, never a short name you heard. The
   provider ids are `claude_code`, `codex`, `kiro_cli`, `hermes`, `kimi_cli` and `opencode_cli`.
6. **Ask one question at a time**, and don't ask again for something you already have.

> **User step.** Marks a step you hand to the user. Wait for them to say it's done.

**Check before use** marks a command this page can't verify offline (a vendor's install
link, a screen inside the CLI). Check it against the vendor's current docs first.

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
Otherwise ask the user to confirm sign-in. Keep credentials private.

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

For the six documented provider ids, the preview stops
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

> **User step.** The signed-in round trip is pending for Hermes, Kimi Code and OpenCode.
> Confirm the supervisor's provider with `cao session status "$SESSION"` and get approval for model calls and cost.
> Verify the enabled flat profile's provider as in [step 5](#5-launch-under-cao).
> Confirm each worker's provider and actual working directory while live. For assign, use `--workers` for the provider and the pane for the directory. For handoff, check both in its pane. Pass the approved directory only if the tool offers that input. Stop if either differs or you cannot verify it.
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
> ```
>
> Expect an entry whose `"message"` contains `ASSIGN_OK`. Stop on a refusal, a prompt
> or no verified callback within 300 seconds. Then:
>
> ```bash
> cao session send "$SESSION" "Call handoff with agent_profile=code_supervisor. Ask the worker to reply HANDOFF_OK without editing files or delegating. Report the returned result." --timeout 300
> ```
>
> Inspect the actual tool result for `HANDOFF_OK`: the user attaches to the supervisor's
> pane (`tmux attach -t "$SESSION"`) and reads the `handoff` result there without typing.
> No `cao` command shows a handoff's returned result, and CAO removes the handoff worker
> once it answers (check before use). Treat supervisor stdout alone
> as inconclusive. Stop on failure or missing evidence. Report both markers and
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

These are **the user's** steps: logging out of the provider (its section names the command),
and uninstalling the CLI.

### Claude settings undo

CAO adds `skipDangerousModePermissionPrompt: true` to `~/.claude/settings.json` only
for a launch that starts Claude Code with `--dangerously-skip-permissions`, and only when
the key is missing. Every launch carries the flag except two: a profile with a
`permissionMode`, and a root launch whose tools include `*`. A root launch with restricted
tools still carries it. CAO leaves an existing value alone, `false` included, and it
never writes a file it can't read, parse or use as a JSON object, or a read-only file
(no write bit in its mode, root included, or not writable by the user running CAO).
The file can still end with `true` that CAO did not write: for a `false` (flag launch), or
a missing key under `--permission-mode bypassPermissions`, Claude Code shows its bypass
dialog, CAO's startup handler accepts it, and Claude Code then writes `true` itself.

Before the first Claude launch that uses the flag or `--permission-mode bypassPermissions`, with the user's OK, capture only the
prior state of `skipDangerousModePermissionPrompt` into a private file. The record never
prints values. A file that isn't valid JSON, or isn't a JSON object, makes the capture
stop: tell the user, and note that CAO leaves such a file as it is, so there is nothing
to undo, and that Claude Code shows its own "Settings Error" dialog at launch (CAO does
not answer it) until the file is fixed. Do not overwrite an earlier record.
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
data = json.loads(settings.read_text()) if settings.exists() else {}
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
state = json.loads(record.read_text())
data = json.loads(settings.read_text())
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
            json.dump(data, stream, indent=2)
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
This is the v2 engine, CAO's default. The v3 engine is a preview with its own guide on the
roadmap; don't follow Kiro's offer to switch.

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
| An agent can't see an exported key, or sees an unexpected one | CAO's explicit forwarding is filtered, but the tmux global environment and pane shell can add keys | Step 2: check tmux's global names and use the CLI's own login |
| `--env key '<name>' uses a blocked prefix (CLAUDE, CODEX_, __MISE_) reserved for provider env` | `cao launch --env` refuses those names | Use the CLI's own login |

## FAQ

**Can the agent do the whole thing?** Everything except the login, the first run, the server and pane check in step 4,
the signed-in second-wave round trip in step 6, and the OKs.

**Why didn't OpenCode's launch flag change permissions?** CAO says
`Note: --yolo has no runtime effect on opencode_cli.` Review the installed policy.

**What leaves this machine?** The CLI install, the login (between the user and the provider),
and the prompts the agents send to the provider.

**Why log in outside CAO?** Inside CAO the sign-in screen waits in a pane nobody is watching,
and that pane can be attached from the web UI.

## Report to the user

When done, tell the user in plain words: the provider and CLI version, every check that
passed, the steps they did (login, first run and server and pane check) and any user steps still pending, and that the CLI must stay on the server's
`PATH`: after a CLI upgrade that moves it, run step 4 again.
