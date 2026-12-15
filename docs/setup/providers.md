---
feature: providers
title: Set up a provider for CAO
applies_to: GET /health "components"."claude"; cao install --provider; cao launch --provider; cao session list --json; tmux list-panes; provider CLIs claude, codex and kiro-cli with the flags each section probes
user_steps: [2, 3, 4]
consent_before: [1, 4, 5, 6, 7]
touches: [provider CLI install, provider login files, CAO home, ~/.kiro/agents, ~/.claude/settings.json]
undo: true
---

# Set up a provider for CAO: a runbook an agent can follow

This page is for the case where you ask your agent to "set up Claude Code (or Codex, or
Kiro) for CAO". It is written so the agent can follow it step by step, and plain enough for
you to read along. [Install CAO and launch a first supervisor](install.md) sends you here at
its step 5. You can also use it on its own, to add a provider to a CAO that already runs.

**Why a runbook.** Most of the ways a provider setup goes wrong are silent:

- a provider that isn't logged in shows its sign-in screen inside CAO's pane, and that looks
  like a hang until the launch times out;
- `cao-server` looks for the CLI on **its own** `PATH`, and the pane runs it from a login
  shell's `PATH`. A CLI your shell finds can be missing for either one;
- CAO filters explicit forwarding, but the shared tmux server's global environment may
  pass an exported key into the pane;
- an agent can start fine but without CAO's MCP tools, and then it can't `assign` or
  `handoff` anything.

Each step below ends with a check, so a failure shows up at that step.

