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

**Never print secrets.** None of these read a process's environment, print a variable's value
or `cat` a file that can hold a credential. Keep it that way when you adapt them.

- [Back up `settings.json`](#back-up-settingsjson), and restore it
- [Find the server's Python](#find-the-servers-python), and check the `cao` on `PATH` is its CLI
- [Check an add-on is in uv's receipt](#check-an-add-on-is-in-uvs-receipt), before and
  after updating or reinstalling CAO
- [Restart the server and wait for `/health`](#restart-the-server-and-wait-for-health)
- [Reconnect your MCP connection](#reconnect-your-mcp-connection)

## Back up `settings.json`

Do this before the first settings write:

```bash
backup_cao_settings() {
  if ! SETTINGS="$(cao config path)" || [ -z "$SETTINGS" ]; then
    echo "cao config path failed or returned no path: stop and ask the user" >&2
    return 1
  fi
  if [ -f "$SETTINGS" ]; then
    BAK="$SETTINGS.bak.$(date +%s)"
    cp "$SETTINGS" "$BAK" && echo "settings.json at $SETTINGS: backup: $BAK"
  else
    echo "no settings.json at $SETTINGS: nothing to back up"
  fi
}
backup_cao_settings
```

**What you should see:** `settings.json at <path>: backup: <backup path>`, or
`no settings.json at <path>: nothing to back up`. If `cao config path` fails or returns no path,
stop here; do not proceed with setup. Keep the printed paths and the backup for the guide's
Undo, which uses the backup to restore the original settings. Only when the backup step
printed `no settings.json at <path>` may Undo remove the file at that same path. Keep the
backup until the user decides there will be no rollback. Then, with their OK, delete the
named backup, which is a plain copy of an operator-only file.

**To restore it,** stop the server first (this needs the user's OK), then:

```bash
WAS='<settings path printed by the backup step>'
BAK='<backup path printed by the backup step>'
if ! SETTINGS="$(cao config path)" || [ -z "$SETTINGS" ] || [ "$SETTINGS" != "$WAS" ]; then
  echo "settings path did not match $WAS: stop; nothing restored" >&2
else
  cp "$BAK" "$SETTINGS" && echo "restored settings.json at $SETTINGS"
fi
```

If the backup step instead printed `no settings.json at <path>: nothing to back up`, use
this block **instead of** the restore block, with that printed path:

```bash
WAS='<missing settings path printed by the backup step>'
if ! SETTINGS="$(cao config path)" || [ -z "$SETTINGS" ] || [ "$SETTINGS" != "$WAS" ]; then
  echo "settings path did not match $WAS: stop; nothing removed" >&2
elif [ -f "$SETTINGS" ]; then
  rm "$SETTINGS" && echo "removed settings.json at $SETTINGS"
else
  echo "no settings.json at $SETTINGS: nothing to remove"
fi
```

In either case, stop if the current path fails, is empty, or differs from the path printed
by the backup step; never use a path from memory alone.
After any settings write, check through the relevant server API that the server sees it
(for memory settings, `GET /settings/memory`):
`cao config path` only reflects this shell, not the server's `CAO_HOME_DIR`. Ask the user
whether the server was started with `CAO_HOME_DIR` if the API disagrees.

Then start the server again and run the restart checks below.

## Find the server's Python

Every later check runs in the Python interpreter the running `cao-server` really uses, not in a
guessed path and not in your own virtual environment. Take it from the process listening on the
CAO port. Read only the process's command line, never its environment:

```bash
PORT="${CAO_API_PORT:-9889}"
PID="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t | head -n 1)"
if [ -n "$PID" ]; then
  ps -o args= -p "$PID"   # e.g. /path/to/venv/bin/python3 /path/to/cao-server
  CAO_PY="$(ps -o args= -p "$PID" | awk '{print $1}')"
  "$CAO_PY" -c 'import cli_agent_orchestrator' 2>/dev/null ||   # e.g. a macOS framework Python
    CAO_PY="$(head -n 1 "$(ps -o args= -p "$PID" | awk '{print $2}')" | sed 's/^#! *//')"
  if (
    set -o pipefail
    curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" |
      python3 -c 'import json, sys; sys.exit(json.load(sys.stdin).get("status") != "ok")' 2>/dev/null
  ); then
    printf '%s\n' '{"status":"ok"}'
  else
    echo "/health did not report status ok on port $PORT: stop and ask" >&2
  fi
elif curl -sf "http://127.0.0.1:${PORT}/health" >/dev/null; then
  echo "/health answers but lsof sees no listener: the server may run as another user: stop and ask"
else
  echo "no cao-server on port $PORT: using the uv tool path, unconfirmed"
  CAO_PY="$(uv tool dir)/cli-agent-orchestrator/bin/python"
fi
"$CAO_PY" -c 'import sys, cli_agent_orchestrator as c; print(sys.prefix); print(c.__file__)'
readlink -f "$(command -v cao)"; readlink -f "$(dirname "$CAO_PY")/cao"
```

**What you should see:** the import succeeds, and the last line prints the same path twice. That
means the `cao` on your `PATH` is that server's own CLI. If the paths differ, or a path has
spaces (which `awk` cuts), stop and ask. If no server was running, tell the user the path is a
guess until the restart checks confirm it.

When a listener was found, also expect the health check to print `{"status":"ok"}`.
Stop if that status is missing or the request fails.

Keep the `ps` line if a server was running: the restart checks compare against it.

**Find out how the server is started:** a foreground terminal, a background process, `launchd`
or a container. The `ps` line above helps. A restart has to use the same way, and CAO won't
start a server for you. Ask the user if it isn't obvious.

**Optional variant for a guide that runs its own disposable instance.** Use this block
instead of the one above. In the guide's private shell, set `CAO_GUIDE_PORT` to the port
agreed with the user, `CAO_GUIDE_PID` to the PID recorded at launch, and `CAO_GUIDE_DIR`
to the guide's private directory containing the server's Python environment.
Start the server using its absolute path. `CAO_API_PORT` must already be set to the
agreed port. Set `CAO_ALLOW_DEFAULT_PORT=yes` only if the user explicitly agreed
to use port 9889 for this disposable instance.

```bash
find_disposable_cao_python() {
  CAO_PY=""
  PORT="${CAO_API_PORT:-}"
  case "$PORT" in
    ''|0*|*[!0-9]*) echo "set CAO_API_PORT to the agreed port: stop" >&2; return 1 ;;
  esac
  if [ "$PORT" = 9889 ] && [ "${CAO_ALLOW_DEFAULT_PORT:-}" != yes ]; then
    echo "default port 9889 requires explicit agreement: stop" >&2
    return 1
  fi
  if [ "${#PORT}" -gt 5 ] || [ "$PORT" -gt 65535 ] || [ "$PORT" != "${CAO_GUIDE_PORT:-}" ]; then
    echo "CAO_API_PORT does not match the agreed port: stop" >&2
    return 1
  fi
  PID="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t || true)"
  if [ -z "$PID" ] || [ "$PID" != "${CAO_GUIDE_PID:-}" ]; then
    echo "listener PID does not match the guide's recorded PID: stop" >&2
    return 1
  fi

  local private_dir args candidate candidate_dir script
  private_dir="$(cd -P -- "${CAO_GUIDE_DIR:?set CAO_GUIDE_DIR}" && pwd -P)" || return 1
  args="$(ps -o args= -p "$PID")" || return 1
  read -r candidate script _ <<< "$args"
  case "$candidate" in
    "$private_dir"/*) ;;
    *) # macOS can show the framework Python; use the private cao-server script's shebang.
      script="$(readlink -f -- "$script" 2>/dev/null || true)"
      case "$script" in
        "$private_dir"/*/cao-server)
          candidate="$(head -n 1 "$script" | sed -n 's/^#! *//p')"
          ;;
      esac
      ;;
  esac
  candidate_dir=""
  if [[ "$candidate" = /* ]]; then
    candidate_dir="$(cd -P -- "$(dirname "$candidate")" 2>/dev/null && pwd -P)" || candidate_dir=""
  fi
  case "$candidate_dir" in
    "$private_dir"/*) ;;
    *) echo "listener's Python is outside the guide's private directory: stop" >&2; return 1 ;;
  esac

  if ! (
    set -o pipefail
    curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" |
      python3 -c 'import json, sys; sys.exit(json.load(sys.stdin).get("status") != "ok")' 2>/dev/null
  ); then
    echo "/health did not report status ok on port $PORT: stop" >&2
    return 1
  fi
  printf '%s\n' "$args" '{"status":"ok"}'
  "$candidate" - "$private_dir" <<'PY' || return 1
from pathlib import Path
import sys

if not Path(sys.prefix).resolve().is_relative_to(sys.argv[1]):
    raise SystemExit("listener's Python environment is outside the guide's private directory: stop")
import cli_agent_orchestrator as c
print(sys.prefix)
print(c.__file__)
PY
  if [ ! "$(command -v cao)" -ef "$candidate_dir/cao" ]; then
    echo "cao on PATH is outside the listener's Python environment: stop" >&2
    return 1
  fi
  CAO_PY="$candidate"
  printf 'private listener confirmed at PID %s; Python: %s\n' "$PID" "$CAO_PY"
}
find_disposable_cao_python
```

Expect the recorded process, the health status `{"status":"ok"}`, and
`private listener confirmed`. Keep the `ps` line for restart and use this block
again after recording the new PID. Stop if any check fails or if a path contains
spaces and cannot be read from the command line.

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
session. Before asking for the user's OK, record the exact stop and start commands for
the launcher that owns the listener. Fill in the actual PID, label, unit or container
name and record any launch flags or working directory the restart needs.

- For a foreground terminal, record Ctrl-C in the terminal that owns the process and
  the exact start command from the `ps` line, including where it was run.
- For an unmanaged background process, record `kill -TERM <listener PID>` and the
  original start command, working directory and any redirection. Confirm the PID
  still owns the port before stopping it and wait for it to exit before starting it again.
- For `launchd`, record `launchctl kickstart -k gui/$(id -u)/<label>` for a GUI job
  or the actual domain and label of the job. The `-k` flag stops the existing process
  and starts the job again in one command.
- For `systemd`, record `systemctl stop <unit>` and `systemctl start <unit>`
  with the exact unit name. Include `--user` in both commands for a user unit.
- For a container, record the commands its launcher uses to stop and start that
  container, including the container or service name and any project arguments.

If no server was running, confirm the start command with the user. A plain uv tool
install can start `"$(dirname "$CAO_PY")/cao-server"` in a foreground terminal.
Show the recorded plan with the consent request and run it only after the user agrees.
Keep the original launch command and working directory for Undo. If any command
contains a secret, the operator keeps it local and reports the plan without that value.

Find the process by its port, never by matching command-line text: your own shell can match that
text too. Then check the restart. The block waits for the server, trying once a second: about
30 s if nothing listens, or up to about 90 s if a server accepts the connection but never
answers. Don't replace it with a fixed `sleep`.

```bash
PORT="${CAO_API_PORT:-9889}"
UP=""
for i in $(seq 1 30); do
  if curl -sf --max-time 2 "http://127.0.0.1:${PORT}/health" >/dev/null; then UP=1; break; fi
  sleep 1
done
if [ -n "$UP" ]; then
  echo "server answers"
  PID="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t | head -n 1)"
  ps -o pid,lstart,etime -p "$PID"                   # the start time must be after your change
  ps -o args= -p "$PID"                              # compare with the earlier ps line, if any
else
  echo "no answer on port $PORT after 30 tries: stop and report"
fi
```

**What you should see:** `server answers` and a start time after your change. If a server was
running before, expect the same `ps` line. If none was running, inspect the new `ps` line:
its Python interpreter must be `"$CAO_PY"`, or, for a `cao-server` executable, its shebang
must resolve to `"$CAO_PY"`. If you cannot establish the match, stop and ask rather than
claiming the guessed interpreter is confirmed. If it prints `no answer`, stop and report it.

When there was an earlier `ps` line, compare with it, not with `"$CAO_PY"`: when
that snippet used the shebang fallback, the two differ even after a correct restart. A matching
line means the server still runs the Python you installed into. The guide then says what
proves the feature loaded; a log line that only echoes your settings isn't proof.

## Reconnect your MCP connection

Your own MCP connection doesn't refresh on its own. The CAO MCP server is a separate process
that reads settings when it starts, so a tool that a setting turns on only shows up in a
connection opened after the change.

- In Claude Code, run `/mcp` and reconnect the CAO server.
- In other providers, restart the agent's terminal.

**What you should see:** the tool the guide names is in your tool list. If it isn't, check the
setting the guide wrote, then reconnect again. Tell other connected agents that they keep their
old tool list until they reconnect too.
