# CAO Shelf (Kiro Crew App)

CLI Agent Orchestrator (CAO) runs coding-agent CLIs in terminals and lets them hand work to
each other. The CAO Shelf is a Kiro Crew App that shows every CAO session as one card, sorted
into four tiers: **Needs you**, **Live**, **Parked** and **Stale**. One glance answers three
questions: does anything need me, what is working, and what has been idle for days.

A card is one CAO session. The title is the session's conductor (the first agent, which hands
work out). The helpers (agents that work for it) are small chips. From the page you can ask a
conductor, answer a waiting helper, start a session, clean up stale sessions behind a listed
and confirmed stop, and remote control a session from a Kiro Crew chat.

The backend is a small, stdlib-only Python process that polls CAO on loopback. The page is a
prebuilt React bundle. CAO stays the source of truth: the App keeps no orchestration state
of its own.

For install, configure, remote control, troubleshooting and the full reference, see the
[comprehensive documentation](../../../examples/ui/apps/cao-shelf/kiro-crew/README.md) in
the example folder. For the short task guide, see
[Kiro Crew](../../../docs/kiro-crew.md) in CAO's docs.

## Version

`app.json` and `package.json` carry the version (0.2.0). The shared package
[`cao_shelf.__version__`](../shelf-core/cao_shelf/__init__.py) is the same value. The
manifest test checks that they match.

## Architecture

```
 Browser  ──same origin──►  Kiro Crew gateway  ──signed, loopback──►  Shelf backend  ──►  cao-server
                            (/apps/cao-shelf/api/*)          (127.0.0.1:$PORT)    (127.0.0.1:9889)
```

The page cannot call CAO directly. It calls only its own backend through the Kiro Crew
proxy. The backend calls CAO's REST API over loopback. Remote control adds two more
loopback paths: the relay agent's `cao-ops-mcp-server` talks to CAO, and the backend
talks to the Kiro Crew gateway for chat management.

The backend reads CAO with GET requests on a timed cycle. It writes to CAO (inbox message,
terminal input, session create, session delete) only when the user acts. All backend logic
lives in the shared package [`cao_shelf`](../shelf-core/README.md).

## Remote control

Remote control lets you hold a conversation with a CAO session from a Kiro Crew chat. The
chat's agent sends your messages to the session's conductor, waits for the turn to end, and
shows the reply. The session needs to know nothing about it beforehand.

### What the chat can reach (read this first)

What reaches a relay chat besides its four CAO tools and Kiro Crew's `wait` tool depends on Kiro
Crew's ACP backend (the
`agent.acp_backend` setting): `kas` or `claude`.

**On the `kas` backend** the agent's `tools` list is a strict allowlist. The chat is offered exactly
the four CAO tools and `wait`, and its `allowedTools` become `permissions` allow rules for those
five, so they run without asking you; `wait` only pauses the chat, and a CAO tool runs for any
terminal id the model chooses. No Kiro built-in tool (shell, file
read or write, web fetch or search, sub-agents) is mounted, Claude Code is not involved (so
`~/.claude`, its plugins, permission mode and sandbox do not apply), and the servers in your
`~/.kiro/settings/mcp.json` are excluded. You need no allow rule. This was checked against Kiro Crew
0.12.2's source, not yet in a live run (see [What holds and what does not](#what-holds-and-what-does-not)).

**On the `claude` backend** Kiro Crew 0.12.2 runs a relay chat with **your own Claude Code
settings** and gives an App no way to narrow them. One part is closed: the agent's `toolsSettings`
make Kiro Crew refuse every shell command and every call of Claude Code's file-edit tools (Edit,
MultiEdit, NotebookEdit, Write) in the chat, sub-agents' calls included, under any permission mode
(proved on the rig with `"defaultMode": "auto"` in the user settings), with one exception: when the
Claude Code sandbox is on (`sandbox.enabled`) and `sandbox.autoAllowBashIfSandboxed` is true, Claude
Code approves a shell command that will run in its sandbox by itself, and Kiro Crew never sees it
(shown on the rig: no refusal row). Do not rely on that setting's default: it differs between Claude
Code builds (true in 2.1.312 and 2.1.220, taken from a remote feature gate in 2.1.325), and Kiro Crew
may run any of them. **If you enable the Claude Code sandbox, also set
`sandbox.autoAllowBashIfSandboxed: false` explicitly.** A tool that writes on its own
(`EnterWorktree`, or a plugin tool) is not covered either. The rest of your Claude Code setup
reaches the chat beside its four CAO tools and `wait`:

