# Shared setup snippets

Most setup guides change the running `cao-server`: they install into its Python, write
`settings.json` or restart it. These are the steps they share, written once so every guide
links here instead of carrying its own copy. They were lifted from the
[ephemeral agents runbook](../ephemeral-agents-agent-setup.md).

Each snippet ends with what you should see. If you don't see it, stop and report it: don't
guess past it. The guide that sent you here says when to get the user's OK; a snippet that
writes or restarts something says so too.

The snippets set shell variables that later ones use (`SETTINGS`, `PORT`, `PID`, `CAO_PY`). If
your shell drops variables between commands, start each later command with
`CAO_PY='<path from the find-the-server snippet>';`, or paste the literal path.

The operator is the person responsible for the server and its launch environment. The user is the person the agent works for. They may be the same person.

**Never print secrets.** None of these read a process's environment, print a variable's value
or `cat` a file that can hold a credential. Keep it that way when you adapt them.

- [Back up `settings.json`](#back-up-settingsjson), and restore it
- [Find the server's Python](#find-the-servers-python), and check the `cao` on `PATH` is its CLI
- [Check an add-on is in uv's receipt](#check-an-add-on-is-in-uvs-receipt), before and
  after updating or reinstalling CAO
- [Restart the server and wait for `/health`](#restart-the-server-and-wait-for-health)
- [Reconnect your MCP connection](#reconnect-your-mcp-connection)

## Back up `settings.json`

These blocks expect settings, backups, profiles and their parent folders to be ordinary files and folders, respectively, and stop on symlinks or special files.
With the user's OK, run this before the first settings write:

```bash
backup_cao_settings() {
  local backup
  unset BAK
  if ! SETTINGS="$(cao config path)" || [ -z "$SETTINGS" ]; then
    echo "cao config path failed or returned no path: stop and ask the user" >&2
    return 1
  fi
  [ -d "$(dirname "$SETTINGS")" ] && [ ! -L "$(dirname "$SETTINGS")" ] || { echo "check the settings parent: stop" >&2; return 1; }
  if [ -f "$SETTINGS" ] && [ ! -L "$SETTINGS" ]; then
    backup="$(mktemp "${SETTINGS}.bak.XXXXXXXX")" || {
      echo "could not allocate a private settings backup: stop" >&2
      return 1
    }
    if ! cp "$SETTINGS" "$backup"; then
      rm -f -- "$backup"
      echo "could not copy settings to the backup: stop" >&2
      return 1
    fi
    BAK="$backup"
    echo "settings.json at $SETTINGS: backup: $BAK"
  elif [ -e "$SETTINGS" ] || [ -L "$SETTINGS" ]; then echo "check the settings file: stop" >&2; return 1
  else
    backup="$(mktemp "${SETTINGS}.absent.XXXXXXXX")" || { echo "could not allocate a private absence marker: stop" >&2; return 1; }
    echo "no settings.json at $SETTINGS: absence marker: $backup"
  fi
}
backup_cao_settings
```

**What you should see:** `settings.json at <path>: backup: <backup path>` or `no settings.json at <path>: absence marker: <marker path>`.
On error, stop. Keep the printed backup or marker until the user decides against rollback.
With their OK, delete only that artifact and verify its exact path is absent.

**For Undo,** first capture the exact stop and start actions using
[Restart the server and wait for `/health`](#restart-the-server-and-wait-for-health).
Show the plan to the user and obtain their approval **before stopping it**. Use
separate stop and start actions so the settings can be restored between them. If the
guide's Undo leaves the server stopped, include that outcome in the plan. If the server
is already stopped and there is no approved plan, stop and ask the operator before
changing settings. After the approved stop, run the Bash block with the artifact path printed by backup.
Never use a path from memory. Remove settings only for a recorded absence.
If the guide offers key-only Undo and the user chooses it, use that procedure instead of whole-file Undo.
Before whole-file Undo, stop and ask unless the operator gives the required confirmations:

1. For every whole-file Undo, confirm that this run produced the printed artifact.
2. To remove a present settings file, also confirm this run created it and it has no later changes.

```bash
(
ARTIFACT='<backup or absence marker path printed by the backup step>'
if ! [[ "$ARTIFACT" =~ ^(.+)\.(bak|absent)\.[A-Za-z0-9]{8}$ && -f "$ARTIFACT" && ! -L "$ARTIFACT" ]]; then
  echo "check the printed settings artifact: stop" >&2
  exit 1
fi
WAS="${BASH_REMATCH[1]}"
KIND="${BASH_REMATCH[2]}"
if ! SETTINGS="$(cao config path)" || [ "$SETTINGS" != "$WAS" ]; then
  echo "settings path does not match the backup record: stop" >&2
  exit 1
fi
PARENT="$(dirname "$SETTINGS")"
if [[ ! -d "$PARENT" || -L "$PARENT" || -L "$SETTINGS" || ( -e "$SETTINGS" && ! -f "$SETTINGS" ) ]]; then
  echo "check the settings path: stop" >&2
  exit 1
fi
if [ "$KIND" = bak ]; then
  cp -- "$ARTIFACT" "$SETTINGS" && [ -f "$SETTINGS" ] && echo "restored settings.json at $SETTINGS"
elif [ -s "$ARTIFACT" ]; then
  echo "check the empty settings absence marker: stop" >&2
  exit 1
elif [ -f "$SETTINGS" ]; then
  rm -- "$SETTINGS" && echo "removed settings.json at $SETTINGS"
else
  echo "no settings.json at $SETTINGS: nothing to remove"
fi
)
```

After restoring or removing the file, use the approved start action and run the
restart checks below. This is a restart after a stop. Use the recorded plan even
though the port is currently idle. Once health passes, verify the restored settings
through the relevant server API, such as `GET /settings/memory`. `cao config path`
reflects this shell's home. If the API disagrees, ask the operator to confirm which
CAO home the restarted server uses.

If the approved Undo plan leaves the server stopped, check the restored file locally
and skip the start and API checks.

## Find the server's Python

Run these checks in Bash with `python3`, `curl`, `lsof`, `ps` and `cao` available.
The stopped-server fallback also requires `uv`. Use absolute paths without spaces
for the launched `cao-server` entry point and its Python interpreter. If the current
launch uses another form, stop and ask the operator to confirm a launch with
supported paths before retrying.

**Optional variant for a guide that runs its own disposable instance.** Before
running the same block, set `CAO_DISCOVERY_MODE=disposable` in the guide's private
shell. Set `CAO_GUIDE_PORT` to the port agreed with the user, `CAO_GUIDE_PID` to
the PID recorded at launch and `CAO_GUIDE_DIR` to the private directory containing
the server's Python environment. Start the server using its absolute path.
`CAO_API_PORT` must equal the agreed port. Set `CAO_ALLOW_DEFAULT_PORT=yes`
only if the user explicitly agreed to use port 9889 for this disposable instance.

```bash
find_cao_python() {
  unset CAO_PY
  local tool mode private_dir candidate details probe_status
  for tool in python3 curl lsof ps cao; do
    command -v "$tool" >/dev/null || { echo "missing $tool: stop and ask" >&2; return 1; }
  done
  mode="${CAO_DISCOVERY_MODE:-normal}"
  private_dir=""
  case "$mode" in
    normal) PORT="${CAO_API_PORT:-9889}" ;;
    disposable)
      PORT="${CAO_API_PORT:-}"
      if [ "$PORT" = 9889 ] && [ "${CAO_ALLOW_DEFAULT_PORT:-}" != yes ]; then
        echo "default port 9889 requires explicit agreement: stop" >&2
        return 1
      fi
      if [ "$PORT" != "${CAO_GUIDE_PORT:-}" ]; then
        echo "CAO_API_PORT does not match the agreed port: stop" >&2
        return 1
      fi
      if [ -z "${CAO_GUIDE_DIR:-}" ]; then
        echo "set CAO_GUIDE_DIR to the private instance directory: stop" >&2
        return 1
      fi
      private_dir="$(cd -P -- "$CAO_GUIDE_DIR" && pwd -P)" || return 1
      ;;
    *) echo "unknown CAO discovery mode: stop" >&2; return 1 ;;
  esac
  if [[ ! "$PORT" =~ ^[1-9][0-9]{0,4}$ ]] || [ "$PORT" -gt 65535 ]; then
    echo "select a valid CAO port: stop" >&2
    return 1
  fi

  PID="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t || true)"
  if [ "$mode" = disposable ] && { [ -z "$PID" ] || [ "$PID" != "${CAO_GUIDE_PID:-}" ]; }; then
    echo "listener PID does not match the guide's recorded PID: stop" >&2
    return 1
  fi

  if [ -n "$PID" ]; then
    if [[ ! "$PID" =~ ^[1-9][0-9]*$ ]]; then
      echo "expected exactly one listener PID: stop and ask" >&2
      return 1
    fi
    if ! (
      set -o pipefail
      curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" |
        python3 -c 'import json, sys; data = json.load(sys.stdin); sys.exit(data.get("status") != "ok" or data.get("service") != "cli-agent-orchestrator")' 2>/dev/null
    ); then
      echo "/health did not identify a healthy CAO server on port $PORT: stop" >&2
      return 1
    fi
    candidate="$(python3 - "$PID" "$private_dir" <<'PY'
import os
from pathlib import Path
import re
import subprocess
import sys

pid, private_dir = sys.argv[1:]
try:
    args = subprocess.check_output(["ps", "-o", "args=", "-p", pid], text=True).split()
    program = Path(args[0])
    interpreter_form = re.fullmatch(r"python(?:[0-9.]+)?", program.name, re.IGNORECASE)
    entry = Path(args[1]) if interpreter_form else program
    if not entry.is_absolute() or entry.name != "cao-server":
        raise ValueError
    entry = entry.resolve(strict=True)
    if entry.name != "cao-server" or not entry.is_file() or not os.access(entry, os.X_OK):
        raise ValueError
except (IndexError, OSError, RuntimeError, ValueError, subprocess.CalledProcessError):
    raise SystemExit("could not confirm the listener's cao-server entry point: stop")

private = Path(private_dir) if private_dir else None
if private and not entry.is_relative_to(private):
    raise SystemExit("cao-server entry point is outside the guide's private directory: stop")

try:
    if not interpreter_form or ".framework" in str(program) or program.name == "Python":
        # A macOS framework process can show its launcher instead of the venv path.
        with entry.open("rb") as script:
            shebang = script.readline(4096).decode().strip()
        if not shebang.startswith("#!"):
            raise ValueError
        program = Path(shebang[2:].strip())
    if not program.is_absolute() or not program.is_file() or not os.access(program, os.X_OK):
        raise ValueError
    # Keep the venv interpreter name even when it symlinks to the base Python.
    program = program.parent.resolve(strict=True) / program.name
except (OSError, RuntimeError, ValueError):
    raise SystemExit("could not confirm the listener's Python path: stop")

if private and not program.is_relative_to(private):
    raise SystemExit("listener's Python is outside the guide's private directory: stop")
print(program)
PY
)" || return 1
  else
    probe_status=0
    curl -s --max-time 2 "http://127.0.0.1:${PORT}/health" >/dev/null || probe_status=$?
    if [ "$probe_status" -ne 7 ]; then
      echo "lsof sees no PID and the connection was not refused: stop and ask the operator" >&2
      return 1
    fi
    command -v uv >/dev/null || { echo "missing uv for the stopped-server fallback: stop" >&2; return 1; }
    local tool_dir
    tool_dir="$(uv tool dir)" || return 1
    candidate="$tool_dir/cli-agent-orchestrator/bin/python"
  fi

  details="$("$candidate" - "$private_dir" "$(command -v cao)" "$candidate" <<'PY'
from pathlib import Path
import sys

private, cli_path, interpreter = sys.argv[1:]
if private and not Path(sys.prefix).resolve().is_relative_to(private):
    raise SystemExit("Python environment is outside the guide's private directory: stop")
try:
    user_cli = Path(cli_path).resolve(strict=True)
    server_cli = (Path(interpreter).parent / "cao").resolve(strict=True)
    if not user_cli.samefile(server_cli):
        raise ValueError
    import cli_agent_orchestrator as c
except (ImportError, OSError, RuntimeError, ValueError):
    raise SystemExit("could not match the cao CLI and server's Python: stop")
print(sys.prefix)
print(c.__file__)
print(user_cli)
print(server_cli)
PY
)" || return 1
  CAO_PY="$candidate"
  if [ -z "$PID" ]; then
    echo "no cao-server on port $PORT: using the uv tool path, unconfirmed"
  else
    printf 'CAO /health verified on port %s\n' "$PORT"
  fi
  if [ "$mode" = disposable ]; then
    printf 'private listener confirmed at PID %s; Python: %s\n' "$PID" "$CAO_PY"
  fi
  printf '%s\n' "$details"
}
find_cao_python
```

**What you should see:** with a listener, discovery prints `CAO /health verified on port <port>`
after verifying the health response. The disposable variant also prints
`private listener confirmed`. The last two lines resolve to the same executable.
The normal variant reports the uv tool path as unconfirmed only after a failed
connection (curl exit 7). Any HTTP response means a listener is present. A failed
check returns nonzero and leaves `CAO_PY` unset.

If the server was running, the operator can inspect `ps -o args= -p "$PID"` locally
to identify the listener. Keep the unfiltered process line local. Report the PID,
verified executable path or comparison result. Find out whether a foreground terminal,
background process, `launchd`, `systemd` or a container started it. Use that launcher
for a restart.

## Check an add-on is in uv's receipt

An add-on (a decider, an event plugin, an extra such as `otel` or `agui`) must be recorded
in uv's install receipt, but `recorded` alone does not guarantee it survives a reinstall.
Something added with `uv pip install` loads until the next upgrade or reinstall, and then
it's silently gone. Check the install-kind table in [Updating CAO](../updating.md): for pinned
PyPI installs, `cao update` carries recorded add-ons or stops before uv runs; the reinstall
commands printed for local installs can still drop them.

First, check the server runs from CAO's `uv tool` environment, which is the common case:

```bash
[ "$("$CAO_PY" -c 'import sys; print(sys.prefix)')" = "$(uv tool dir)/cli-agent-orchestrator" ] \
  && echo "uv tool venv: the receipt applies" || echo "NOT the uv tool venv: stop and ask the user"
```

If it's another environment (a source checkout's `.venv`, pipx, a plain venv), there's no
receipt: ask the user how it's managed, and install only the way they say.

Then print the receipt's requirements and the names (never values) of index options. The
`user:password@` part of a URL and any query string other than a lone `rev=<ref>` are hidden.
Stop and ask before copying receipt output anywhere:

```bash
"$CAO_PY" - "$(uv tool dir)/cli-agent-orchestrator/uv-receipt.toml" <<'EOF'
import re, sys, tomllib
with open(sys.argv[1], "rb") as f:
    tool = tomllib.load(f)["tool"]
requirements = tool["requirements"]
for entry in requirements:
    print({k: re.sub(r"\?(?!rev=[^&#]+(?:#|$))[^#]*", "?<redacted>",
                     re.sub(r"//[^/@]*@", "//<redacted>@", v)) if isinstance(v, str) else v
           for k, v in entry.items()})
index_options = ("index", "index-url", "extra-index-url", "find-links", "no-index")
print("index options present:", [key for key in index_options if key in tool.get("options", {})])
EOF
```

**What you should see:** one line per requirement, such as
`{'name': 'cli-agent-orchestrator', 'git': 'https://github.com/awslabs/cli-agent-orchestrator.git'}`.
An extra is recorded on the `cli-agent-orchestrator` line; a package added with `--with` gets a
line of its own. `index options present: []` means no index options were found; if any option
name appears, stop: the reinstall is the user's to run because those settings would not be
reused. Don't `cat` the receipt: a source URL can
carry a credential. If any line shows `<redacted>`, stop: a reinstall that copies that source
is the user's to run, because you can't copy it.

To check one add-on by name, without printing anything else:

```bash
ADDON='<package or extra name>'
grep -q "\"$ADDON\"" "$(uv tool dir)/cli-agent-orchestrator/uv-receipt.toml" \
  && echo "recorded" || echo "NOT recorded"
```

**What you should see:** `recorded` if the receipt lists it, `NOT recorded` if it does not.
Recording is necessary but not sufficient for an update to preserve it; check the install
kind above. Run this again after every `cao update` or reinstall, and tell the user to do the
same.

## Restart the server and wait for `/health`

Most opt-in features are read only when `cao-server` starts. A restart affects every live
session. Before requesting approval, have the operator confirm the original launcher,
its working directory and applicable overrides locally. Record the exact stop and start
actions for that launcher, with the actual PID, label, unit or container name. Use the
process line only to confirm the listener. Stop if the original invocation cannot be
established. Keep the original plan for Undo and show the user the actions with any
secret values removed.

- For a foreground terminal, record Ctrl-C in the terminal that owns the process and
  the operator-confirmed start command, including any wrapper, working directory
  and launch overrides.
- For an unmanaged background process, record `kill -TERM <listener PID>` and the
  original start command, working directory and any redirection. Confirm the PID
  still owns the port before stopping it and wait for it to exit before starting it again.
- For `launchd`, record `launchctl kickstart -k gui/$(id -u)/<label>` for a GUI job
  or the actual domain and label of the job. The `-k` flag stops the existing process
  and starts the job again in one command. For a restore that needs to happen while the
  server is stopped, have the operator confirm separate stop and start actions for
  that job.
- For `systemd`, record `systemctl stop <unit>` and `systemctl start <unit>`
  with the exact unit name. Include `--user` in both commands for a user unit.
- For a container, record the commands its launcher uses to stop and start that
  container, including the container or service name and any project arguments.

For an existing server, show the stop and start plan and obtain approval before
stopping it. If you already stopped it under an approved Undo plan, use that plan's
start action after restoring the settings. On a first start with no previous server
to restore, confirm and approve just the start command. A plain uv tool install can
start `"$(dirname "$CAO_PY")/cao-server"` in a foreground terminal.

Find the process by its port, never by matching command-line text: your own shell can match that
text too. Use Bash and make sure `python3`, `curl`, `lsof` and `ps` are available.
After the approved start, the block waits for the server, trying once a second: about
30 s if nothing listens, or up to about 90 s if a server accepts the connection but never
answers. Don't replace it with a fixed `sleep`.

```bash
wait_for_cao_health() {
  local tool UP i program entry
  for tool in python3 curl lsof ps; do
    command -v "$tool" >/dev/null || { echo "missing $tool: stop and ask" >&2; return 1; }
  done
  PORT="${CAO_API_PORT:-9889}"
  UP=""
  for i in $(seq 1 30); do
    if curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" >/dev/null; then UP=1; break; fi
    sleep 1
  done
  if [ -z "$UP" ]; then
    echo "no answer on port $PORT after 30 tries: stop and report" >&2
    return 1
  fi
  if ! (
    set -o pipefail
    curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" |
      python3 -c 'import json, sys; data = json.load(sys.stdin); sys.exit(data.get("status") != "ok" or data.get("service") != "cli-agent-orchestrator")' 2>/dev/null
  ); then
    echo "/health did not identify a healthy CAO server on port $PORT: stop" >&2
    return 1
  fi
  PID="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t || true)"
  if [[ ! "$PID" =~ ^[1-9][0-9]*$ ]] ||
     ! read -r program entry _ < <(ps -o args= -p "$PID" 2>/dev/null); then
    echo "could not confirm one listener PID: stop and ask" >&2
    return 1
  fi
  case "${program##*/}" in
    python|python[0-9]*|Python) program="$entry" ;;
  esac
  if [[ "$program" != /*/cao-server ]] || [ ! -x "$program" ]; then
    echo "could not confirm the listener's cao-server entry point: stop and check the paths in Find the server's Python" >&2
    return 1
  fi
  echo "server answers"
  ps -o pid,lstart,etime -p "$PID"
}
wait_for_cao_health
```

**What you should see:** `server answers` and a start time after your change. Any failed
check returns nonzero. For a restart, the operator compares the new process arguments
with the earlier process line locally and confirms the listener matches the approved
plan. For a first start, run the Python discovery block and confirm any previously
unconfirmed interpreter. Share the verification result and keep raw process arguments
local. Continue with the guide's feature check once the listener is verified.

## Reconnect your MCP connection

Your own MCP connection doesn't refresh on its own. The CAO MCP server is a separate process
that reads settings when it starts, so a tool that a setting turns on only shows up in a
connection opened after the change.

- In Claude Code, run `/mcp` and reconnect the CAO server.
- In other providers, restart the agent's terminal.

**What you should see:** the tool the guide names is in your tool list. If it isn't, check the
setting the guide wrote, then reconnect again. Tell other connected agents that they keep their
old tool list until they reconnect too.
