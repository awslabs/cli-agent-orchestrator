# CAO feature map

## Why this exists

Coding agents copy what they see and guess what things are called. CAO has many
moving parts: 14 real providers plus a mock one (`ProviderType`, `models/provider.py:4-22`),
three terminal backends (`tmux`, `herdr`, `herdr-app`; `backends/factory.py:27-107`), sessions,
terminals, an inbox, workflows and memory. The facts about how to check each part are
spread across `docs/`, test files, skills and PR threads. Some of the most useful facts
are the traps: a status that reads one thing while the screen shows another.

This map gives agents (and the people who steer them) shared names and a runnable check
for each area. It also lets a review ask "show me the evidence from the Drive step"
instead of reading a large diff and trusting it.

## How to read it

Each area is one short file, and each file answers the same four questions:

1. **What exists:** the pieces of the area, by the names everyone should use.
2. **How a user reaches it:** the CLI command, API route, UI screen or setting.
3. **How to drive it:** commands an agent can run to see it working, and the output to
   expect.
4. **What usually lies:** known traps, flaky spots and misleading signals, each written as
   symptom, then cause, then fix.

Open only the file for the area you changed. Each file links to the existing doc for
depth instead of copying it.

## Conventions

- Write full CAO command paths and their flags together in backticks or a Bash
  block. Write HTTP method and path together, with braces for route parameters.
  Use `fmap_run` for CAO and curl commands in server Drives. For curl, use
  `$fmap_url` or `${fmap_url}` for the server and give a separate `-X METHOD` when
  the route uses a method other than GET. The test checks these forms.
  Put sample output in a `text` block.
- Commands assume a fresh install and the scratch server below where a server is needed.
- Sample output is illustrative, reformatted and abbreviated with `…`. Ids such as
  `cao-<id>` and `<terminal-id>` stand for the random ids CAO prints.
- A "what usually lies" item cites the code or doc that backs it (`path:line` on the
  commit the entry was last checked against). An item that could not be checked against
  code, a doc or a run says "unverified", so a reader knows to check it before relying on it.

Run server Drives from the repository root with CAO and tmux on PATH. Paste the setup
and the Drive block into the same Bash shell. If your tool opens a new shell
for each command, send both complete blocks in one command. The exit trap stops
the scratch server and its tmux socket. You can also run `fmap_stop` when done.

```bash
fmap_ready() {
    [ -n "${fmap_root:-}" ] && [ -d "$fmap_root/tmux" ] &&
        [ -n "${fmap_server_pid:-}" ] && kill -0 "$fmap_server_pid" 2>/dev/null &&
        grep -sFq "Uvicorn running on $fmap_url" "$fmap_root/server.log"
}

fmap_run() {
    if ! fmap_ready; then
        echo "Run the feature-map scratch setup in this same Bash shell first." >&2
        return 1
    fi
    "${fmap_env[@]}" "$@"
}

fmap_stop() {
    [ -n "${fmap_root:-}" ] || return 0
    if [ -n "${fmap_server_pid:-}" ]; then
        kill "$fmap_server_pid" 2>/dev/null || true
        wait "$fmap_server_pid" 2>/dev/null || true
    fi
    tmux -S "$fmap_socket" kill-server 2>/dev/null || true
    [ ! -d "$fmap_root" ] || rm -r -- "$fmap_root"
    unset fmap_root fmap_server_pid fmap_socket fmap_url fmap_env
    trap - EXIT
}

fmap_start() {
    if [ -n "${fmap_root:-}" ]; then
        echo "Run fmap_stop before starting another scratch server." >&2
        return 1
    fi
    local fmap_port fmap_attempt
    fmap_port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])') || return 1
    fmap_root=$(mktemp -d) || return 1
    fmap_url="http://127.0.0.1:$fmap_port"
    fmap_socket="$fmap_root/tmux/tmux-$(id -u)/default"
    trap fmap_stop EXIT
    mkdir -p "$fmap_root/tmux" || return 1
    fmap_env=(env -i "PATH=$PWD/test/providers/fixtures/bin:$PATH"
        CAO_API_HOST=127.0.0.1 "CAO_API_PORT=$fmap_port" CAO_TERMINAL_BACKEND=tmux
        "CAO_HOME_DIR=$fmap_root/cao" "TMUX_TMPDIR=$fmap_root/tmux")
    "${fmap_env[@]}" cao init || return 1
    "${fmap_env[@]}" cao-server --host 127.0.0.1 --port "$fmap_port" --terminal tmux >"$fmap_root/server.log" 2>&1 &
    fmap_server_pid=$!
    for fmap_attempt in {1..50}; do
        fmap_ready && return 0
        kill -0 "$fmap_server_pid" 2>/dev/null || break
        sleep 0.2
    done
    cat "$fmap_root/server.log"
    return 1
}

fmap_start
```