* your plugins and user-level MCP servers (for example Slack, mail, ticket, code review or GitHub
  tools), which Claude Code mounts in every session;
* the other built-in tools. On the rig (claude-agent-acp 0.99.1, Claude Code 2.1.325) a relay chat
  was offered `Agent`, `AskUserQuestion`, `CronCreate`, `CronDelete`, `CronList`, `EnterPlanMode`,
  `ExitPlanMode`, `EnterWorktree`, `ExitWorktree`, `ListAgents`, `ListMcpResourcesTool`,
  `ReadMcpResourceTool`, `ReadMcpResourceDirTool`, `Monitor`, `Read`, `ReportFindings`,
  `ScheduleWakeup`, `SendMessage`, `Skill`, `TaskStop`, `WebFetch`, `WebSearch` and `Workflow`,
  beside `Bash`, `Edit`, `NotebookEdit` and `Write`; your build's list can differ. A sub-agent
  (`Agent`) started there with no permission request at all, in `normal` mode with no allow rule,
  and ran asynchronously: a sub-agent started from a relay chat can keep running after End relay or
  Take over, because the relay-ended message stops only the relay chat's own agent;
* your permission mode and your `permissions.allow` rules.

**On both backends, a host plugin can add servers to every agent.** Kiro Crew lets an installed
plugin add an MCP server to every agent spec it renders, the relay agent included. On some
installs a plugin adds a credentials server, whose tool hands out cloud credentials; the relay
agent's installed file (`~/.kiro/agents/cao-shelf--cao-remote-control.json`) then lists that server
in its `tools`, so it is mounted on `kas` too. Such a plugin adds the server to `tools` only, never to
`allowedTools`, so its calls ask you first unless an allow rule, `auto` mode or a YOLO grant covers
them. CAO Shelf cannot remove a server a host plugin adds. Look at that file after you install or
update a plugin.

The chat's model reads what the CAO session wrote, and that text can carry instructions from
whatever the session read (a web page, an issue, a file in a repository). The agent is told to
treat it as data, but that is an instruction to a model, not a control. If such text makes the model
call a tool, the call **runs without asking you** when it is one of the four CAO tools or `wait` on
`kas`, when an allow rule covers it, or (on `claude`) when your `defaultMode` is `auto` (or `bypassPermissions`);
otherwise the chat shows a permission request, which you should refuse. On `claude` the worst case
is concrete: `Read` plus `WebFetch`, or any plugin that posts or sends, is enough to send out any
file you can read, `~/.aws` included. CAO Shelf states this and makes no relay chat until you accept
it, in the Remote control dialog of a card ("Accept and remote control") and in the Start dialog
("I accept this risk"). The page shows the short text, with the detail behind "What the chat can
reach":

