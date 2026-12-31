# Mistral Vibe Provider

CAO supports [Mistral Vibe](https://github.com/mistralai/mistral-vibe) through the
provider name `vibe`. CAO starts the user's normal interactive Vibe and adds only
CAO's agent instructions, the profile's MCP servers and a session store for each
terminal.

## Prerequisites

- Mistral Vibe 3.2 on `PATH` (`vibe --version`); verified on 3.2.0
- A working Vibe setup: run `vibe` once in a normal terminal (`vibe --setup`
  sets the API key) and check that it answers
- tmux, required by CAO's terminal backend

CAO does not install Vibe and does not change `~/.vibe`.

## Quick start

In one terminal, install the profile and start the server. `uv run cao-server`
runs in the foreground, so leave it running:

```bash
cao install developer --provider vibe
uv run cao-server
```

In a second terminal, launch the agent:

```bash
cao launch --agents developer --provider vibe
```

[`examples/basics/cross-provider/developer_vibe.md`](../examples/basics/cross-provider/developer_vibe.md)
is the built-in `developer` profile with `provider: vibe`. A supervisor on any
provider reaches it by name, for example with `handoff` and
`agent_profile: developer_vibe`:

```bash
cao install examples/basics/cross-provider/developer_vibe.md
cao launch --agents code_supervisor --provider claude_code
```

`--auto-approve` on `cao launch` skips CAO's workspace confirmation only.

### Model and thinking level

The `--model` value on `cao agent` worker commands (`assign` or `handoff`),
else the profile's `model` field, goes to `vibe --model`. Use a model alias
from your Vibe configuration. With neither value, Vibe uses its `active_model`.

When a launch plan carries a reasoning effort (`low`, `medium` or `high`), CAO
passes it to `vibe --thinking`; other Vibe thinking levels come from your
Vibe configuration. A plain `cao launch` passes no effort.

## What CAO adds to Vibe

The launch line has this form:

```bash
VIBE_EXPERIMENTAL_ENABLE_TAB_STATUS=true \
VIBE_SESSION_LOGGING__ENABLED=true \
VIBE_SESSION_LOGGING__SAVE_DIR=<CAO_HOME_DIR>/logs/vibe/<terminal-id>/sessions \
VIBE_AGENT_PATHS='["<CAO_HOME_DIR>/tmp/vibe/<terminal-id>/agents"]' \
VIBE_MCP_SERVERS="$(cat <CAO_HOME_DIR>/tmp/vibe/<terminal-id>/mcp.json)" \
vibe --trust --auto-approve [--model <alias>] [--thinking <level>] --agent cao-<terminal-id>
```

- `--trust` trusts the working directory for this run only, so Vibe does not
  ask about the folder.
- `--auto-approve` runs tool calls without a prompt (see
  [Tool restrictions](#tool-restrictions-and-approvals)).
- `--agent cao-<terminal-id>` selects the agent file that CAO writes for the
  terminal. Its `instructions` hold the profile's system prompt, the skill
  catalog and, for a restricted profile, CAO's security prompt. Vibe adds them to
  its own system prompt, so `~/.vibe/AGENTS.md` and the project context stay in
  use.
- `VIBE_EXPERIMENTAL_ENABLE_TAB_STATUS` turns on the status reports that CAO
  reads (see [Status](#status)).
- The session store moves into the terminal's directory under the CAO logs,
  where CAO reads the answers (see [Output](#output)).
- `VIBE_MCP_SERVERS` adds the profile's MCP servers. The shell reads the file
  when the line runs, so server `env` values stay out of the shell history.

Everything else comes from your normal Vibe setup: `config.toml`, API keys,
`hooks.toml`, `AGENTS.md`, trusted folders, tools and skills. Your hooks also
run for CAO workers.

| Path under `CAO_HOME_DIR` | Content | When the terminal is deleted |
| --- | --- | --- |
| `tmp/vibe/<terminal-id>/agents/cao-<terminal-id>.toml` | Agent instructions (mode `0600`) | Deleted |
| `tmp/vibe/<terminal-id>/mcp.json` | MCP servers with their `env` (mode `0600`) | Deleted |
| `logs/vibe/<terminal-id>/sessions/` | Vibe session store, the agent's chat (mode `0700`) | Kept. CAO's retention sweep at `cao-server` start deletes `logs/vibe/<terminal-id>/` once the terminal record is gone and nothing in the directory changed for 14 days (`RETENTION_DAYS`) |
| `logs/vibe/<terminal-id>/mcp-descriptors/` | Vibe's cache of MCP tool descriptions for this terminal (no server `env`) | Kept; deleted with the session store by the same sweep |

CAO also deletes `tmp/vibe/<terminal-id>/` before it purges a stale terminal
record: in the retention sweep at `cao-server` start, and when a new session
reuses the session name. If that deletion fails, CAO keeps the record, so that
a later purge can try again.

## MCP servers and terminal identity

Each stdio server of the profile becomes a Vibe `mcp_servers` entry with
`command`, `args`, `env` and `cwd`. CAO sets `CAO_TERMINAL_ID` in the `env` of
every entry to the terminal's own id, replacing any value the profile gives it.
Only an entry that launches the bundled `cao-mcp-server` (judged by its command
and arguments, not by its name) also gets the address of the CAO server. For
such an entry, CAO adds each of `CAO_API_HOST`, `CAO_API_PORT` and
`CAO_HOME_DIR` that is set on `cao-server`, keeping any value the entry's own
`env` already sets, and resolves a bare `cao-mcp-server` command to the server
of the running CAO. So the CAO MCP server calls back the server that started
the worker.

Vibe merges this list with the servers in your `config.toml` by `name`. When
Vibe loads a server, it normalizes the name: it changes each character other
than `A-Z`, `a-z`, `0-9`, `_` and `-` to `_`, and it removes `_` and `-` at
the start and end. For example, `db.prod` becomes `db_prod`. Give the
profile's servers names that your own configuration does not use, also after
this normalization. A profile server whose normalized name is empty or the same
as another profile server's stops the launch with a `ProviderError`, while an
agent-plugin server whose normalized name is empty or already taken is left out
with a warning.

MCP servers of installed [agent plugins](agent-plugins.md) are added at launch
time, like the profile's own, even when the profile's `allowedTools` does not
name them (see [Tool restrictions](#tool-restrictions-and-approvals)). Vibe's
stdio entry has a `cwd` key, so an agent-plugin server's working directory is
passed as is.

Vibe gets stdio servers only. A profile `mcpServers` entry with a `url` and no
`command` stops the launch with a `ProviderError`. An agent-plugin `mcp.json`
entry with an HTTP or SSE transport is skipped with the finding
`mcp.transport_unsupported`, and the terminal still starts with the other
servers.

When a profile declares MCP servers, `initialize()` waits for Vibe to write
or touch their tool descriptors under `logs/vibe/<terminal-id>/mcp-descriptors/`
before sending the first message, avoiding Vibe's 2.5-second cold-discovery
timeout on the first turn. Each terminal has its own descriptor cache, so
discovery starts cold in every terminal and a parallel launch cannot end
another terminal's wait.

For agent-plugin MCP servers, `initialize()` does not wait: it checks them once
after any profile-server wait and logs one warning that names those not
registered yet.

## Tool restrictions and approvals

Vibe has no flag that takes CAO's tool vocabulary, so restrictions are
**prompt-only** for `vibe`. A restricted profile gets CAO's security prompt and
its allowed tools in the agent instructions, and Vibe runs every tool call
without a prompt. Do not use `vibe` for security-critical restricted work.

The same holds for the MCP servers of installed agent plugins: their stdio
servers are in `VIBE_MCP_SERVERS` even when `allowedTools` does not name them,
and `allowedTools` restricts them only through the prompt instructions.

If your configuration still makes Vibe show a permission dialog, the terminal
reads `WAITING_USER_ANSWER`. CAO holds inbox messages until you answer the
dialog in the terminal, because an Enter in the dialog would allow the tool call.

## Status

CAO reads Vibe's OSC 7501 reports (`ESC ] 7501 ; state=… ST`) from the raw
terminal output and keeps a report that is split across two reads. The screen
text is not read.

| Vibe `state` | CAO status |
| --- | --- |
| `idle` | `IDLE` |
| `working` | `PROCESSING` |
| `blocked` | `WAITING_USER_ANSWER` |
| `error` | `ERROR` |
| `done` | `COMPLETED` |
| no report yet | `UNKNOWN` |

When CAO sends a message, the status reads `PROCESSING` at once
(`assume_processing_on_dispatch`), because the last report belongs to the
previous turn and its `done` would read `COMPLETED`. What follows depends on
what ran when CAO sent the message:

- A message sent while a turn was already `working` or `blocked` gets no turn
  report of its own. It keeps that turn's status, and the turn's `done` reads
  `COMPLETED`.
- A message sent when no turn was running has no status of its own (the
  provider returns `UNKNOWN`) until Vibe reports `working`, `blocked` or
  `error`. CAO keeps the `PROCESSING` meanwhile, and the echo of the pasted
  text in the pane is no proof that Vibe took the message. If no such report
  arrives within 15 seconds, the message started no turn, for example because
  its Enter was swallowed. The status is then `ERROR`, also when the pane shows
  no new output (`status_recheck_on_empty_buffer`), so the previous turn's
  answer is never read as the answer to this message.

After a failed turn, Vibe reports `error` and still runs. CAO then types a
message from the web dashboard if all of the conditions below hold. The dashboard
asks for this with `allow_failed_turn=true` on `POST /terminals/<terminal-id>/input`,
and nothing else in CAO sets it. The parameter is for a person's direct send: an
agent-side caller must not set it. CAO cannot check that: any client with write
scope can set it. With an `orchestration_type` or a `sender_id` it has no effect.

- The latest report is `error` with `app=vibe`, and CAO received it after it
  finished starting the CLI, or after the last `cao-server` restart. A
  report restored from the log does not count.
- CAO has not seen the pane back at its shell since that report. CAO looks for the
  shell only when new output arrives or while the status is `PROCESSING`. If the CLI
  exits and a new process named `vibe` or `vibe-rs` takes the pane before such a
  check, the old report still counts, and the text goes to that process, never to
  the shell.
- tmux names the pane's foreground process exactly `vibe` or `vibe-rs`.

A send whose write to tmux fails also uses up the exception for that failed turn.

All other text sends are refused in `ERROR`. Special keys, such as those from
`POST /terminals/<terminal-id>/key`, are still sent in `ERROR`. CAO refuses them only
when the pane is back at its launch shell.

- `assign`, `handoff` and CAO's own exit command are refused.
- A queued inbox message waits while the terminal reads `ERROR`. If the turn fails
  after the inbox read the status and before it types, the message is marked
  `FAILED` and is not sent again.
- `cao worker send`, the terminal UI, the `answer_user_prompt` MCP tool and an API
  request without `allow_failed_turn=true` are refused.
- `cao session send` checks the status itself and sends only to a terminal in
  `IDLE` or `COMPLETED`.

A message that starts no turn within 15 seconds reads `ERROR` again, as above. That
`ERROR` is not a failed turn, so CAO refuses the next message too. A later `done`
report lifts it.

When CAO refuses and Vibe still runs, attach to the terminal's tmux session (see
the [tmux guide](tmux.md)) and submit the message in Vibe's input box, or start
another turn there. The status stays `ERROR` while that turn works, because a
`working` report does not replace it (see
[Known limitations](#known-limitations)); Vibe's `blocked`, `error` or `done`
report does.

After a `cao-server` restart, a rebuilt provider seeds its state from the last
OSC 7501 report in the last 64 KiB (65,536 bytes) of
`logs/terminal/<terminal-id>.log` (see
[Known limitations](#known-limitations)). If the pane is back at the shell, the
status is `ERROR`.

Vibe reports `done` only when the whole turn has ended. When a `post_agent`
hook sends the turn back for a revision (the pane shows "Requested turn
revision"), the turn continues and the status stays `PROCESSING`. CAO reports
`COMPLETED` only after the revised answer.

## Output

The answer comes from the session store under
`logs/vibe/<terminal-id>/sessions/unified/<session-id>/`, not from the pane:
Vibe draws in the alternate screen, so the pane history holds only the visible
rows. CAO reads the store of the root session, not a subagent's, once Vibe has
written its `CURRENT` file: the snapshot chunks of the generation that
`CURRENT` names, then the one recovery `journal/*.jsonl` segment that the
generation's manifest names, whose records must be numbered without a gap.
`GET /terminals/<terminal-id>/output?mode=last` returns the last assistant
message after the last user message.

When a hook sent the turn back, the answer of each discarded attempt comes
first, then the final answer, with an empty line between them. A reply to the
hook, such as a short status line, then does not hide the answer to the task.
An answer that only repeats the answer before it is given once. A message that
Vibe discarded after a failure, an interrupt or a steer is not an answer.

## Known limitations

- **A Vibe supervisor cannot wait more than 60 seconds for a `handoff`.**
  Vibe 3.2's Unified runtime runs MCP tool calls inside `run_typescript`, which
  has a fixed 60-second budget (`max_elapsed_ms=60_000`; Vibe 3.2.0 has no
  setting for it). A synchronous `handoff` succeeds only if the whole call
  (worker start, task and reply) ends within 60 seconds. Otherwise Vibe cancels
  the call at 60 seconds and the supervisor gets an error instead of the answer,
  while the worker terminal keeps running on `cao-server`. For work that can
  take longer, use `assign` and let the worker send its result with
  `send_message`. For a short blocking `handoff`, give the worker a fast model
  or a low [thinking level](#model-and-thinking-level). The limit applies only
  when Vibe makes the call; a Vibe worker under another provider's supervisor
  is not affected.
- **After a `cao-server` restart, a terminal reads `UNKNOWN` when the tail of its log has no OSC 7501 report.**
  The rebuilt provider scans only the last 64 KiB (65,536 bytes) of
  `logs/terminal/<terminal-id>.log`. The status is `UNKNOWN` if that log was
  pruned, has no report yet, or has more than 64 KiB of output after its last
  report. Send one turn with
  `POST /terminals/<terminal-id>/input?message=<text>` so Vibe emits a new
  report.
- **A turn that CAO did not send keeps the status before it.** CAO lets a
  `working` report replace `IDLE`, `COMPLETED`, `WAITING_USER_ANSWER` or
  `ERROR` only after it sends a message. A turn started in the tmux pane, for
  example after Vibe starts or to recover from `ERROR`, reads the earlier
  status until Vibe reports `blocked`, `error` or `done`. In that time CAO
  can deliver an inbox message into the running turn.
- **A first task whose Enter is swallowed can arrive twice.** When CAO starts a
  Vibe worker with a task (`assign`, `handoff`) and Vibe reports no turn within
  8 seconds, CAO pastes the whole task again, up to 3 times. CAO cannot read
  Vibe's input box, so it cannot see whether the first paste is still there. If
  only the Enter was swallowed, the copies join and Vibe gets the task twice in
  one message. Inbox messages are not pasted again: that path re-sends only
  when it can read the input box.
- **The herdr backends are not tested.** If a backend passes no terminal output,
  no report arrives: the status stays `UNKNOWN`, and a message reads `ERROR`
  after 15 seconds.
- **HTTP MCP servers are not supported yet.** A profile entry with a `url` and
  no `command` stops the launch with a `ProviderError`. An agent-plugin HTTP or
  SSE server is skipped (`mcp.transport_unsupported`), and the terminal starts
  without it.
- **No resume.** Each CAO terminal starts a new Vibe session.

## Troubleshooting

**`Mistral Vibe not found`**: install Vibe so that `vibe` is on the `PATH` of
the shell that tmux starts, then check `vibe --version`.

**The status stays `UNKNOWN`**: look for `ESC ] 7501` reports in the terminal
log (`logs/terminal/<terminal-id>.log` in the CAO home). After a server
restart, see [Known limitations](#known-limitations).

**No answer** (`GET /terminals/<terminal-id>/output?mode=last` returns HTTP 500,
`VibeCliProvider could not extract a publishable response ...`): the session
store has no answer after the last message, or CAO could not read it. CAO does
not fall back to the raw pane rows, which hold only Vibe's alternate-screen
view. At `DEBUG`, `get_output` logs each failed tail-capture retry before the
final full-history attempt. Look for
the store under `logs/vibe/<terminal-id>/sessions/unified/`: the store with
`CURRENT`, the manifest of the generation that it names, and the journal
segment that the manifest names.

## Testing

```bash
uv run pytest test/providers/test_vibe_cli_unit.py -v -o "addopts="
```

The unit tests replay terminal output and session journals recorded from Vibe
3.2.0. [`VIBE_FIXTURES.md`](../test/providers/fixtures/VIBE_FIXTURES.md) tells
how they were captured. Record new fixtures before you change the parser for a
new Vibe release.