The steps are the same for every provider. The provider sections below give each step's
exact commands: [Claude Code](#claude-code-claude_code), [Codex](#codex-codex) and
[Kiro CLI v2](#kiro-cli-v2-kiro_cli). Hermes, Kimi and OpenCode come next, then Copilot,
Cursor, Antigravity, Qwen, MiniMax, OMP and Grok; until then, use their own pages, linked from
the [README](../../README.md#prerequisites). For how each provider behaves under CAO, see its
page: [Claude Code](../claude-code.md), [Codex](../codex-cli.md), [Kiro CLI](../kiro-cli.md).
This page only covers getting one set up.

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

1. **Stop at the first failed check** and report it. Don't guess past a refusal.
2. **Ask for the user's explicit OK before** installing a CLI (step 1), restarting the server
   (step 4), backing up or installing a profile and launching (step 5), sending a paid model
   prompt (step 6), and every undo (step 7).
3. **Logins, keys and consent are the user's.** Never type at their prompts or handle a
   token. Hand them the exact command (steps 2 and 3).
4. **Never print secrets.** No bare `env` or `printenv`, no echoed values, no `cat` of a key
   file or of a provider's login file, no `cao env list`. Report variable names only.
5. **Use exact names** from this page or from the user, never a short name you heard. The
   provider ids are `claude_code`, `codex` and `kiro_cli`.
6. **Ask one question at a time**, and don't ask again for something you already have.

> **User step.** Marks a step you hand to the user. Wait for them to say it's done.

**Check before use** marks a command this page can't verify offline (a vendor's install
link, a screen inside the CLI). Check it against the vendor's current docs first.

## The steps at a glance

1. Install the CLI.
2. Log in, outside CAO (the user's step).
3. The first run, in a normal terminal (the user's step).
4. Check the server and the pane find the same CLI.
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

**What you may check yourself:** the provider section's status command. It reports whether a
login exists, never the token.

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

CAO looks for the CLI on `cao-server`'s `PATH`, then types the command into a new tmux pane.
That pane runs a login shell, which reads your shell's startup files again and can change
the `PATH` (tmux starts a login shell unless `default-command` is set). Both must find the
same program.

> **User step.** The operator runs this one-time check locally in Bash with Python 3.
> Use the same launch environment and tmux socket as `cao-server`, from the working
> directory where the server resolves the CLI. Supply the new pane's directory
> separately. For an existing tmux session, supply its exact session name so the
> check reads its effective options. Leave the target empty for a fresh session.
> If tmux has yet to start, check its startup configuration locally for an empty
> `default-command` and set `SHELL` to the intended pane shell.

For a service, the operator runs the check under the service account with its
launch environment and working directory. If reproducing that context requires an
edit to a launcher or service, the operator first obtains separate approval, saves
the original configuration locally, and records how to restore it. Run the check
before `cao-server` in the launcher on the approved start. A `launchd` job can run it
in its `ProgramArguments` wrapper. A `systemd` unit that sets its own environment
can run it from a local `ExecStartPre` script. After collecting the result, follow
the approved undo plan to restore the original configuration and apply it through
the same service manager. Keep configuration and environment values local.

```bash
(
CLI='<claude | codex | kiro-cli>'
PANE_DIR='<absolute pane working directory>'
TARGET_SESSION='<target session or empty for a fresh session>'
case "$CLI" in
  claude|codex|kiro-cli) ;;
  *) echo "select claude, codex or kiro-cli" >&2; exit 1 ;;
esac
if [[ "$PANE_DIR" != /* ]] || [ ! -d "$PANE_DIR" ]; then
  echo "set PANE_DIR to the absolute pane working directory: stop" >&2
  exit 1
fi
if [ -n "$TARGET_SESSION" ]; then
  if ! TMUX_TARGET="$(tmux display-message -p -t "$TARGET_SESSION:" '#{session_id} #{session_name}' 2>/dev/null)" ||
     [ "${TMUX_TARGET#* }" != "$TARGET_SESSION" ]; then
    echo "unable to find that exact tmux session: stop" >&2
    exit 1
  fi
  tmux_options=(-Av -t "${TMUX_TARGET%% *}")
else
  tmux_options=(-gv)
fi
if ! DEFAULT_COMMAND="$(tmux show-options "${tmux_options[@]}" default-command 2>/dev/null)"; then
  if [ -n "$TARGET_SESSION" ] || tmux list-sessions >/dev/null 2>&1; then
    echo "unable to read the tmux options for this check: stop" >&2
    exit 1
  fi
fi
if [ -n "$DEFAULT_COMMAND" ]; then
  echo "default-command: set"
  echo "comparison skipped: panes use default-command"
  exit 1
fi
echo "default-command: unset"
PANE_SHELL="$(tmux show-options "${tmux_options[@]}" default-shell 2>/dev/null || true)"

absolute_cli() {
  python3 - "$1" "$2" <<'PY'
import os
from pathlib import Path
import sys

name, cwd = sys.argv[1:]
if name and cwd:
    try:
        candidate = (Path(cwd) / name).resolve(strict=True)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            print(candidate)
    except (OSError, RuntimeError):
        pass
PY
}
SERVER_LOOKUP="$(/bin/sh -c 'command -v "$1"' _ "$CLI" || true)"
SERVER_CLI="$(absolute_cli "$SERVER_LOOKUP" "$(pwd -P)")" || exit 1
PANE_LOOKUP="printf 'cao-cwd: %s\n' \"\$(pwd -P)\"; printf 'cao-cli: %s\n' \"\$(command -v $CLI)\""
PANE_OUTPUT="$(cd -- "$PANE_DIR" && "${PANE_SHELL:-${SHELL:-/bin/sh}}" -lic "$PANE_LOOKUP" 2>/dev/null || true)"
PANE_LOOKUP="$(printf '%s\n' "$PANE_OUTPUT" | sed -n 's/^cao-cli: //p' | tail -n 1)"
PANE_CWD="$(printf '%s\n' "$PANE_OUTPUT" | sed -n 's/^cao-cwd: //p' | tail -n 1)"
PANE_CLI="$(absolute_cli "$PANE_LOOKUP" "$PANE_CWD")" || exit 1
printf 'server finds: %s\npane finds:   %s\n' "$SERVER_CLI" "$PANE_CLI"
if [ -n "$SERVER_CLI" ] && [ -n "$PANE_CLI" ] && [ "$SERVER_CLI" -ef "$PANE_CLI" ]; then
  echo "same program"
else
  echo "CLI lookup differs or did not resolve an executable in both shells"
  exit 1
fi
)
```

**What you should see:** `default-command: unset`, and the same absolute path after
`server finds:` and `pane finds:` (or two paths to the same executable), followed by `same program`. Run the
provider section's version command with that path to be sure it's the build you probed in
step 1. The agent uses the operator's report of agreement or the verified absolute paths and
versions. Keep the environment values out of that report.

- Nothing after `server finds:`: the server can't find the CLI. Restart the server from a
  shell where it can (with the user's OK, following
  [Restart the server and wait for `/health`](snippets.md#restart-the-server-and-wait-for-health)),
  or ask the user to add the CLI's folder to the server's `PATH`.
- Nothing after `pane finds:`, or a different path and no `same program`: check how the pane
  shell's startup files set `PATH`. The operator can report the paths and versions it found.
- `default-command: set`: stop the login-shell comparison. The operator checks that
  command's CLI lookup locally before continuing.

For Claude Code, the server also reports this itself in `/health` (see its section).

## 5. Launch under CAO

If you came from [install.md](install.md), use the source check, backup and hash blocks
below in its step 8. That guide installs between the backup and hash and handles launch
in step 9.

On its own, `cao install --provider` writes `<CAO home>/agent-context/code_supervisor.md`.
It writes `<CAO home>/agent-store/code_supervisor.md` when importing a file or recording
a different `provider:` for later launches without `--provider`. A name-based install of
a profile from `agents.extra_dirs` can leave the local store without a copy when the
provider already matches.

Before any write, use `cao config path` to confirm the CAO home matches the server's
home. The hash and Undo procedure below requires the flat
`<CAO home>/agent-store/code_supervisor.md` after install.

Run `cao profile list` and have the operator confirm which profile resolves. The
`SOURCE` column is a hint. An empty `agent-store/code_supervisor/` can show as
`local` even when the name resolves elsewhere. Verify the actual flat
`agent-store/code_supervisor.md` file and that the local store is enabled before
using a local profile by name. If the flat file is absent, check the configured
profile directories for a profile that shadows the built-in one.

- For the verified built-in profile or the verified flat local copy, set
  `PROFILE_TARGET=code_supervisor` for a name install.
- For a profile verified in an extra directory, including one listed as `local`
  because of an empty directory, set `PROFILE_TARGET` to the absolute path of the
  reviewed `code_supervisor.md` for an explicit file import.

If the operator cannot confirm the source, stop before making backups or installing.
With the user's OK, check whether both target files exist and preserve copies in
a safe local location they choose. Keep profile contents private.
Record which were absent and use a new private backup folder; refuse an existing folder.
For Kiro, also record
whether `~/.kiro/agents/code_supervisor.json` existed and back it up if it did. For Claude
Code, capture only the key's prior state with [the settings procedure](#claude-settings-undo)
before launch; do not copy the whole settings file.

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
CAO_HOME="$(dirname "$(cao config path)")"
BACKUP_DIR='<new private backup folder chosen by user>'
PROVIDER='<claude_code | codex | kiro_cli>'
(
set -e -o pipefail
mkdir -m 700 "$BACKUP_DIR" || { echo 'backup folder exists or cannot be created: stop and ask'; exit 1; }
for NAME in agent-store/code_supervisor.md agent-context/code_supervisor.md; do
  SOURCE="$CAO_HOME/$NAME"
  TARGET="$BACKUP_DIR/$(basename "$(dirname "$NAME")")-code_supervisor.md"
  [ ! -e "$TARGET" ] || { echo 'backup exists: stop and ask'; exit 1; }
  if [ -e "$SOURCE" ]; then
    cp -p "$SOURCE" "$TARGET"
    echo "$NAME existed; backup saved (contents not shown)"
  else
    echo "$NAME absent: record this for undo"
  fi
done
if [ "$PROVIDER" = kiro_cli ]; then
  SOURCE="$HOME/.kiro/agents/code_supervisor.json"
  TARGET="$BACKUP_DIR/kiro-code_supervisor.json"
  [ ! -e "$TARGET" ] || { echo 'backup exists: stop and ask'; exit 1; }
  if [ -e "$SOURCE" ]; then cp -p "$SOURCE" "$TARGET"; else echo 'Kiro agent absent'; fi
fi
)
```

Choose the provider id before this block. Choose a new folder in an existing parent;
`mkdir -m 700` refuses an existing folder without changing its permissions. A backup folder may contain private data:
keep it local and private. If the server used a different `CAO_HOME_DIR`, stop and ask
rather than backing up the wrong home; `cao config path` reflects this shell's home.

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
hash_file() {
  local source="$1" target="$2" temporary
  [ -f "$source" ] || { echo 'post-install file missing: stop and ask'; return 1; }
  [ ! -e "$target" ] || { echo 'post-install hash exists: stop and ask'; return 1; }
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

For the three documented ids (`claude_code`, `codex`, `kiro_cli`), the preview stops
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

`code_supervisor` gets CAO's tools from `cao-mcp-server`, which CAO adds to the CLI's MCP
configuration at launch. For Claude Code and Codex, CAO prefers the script next to
the server's interpreter, then the server's `PATH` (`utils/mcp_resolution.py`,
`resolve_cao_mcp_command`). For Kiro, `cao install` prefers the script on its `PATH`
in the persisted agent file, then the script next to its interpreter.

```bash
SESSION="cao-first-$PROVIDER"     # or cao-first, if you came from install.md
```

First the check that needs no model call, from the provider section. It proves CAO handed
the server to the CLI. Then the check that proves the agent can use it: ask it.

Get the user's OK first: this is one prompt to the model.

```bash
cao session send "$SESSION" "Reply with one line: the names of your tools that come from cao-mcp-server, comma-separated." --timeout 300
```

**What you should see:** a reply that names `assign`, `handoff` and `send_message`. If they
are missing, the provider section's no-model check says where it broke.

## 7. Undo

Each of these stops something or removes files, so get the user's OK.

1. Stop the session: `cao shutdown --session "cao-first-$PROVIDER"`.
   **What you should see:** `✓ Shutdown session 'cao-first-<provider>'`.
2. With the user's OK, run this in the same shell with `CAO_HOME`, `BACKUP_DIR` and
   `PROVIDER` from step 5. It checks **every** post-install hash before changing any
   file. If one differs, stop and ask; do not run `cao install` or overwrite it.
   `install_service.py` records the selected provider in the profile, so an earlier
   provider id is restored by the hash-guarded agent-store backup. Do not
   re-run `cao install`: it can overwrite the prior provider's agent file.
   The script never prints file contents.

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
for label, path in files.items():
    expected = (backup / (label + ".sha256")).read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or not path.is_file():
        raise SystemExit("missing post-install file or hash: stop and ask")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != expected:
        raise SystemExit("later edits detected: leave files unchanged and ask the user")
for label, path in files.items():
    saved = backup / label
    if saved.exists():
        shutil.copy2(saved, path)
    else:
        path.unlink()
    saved.unlink(missing_ok=True)
    (backup / (label + ".sha256")).unlink()
if not any(backup.iterdir()):
    backup.rmdir()
print("guarded undo complete; backup copies deleted")
PY
```

   Only run this after the user chooses to undo the profile and any newly created
   files. If a guard fails, leave the backups until they choose to keep the current
   state or resolve the edits. If they choose to keep the current state, delete just
   the named backup copies and hash files with their OK:

```bash
python3 - "$BACKUP_DIR" <<'PY'
import pathlib
import sys

backup = pathlib.Path(sys.argv[1])
for label in ("agent-store-code_supervisor.md", "agent-context-code_supervisor.md",
              "kiro-code_supervisor.json"):
    (backup / label).unlink(missing_ok=True)
    (backup / (label + ".sha256")).unlink(missing_ok=True)
if not any(backup.iterdir()):
    backup.rmdir()
print("private backup copies deleted (contents not shown)")
PY
```

   This also applies to Kiro when called from install step 12; the same undo
   restores or removes the agent-store and agent-context profile files.
3. If Claude Code was launched, use [the key-only undo](#claude-settings-undo),
   not a copy of the entire settings file. Another CAO Claude launch sets the
   key again.

These are **the user's** steps: logging out of the provider (its section names the command),
and uninstalling the CLI.

### Claude settings undo

Before the first Claude launch, with the user's OK, capture only the prior state of
`skipDangerousModePermissionPrompt` into a private file. The record never prints values.
An invalid JSON file is not safe for a key-only undo: stop and ask the user before
launch, because CAO would replace its contents. Do not overwrite an earlier record.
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
A later CAO Claude launch sets the key again. If the user elects to keep the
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

**4. `PATH`.** Besides step 4's check, the server reports whether `claude` is on its `PATH`:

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

**7. Undo.** `cao install` writes no Claude Code file, but launching writes
`~/.claude/settings.json`. Restore it as in step 7 above; logging out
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
python3 - "$HOME/.kiro/agents/code_supervisor.json" <<'EOF'
import json, os, sys
spec = json.load(open(sys.argv[1]))
print("servers:", sorted(spec["mcpServers"]))
print("command:", os.path.realpath(spec["mcpServers"]["cao-mcp-server"]["command"]))
print("tools:", spec["tools"])
EOF
echo "install: $(readlink -f "$(uv tool dir --bin)/cao-mcp-server")"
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
| An agent can't see an exported key, or sees an unexpected one | CAO's explicit forwarding is filtered, but the tmux global environment and pane shell can add keys | Step 2: check tmux's global names and use the CLI's own login |
| `--env key '<name>' uses a blocked prefix (CLAUDE, CODEX_, __MISE_) reserved for provider env` | `cao launch --env` refuses those names | Use the CLI's own login |

## FAQ

**Can the agent do the whole thing?** Everything except the login, the first run and the OKs.

**What leaves this machine?** The CLI install, the login (between the user and the provider),
and the prompts the agents send to the provider.

**Why log in outside CAO?** Inside CAO the sign-in screen waits in a pane nobody is watching,
and that pane can be attached from the web UI.

## Report to the user

When done, tell the user in plain words: the provider and CLI version, every check that
passed, the steps they did (login and first run), and that the CLI must stay on the server's
`PATH`: after a CLI upgrade that moves it, run step 4 again.