> A Kiro Crew chat sends your messages to the CAO session and shows its replies. Text from the session reaches the chat's model, so an instruction hidden in it could make the model call a tool the chat has, and an allowed tool runs without asking you. On the claude backend the chat also has your own Claude Code tools and plugins, and on any backend a host plugin can add servers to every agent, for example a credentials server.
>
> **What the chat can reach** (behind a disclosure on the page):
>
> On the kas backend the chat is offered only its four CAO tools (send_session_message, get_terminal_status, read_session_output and get_session_info) and Kiro Crew's wait tool, which only pauses the chat. They run without asking you, and a CAO tool runs for any terminal the model names. No Kiro built-in tool (shell, files, web or sub-agents), no Claude Code setting or plugin and no server from your mcp.json reaches it, except servers that Kiro Crew or a host plugin adds to every agent.
>
> On the claude backend the chat runs with your own Claude Code settings. Besides its four CAO tools and Kiro Crew's wait tool (which only pauses the chat), it can reach your Claude Code plugins, your user-level MCP servers and Claude Code's other built-in tools (for example Read, WebFetch, sub-agents, scheduled tasks and worktrees). Kiro Crew refuses the shell and Claude Code's file-edit tools here; if you enable the Claude Code sandbox, also set sandbox.autoAllowBashIfSandboxed to false, or sandboxed shell commands run without that refusal. A call runs without asking you when your Claude Code settings allow that tool or use auto mode. Sub-agents start without asking and can go on after End relay or Take over. Read plus WebFetch, or any plugin that posts or sends, is enough to send out any file you can read.
>
> On both backends a host plugin can add an MCP server to every agent, this one included: on some installs a credentials server whose tool hands out cloud credentials. Such a tool asks you first unless an allow rule, auto mode or a YOLO grant covers it. In a relay chat, refuse any request for a tool other than the four CAO tools and wait.

### One-time setup: the Claude allow rule

You need this only on the `claude` backend. On `kas` the five tool calls (the four ops tools and
Kiro Crew's `wait`) never ask (the agent's `allowedTools` become KAS allow rules for exactly those),
and Claude Code's settings do not apply; adding the rule there does no harm, but it only affects
your Claude Code sessions.

On the `claude` backend each of the four tool calls, and each wait, asks for your permission until
you allow them.
Add this rule once to your Claude Code user settings (`~/.claude/settings.json`), merged into any
`permissions.allow` list you already have:

```json
{
  "permissions": {
    "allow": [
      "mcp__cao-shelf_ops__send_session_message",
      "mcp__cao-shelf_ops__get_terminal_status",
      "mcp__cao-shelf_ops__read_session_output",
      "mcp__cao-shelf_ops__get_session_info",
      "mcp__kirocrew-core__wait"
    ]
  }
}
```