Use an installed, authenticated provider only when a walkthrough calls for one.
The mock provider exercises the terminal and server paths without a model login.
Use backends' dedicated guides for Herdr and Herdr app isolation.

## The update rule

A PR that changes an area's behaviour updates that area's entry in the same PR.
Otherwise the map goes stale and starts to lie, which is worse than no map.

The map describes the product as it is today. It shares no data with a status page or
a roadmap.

## Sweep order

To answer "did we break anything broadly?", walk the areas in this order: the basics
first, then sessions and delegation, then the rest, and finally an end-to-end journey.

| # | Area | Covers | File |
|---|---|---|---|
| 1 | server-and-health | `cao-server`, `cao init`, `cao info`, `GET /health` | [server-and-health.md](server-and-health.md) |
| 2 | backends | tmux, herdr and herdr-app | [backends.md](backends.md) |
| 3 | providers | the `ProviderType` values and `mock_cli` | [providers.md](providers.md) |
| 4 | [sessions-and-terminals](sessions-and-terminals.md) | `cao launch`, `cao session`, `cao terminal`, `/sessions`, `/terminals/{id}` | [Drive](sessions-and-terminals.md#how-to-drive-it) |
| 5 | [delegation-and-inbox](delegation-and-inbox.md) | handoff, assign, `send_message`, inbox delivery | [Drive](delegation-and-inbox.md#how-to-drive-it) |
| 6 | [profiles-and-install](profiles-and-install.md) | `cao profile`, `cao install` | [Drive](profiles-and-install.md#how-to-drive-it) |
| 7 | tool-restrictions-and-security | | to come |
| 8 | [workflows](workflows.md) | `cao workflow` | [Drive](workflows.md#how-to-drive-it) |
| 9 | [flows-and-schedule](flows-and-schedule.md) | `cao schedule`, `/flows` | [Drive](flows-and-schedule.md#how-to-drive-it) |
| 10 | memory-and-graph | `cao memory`, the vault, worker briefing | [memory-and-graph.md](memory-and-graph.md) |
| 11 | [ephemeral-agents](ephemeral-agents.md) | `create_ephemeral_agent`, `POST /ephemeral-agents`, `ephemeral.*` | [Drive](ephemeral-agents.md#how-to-drive-it) |
| 12 | [agent-plugins-and-skills](agent-plugins-and-skills.md) | `cao skills`, `cao plugin` | [Drive](agent-plugins-and-skills.md#how-to-drive-it) |
| 13 | fleet-and-remote | `cao fleet`, `cao worker` | to come |
| 14 | [web-ui-tui-and-ag-ui](web-ui-tui-and-ag-ui.md) | phone agent screen, `/terminals/{id}/answer` | [Drive](web-ui-tui-and-ag-ui.md#how-to-drive-it) |
| 15 | decisions | `cao decisions` | to come |
| 16 | mcp-server-and-apps | `cao mcp-server` | to come |
| 17 | ci-risk-label | Informational classification of PR changed paths | [ci-risk-label.md](ci-risk-label.md) |
| 18 | journeys | end-to-end paths across areas: launch, delegate, get the result back | to come |
| 19 | [updating](updating.md) | `cao update` and uv install receipts | [Drive](updating.md#how-to-drive-it) |
| 20 | [outward-actions](outward-actions.md) | `cao act check`, `cao act propose` | [Drive](outward-actions.md#how-to-drive-it) |
| 21 | [telemetry](telemetry.md) | `cao-telemetry-receiver` | [Drive](telemetry.md#how-to-drive-it) |

## Adding an entry

Copy the four headings from an existing file. Run the Drive commands and summarize
the key expected values after the block. For each "what usually lies" item, cite the code or doc that
backs it, or mark it "unverified". Then add the file to the table
above.