CAO Shelf never edits that file. When a relay chat has an unanswered tool request, the card says a
request is waiting. On `kas`, and on `claude` with the rule in place, the four tools and `wait`
never ask, so such a request is for another tool: deny it unless you are on `claude`, have not added
the rule yet, and the chat shows one of those five.
The name a request shows can be chosen by the model (a sub-agent's title is its description), so
CAO Shelf does not read it and never tells you to approve. The rule is
user-wide and matches by name: it pre-approves these four tools of any MCP server Claude Code names
`cao-shelf_ops`, in every Claude Code session you run (a project `.mcp.json` that defines a server
under that name included, once you accepted that server). CAO Shelf's agent is the only one that
ships a server by that name. `mcp__kirocrew-core__wait` pre-approves Kiro Crew's own `wait` tool
(a pause of 60 to 1800 seconds) in every Claude Code session that mounts `kirocrew-core`.

**CAO Shelf never approves a request for you.** An earlier draft had an optional App-side approver
for the four tools. It was removed: Kiro Crew 0.12.2 records no trusted tool identity on a
permission request in a Claude-backend chat, only a title, and the model can choose a title (a
sub-agent call titled like an ops tool, for example), so an approver could be talked into approving
another tool. Approve in the chat, or add the rule above.

**What the session-approval consent grants.** You give it in the dashboard when you enable the App
(see the [comprehensive documentation](../../../examples/ui/apps/cao-shelf/kiro-crew/README.md#install)). It lets the App's backend approve tool requests in, send messages to, and
set the approval mode of **any** of your local Kiro Crew chats, not only the App's own. Kiro Crew
refuses the App's call that sets a relay chat's trust mode to `normal` without it, so remote control
needs it. CAO Shelf's own code uses it only for that: setting `normal` mode on its own relay chats.
It approves nothing and sends only its setup and relay-ended messages to its own relay chats. That
is a property of this App's code, not a limit Kiro Crew enforces, which is one more reason to read
`../shelf-core/cao_shelf/` (installed as `backend/cao_shelf/`) before you enable it.

### What holds and what does not

* **The target is held by the agent's instructions, not by code.** The setup message names one
  conductor terminal, and the agent is told to use only that one and to refuse any request, yours
  or the session's, to address another. Code holds the rest: which `cao-ops-mcp` tools are
  offered, the refusal of shell and file writes, the `normal` trust mode, the risk you accept, one
  relay per session, the records, and reconcile. On `kas`, and on `claude` with the allow rule in
  place, the four tools and `wait` run without a prompt; a CAO tool runs for any terminal id the
  model chooses.
* **Fresh replies are held by the instructions too.** On current CAO the agent waits until the
  conductor's `status_generation` moves past the reading it sent at. CAO 2.5.4 reports no
  `status_generation`, so there the agent waits until it has seen `processing` for this message:
  replies are best effort on CAO 2.5.4, and the catch-up tag is not used there (the session's own
  unprompted brief is the fallback).
* **Waiting costs a wait, not a model call a second.** Before each status check of a turn the agent
  calls Kiro Crew's own `wait` tool for 60 seconds (300 seconds while it watches delegated work),
  which pauses the chat without a model call; the App's manifest declares `mcpTools: ["wait"]`, so
  Kiro Crew withholds every other `kirocrew-core` tool from the agent. A reply therefore shows up to
  a minute after the turn ends. At most 30 status checks per message (30 minutes of turn, two and a
  half hours of watching); then it says the session is still working and offers Check again (a new
  budget) or Stop waiting. Pressing End wait on a wait counts as Stop waiting. Before the wait tool,
  a 120-second `mock_cli` turn took 113 status checks on the rig, back to back, each a model call;
  with it, see [Verified behaviour and limits](#verified-behaviour-and-limits).
* **Approvals go through the Answer box.** `cao-ops-mcp` cannot type into a waiting terminal, so
  when the session waits for an approval, the chat tells you to answer it in the Answer box on the
  card, then choose Check again.
* **Idle is not done.** The agent reads every reply and judges from it. A conductor that assigned or
  handed off work can be idle while its helpers work, so a reply that says it delegated, is waiting
  for helpers or callbacks, or will report back is shown with a line naming the helper terminals
  that are processing (from `get_session_info`), and the agent keeps watching, without asking you,
  until a reply says the request is finished, failed or needs input.
* **On `claude`, your own Claude Code tools reach the chat; on both backends, so do servers a host
  plugin adds to every agent** (see
  [What the chat can reach](#what-the-chat-can-reach-read-this-first)). On `claude` Kiro Crew
  refuses the shell and file writes there. The chat's `normal` trust mode asks you only about calls
  the backend asks Kiro Crew about: a call your allow rules cover, any call Claude Code's `auto`
  mode approves, and any call while a YOLO grant is armed runs without a request. Refuse any
  request in a relay chat for a tool other than the four CAO tools and `wait`.
* **Privacy.** Your relayed messages and the session's replies pass through the relay chat's model
  provider and are stored in the Kiro Crew transcript of that chat. CAO Shelf itself keeps no
  message text (see [Privacy](#privacy)).
* **Not verified:** the `kas` backend in a live run (checked against Kiro Crew 0.12.2's source
  only: `tools` is a strict allowlist and `allowedTools` pin the four tools and `wait` without a
  prompt; open are the `cao-shelf:ops` tool names with a colon, servers KAS starts for every session, and the CAO
  address reaching the ops server), the plain kiro-cli backend, Kiro Crew channels (whether a
  channel conversation can use the agent), and how faithfully a real model relays. [UNVERIFIED]

The relay routes are `GET /api/relays`, `POST /api/relays`, `POST /api/relays/{id}/end` and
`POST /api/relays/{id}/takeover` (contract in [api-contract.md](../shelf-core/api-contract.md#remote-control)).

## What it never does

These are design rules, each backed by a test:

* No telemetry, analytics or external network calls; the manifest sets `permissions.network` to
  false, and a browser test checks the page requests only its own `/apps/cao-shelf/api/`.
* No shell: the backend has no `subprocess`, `os.system`, `eval`, `exec` or `shell=True`.
* It reads one injected secret, the App secret Kiro Crew sets, to get an app token for its own
  relay chats; it never stores or logs either. CAO auth tokens are not supported in this version.
* It never edits your Claude settings; the allow rule for remote control is a step you take.
* No writes anywhere but its own `data/` folder.
* No answer through the inbox route, and no stop of a session that was not listed and ticked.
* No rendering of CAO text as HTML: session names, profiles, prompts and messages are shown as plain
  text only, and no link is built from CAO data.
* No message bodies, prompt text, answers, working directories or first messages in logs.
* It does not read or write Kiro Crew's own settings or heartbeat. Its only Kiro Crew calls are
  the chat calls of its own relay chats.
* Remote control never stops, launches or installs anything in CAO: the agent has no such tool,
  and End relay makes no CAO call.
* It never approves a tool request in any chat, its own relay chats included.

## Privacy

* Logs hold timestamps, endpoint, status, durations, counts and error codes; session names appear
  only in stop audit lines. Bodies never do.
* The prompt tail is fetched when you open it, kept in memory for 10 seconds, and never logged or
  saved. Before each answer the whole output is read once more, uncached, only to check that the
  prompt is still the one you read; it is not kept or logged either.
* Inbox row bodies are passed to the page when you ask for them and are not stored.
* `data/` holds `config.json` and, if `persist_history` is on, `ledger.json`: closed-helper
  ids, row counts and times, **no text**, with the CAO address it was written for in its header.
  If you point the App at another CAO, the old ledger is renamed aside
  (`ledger.json.<UTC time>.aside`) so two CAOs that share a session name never mix history; delete
  the `.aside` files when you no longer need them. With `persist_history` off, the ledger is not written.
* `data/relays.json` holds each relay's ids, session name, label, state, times, "not relayed" count
  and the CAO address, and **no message or reply text**. It is kept whatever `persist_history` says.
* Relayed messages and replies pass through the relay chat's model provider and are stored in the
  Kiro Crew transcript of that chat, as any chat is. CAO Shelf reads a relay chat's rows only to
  count turns the agent did not forward and to see a pending permission request; it keeps neither.
  `data/` is mode 0700 (set by Kiro Crew) and the files the App creates are 0600.

## How it talks to CAO

```
 Browser  --same origin-->  Kiro Crew gateway  --signed, loopback-->  Shelf backend  -->  cao-server
                            (/apps/cao-shelf/api/*)           (127.0.0.1:$PORT)    (127.0.0.1:9889)
```

`$PORT` is the loopback port Kiro Crew assigns to the backend when it starts the App.

The backend reads: `GET /sessions`, `GET /sessions/{name}`, `GET /terminals/{id}` (once per
terminal for `caller_id`, then cached), conductors' inbox rows (History), terminal output
(prompt and answer), `GET /agents/profiles` and `GET /health`.

It writes only when you act: inbox message (Ask), `POST /terminals/{id}/input` (Answer),
`POST /sessions` (Start), `DELETE /sessions/cao-<name>` (Stop).

Remote control adds two paths, both on loopback:

```
 Relay chat agent  --MCP stdio-->  cao-ops-mcp-server  -->  cao-server
 (cao-remote-control,              (started by Kiro Crew;     (inbox message, GET /terminals/{id},
  four tools only)                  CAO_API_HOST/PORT)         terminal output, session info)

 Shelf backend  --app token, loopback-->  Kiro Crew gateway  (/api/chat, /api/chat/*)
```

The agent's `cao-ops-mcp-server` sends relayed messages as inbox messages from the sender
`cao-ops-mcp`, reads `GET /terminals/{id}` for status, and reads terminal output and session info.
The backend calls its own gateway (`KIROCREW_GATEWAY_ORIGIN`, loopback only) with an app token:
it creates relay chats, sets trust mode, posts setup and relay-ended messages, reads relay chat
rows for card signals. It never approves a tool request.

The full contract is in [api-contract.md](../shelf-core/api-contract.md) and [schemas/](../shelf-core/schemas/).

## Limits and known unverified items

* **Closed helpers are ids, not names.** CAO keeps no name for a deleted terminal. Only the
  newest 100 inbox rows per conductor can be read. CAO sweeps rows after 14 days. The optional
  ledger keeps ids and times beyond that.
* **Status is inferred by CAO** from the terminal screen and can disagree with reality.
* **Suggested quick answers** exist today only for the `mock_cli` prompt shape on `mock_cli`.
* **Sessions with unsupported names** (outside `[A-Za-z0-9][A-Za-z0-9_-]{0,58}`) are counted,
  not shown.
* **Remote control** keeps the target and fresh replies by the agent's instructions, not by code,
  and is best effort on CAO 2.5.4 (see [Remote control](#remote-control)). It was not run against a
  real model, the kiro-cli backend or channels. On `claude` it needs your one-time allow rule (or an approval in the
  chat per call), your acceptance of the stated risk, and the session-approval consent in the
  dashboard.
* **Not supported in this version:** auth-enabled CAO, remote CAO, Kiro Crew served under a path
  prefix, Windows, a terminal viewer, cost or token display, an event timeline.

## Verified behaviour and limits

The App was run end to end on an isolated Kiro Crew 0.12.2 and a scratch `cao-server` with
`mock_cli`. What that run proved, journey by journey, and what it did not show, is recorded in the
example: [Verified behaviour and limits](../../../examples/ui/apps/cao-shelf/kiro-crew/README.md#verified-behaviour-and-limits).

## Develop and test

Run the App's checks from this folder (`make help` lists the targets):

```bash
make check             # all of: check-core, check-app, bundle-drift, check-ui, lint-sh
make check-core        # the shared package (../shelf-core): lint, mypy, tests with the floor, fixtures
make check-app         # ruff, black, isort and mypy of backend/ and tests/, and the App's own tests
make check-ui          # typecheck, lint, component tests with the floors, build, bundle guards (make ui-deps once)
make bundle-drift      # the committed inputs hash is current, and a rebuild leaves ui/bundle unchanged
make lint-sh           # shellcheck of install.sh
make build-ui          # build ui/bundle/index.mjs
```

These targets need `ruff`, `black`, `isort`, `pytest` and `pytest-cov` (and `jsonschema` for
the contract tests) importable by `PY` (default `python3`). Run
`make check PY=/path/to/venv/bin/python` for a venv. The CAO repository's dev environment
(`uv sync --dev` at the root, then `PY=../../../.venv/bin/python`) has all of them.

Check the Markdown links from the repository root:

```bash
uv run python scripts/validate_markdown_links.py
```

## Files

| Path | Contents |
|---|---|
| `app.json`, `package.json`, `install.sh`, `Makefile` | The App's manifest, version and installer |
| `backend/server.py` | The entry point Kiro Crew starts; `install.sh` puts the shared package beside it |
| [`ui/`](ui/README.md) | The page (React) and its committed bundle |
| `agents/cao-remote-control.json` | The remote-control relay agent (prompt and its four tools) |
| `tests/` | The App's own tests: installer, manifest, entry point, remote-control texts |
| [`../shelf-core/`](../shelf-core/README.md) | The shared `cao_shelf` package, [api-contract.md](../shelf-core/api-contract.md), [schemas/](../shelf-core/schemas/), fixtures and their tests |
| [Documentation and examples](../../../examples/ui/apps/cao-shelf/kiro-crew/README.md) | Install, configure, architecture, security, guided tour, remote control, troubleshooting, design and e2e |

## See also

- [Kiro Crew](../../../docs/kiro-crew.md): the task guide in CAO's docs
- [Control planes](../../../docs/control-planes.md): choosing between the Web UI, CLI and MCP surfaces
- [MCP Apps](../../../docs/mcp-apps.md): the in-chat `ui://cao/dashboard` this App complements
- [HTTP API](../../../docs/api.md): the REST surface the backend calls
- [Web UI](../../../docs/web-ui.md): CAO's own browser dashboard
- [`examples/integrations/ops-mcp/`](../../../examples/integrations/ops-mcp/README.md): driving the same session lifecycle from an external MCP client
