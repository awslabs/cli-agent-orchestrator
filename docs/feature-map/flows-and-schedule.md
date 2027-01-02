# flows-and-schedule

Code citations in this entry were checked against commit `5d731c5b2d99ded0cebeaa6b03f36247b91e11f0` with #2148 applied on top.

A flow is a saved prompt that CAO gives to a new agent on a cron schedule. The CLI and the
server can both run one, and they don't behave the same, which is where most of the
surprises come from.

## What exists

- **The flow file**: one Markdown file. The front matter holds `name`, `schedule` (five-field
  cron), `agent_profile` and, optionally, `provider` (default `kiro_cli`), `engine` and
  `script`. The body is the prompt. Format and examples: [flows.md](../flows.md).
- **The registration**: a row in the `flows` table. It keeps the file's path, its own copy of
  the schedule, profile, provider and script, and `last_run`, `next_run` and `enabled`
  (`clients/database.py:1646-1659`).
- **The flow daemon**: a task inside `cao-server`. Every 60 s it runs each enabled flow whose
  `next_run` has passed, one after another (`api/main.py:286-304`,
  `clients/database.py:6506-6511`).
- **The gate script**: optional. It prints `{"execute": true|false, "output": {…}}`. `false`
  skips the run, and `output` fills the `[[name]]` placeholders in the prompt
  (`services/flow_service.py:601-646`).
- **The flow session**: always `cao-flow-<name>`. A run that isn't skipped deletes the
  previous one and starts a new agent in its place (`services/flow_service.py:647-734`).

`cao workflow` is a different feature: a multi-step plan, not a timer
([workflows.md](../workflows.md)).

## How a user reaches it

- `cao schedule add <file>`, `list`, `run`, `enable`, `disable`, `remove`. `cao flow` is a
  deprecated alias. These commands work on the CAO database directly. `run` can
  ask cao-server for the previous agent's status (`cli/commands/schedule.py:115-167`,
  `214-237`, `services/flow_service.py:672-681`).
- `/flows` routes: list, read, validate, create, edit, delete, `enable`, `disable` and `run`
  ([api.md](../api.md#flows)). A flow created with `POST /flows` gets its file in `flows/`
  in the CAO home (`api/main.py:12509-12510`).
- The Flows tab of the web UI.

## How to drive it

This run uses `mock_cli`, so it needs a checkout but no credentials. In the repository root:

```bash
export CAO_HOME_DIR="$(mktemp -d)" CAO_API_PORT=19889
export PATH="$PWD/test/providers/fixtures/bin:$PATH"   # before cao-server
cao init && echo "export CAO_HOME_DIR=$CAO_HOME_DIR CAO_API_PORT=$CAO_API_PORT PATH=\"$PWD/test/providers/fixtures/bin:\$PATH\""
cao-server --port 19889
```

Paste the printed `export` line into a second terminal (running `mktemp -d` again there would
make a different home). In an empty directory, write a gate script and a flow that is due
every minute:

```bash
cat > gate.sh <<'EOS'
#!/bin/bash
# Skips the run while a file called "closed" sits next to this script.
[ -e "$(dirname "$0")/closed" ] && go=false || go=true
echo "{\"execute\": $go, \"output\": {\"cwd\": \"$PWD\"}}"
EOS
chmod +x gate.sh
cat > map-flow.md <<'EOS'
---
name: map-flow
schedule: "* * * * *"
agent_profile: developer
provider: mock_cli
script: ./gate.sh
---

The gate ran in [[cwd]].
EOS
```

Add it and run it once by hand:

```bash
cao schedule add map-flow.md
cao schedule run map-flow
cao session list
```
```
Flow 'map-flow' added successfully
  Schedule: * * * * *
  Agent: developer
  Next run: 2026-12-25 04:57:00
…
Flow 'map-flow' executed successfully
SESSION                   CONDUCTOR    STATUS          TERMINALS
-----------------------------------------------------------------
cao-flow-map-flow         <id-1>       unknown         1
```

Then let the scheduler run it. Two minutes is enough for at least one run:

```bash
sleep 130
cao schedule list
cao session status cao-flow-map-flow --json
grep -hE "flow_service|api.main - INFO - Flow" "$CAO_HOME_DIR"/logs/cao_*.log
```
```
Name                 Schedule        Agent           Last Run             Next Run             Enabled
--------------------------------------------------------------------------------------------------------------
map-flow             * * * * *       developer       2026-12-25 04:58     2026-12-25 04:59     Yes
{"session": "cao-flow-map-flow", "conductor": {"id": "<id-2>", "provider": "mock_cli",
  "status": "completed", "last_output": "The gate ran in <repository root>.", …}}
04:56:40 … Flow daemon started
04:57:40 … Executing flow: map-flow
04:57:45 … Flow map-flow: launched session cao-flow-map-flow
04:57:45 … Flow 'map-flow' executed successfully
04:58:45 … Executing flow: map-flow
…
```

Expect a new terminal id, `completed`, and the directory the *server* was started in. The
04:57 run started 40 s late because the daemon looks only once a minute.

Close the gate, run the flow through the server, then clean up:

```bash
touch closed
curl -s -X POST http://localhost:19889/flows/map-flow/run
cao schedule disable map-flow && cao schedule list
cao schedule remove map-flow
cao session list
cao shutdown --session cao-flow-map-flow
```
```
{"executed":false}
Flow 'map-flow' disabled
…
map-flow             * * * * *       developer       2026-12-25 04:59     2026-12-25 05:00     No
Flow 'map-flow' removed successfully
…
cao-flow-map-flow         <id-2>       completed       1
✓ Shutdown session 'cao-flow-map-flow'
```

Tests: `test/services/test_flow_service.py`, `test/services/test_flow_definition.py`,
`test/services/test_flow_scheduler_timezone.py`, `test/api/test_flow_api.py`,
`test/api/test_flow_authoring_api.py`, `test/cli/commands/test_schedule.py`.

## What usually lies

The original symptoms were seen on 2026-12-25 on CAO 2.7.0 with tmux.

- **`0 9 * * 1-5` isn't Monday to Friday.** CAO's scheduler counts Monday as `0`, so this
  flow runs Tuesday to Saturday, and nothing warns you (`services/flow_service.py:118-119`).
  Write `mon-fri`. `POST /flows/validate` returns the next three fire times, so check those.
- **"executed successfully" means the prompt was sent, not that the agent did the work**
  (`services/flow_service.py:743-746`). `Last Run` says even less: it's set before the gate
  script runs, so skipped and failed runs move it too (`services/flow_service.py:584-589`).
  Read the session's output. For a run the server made, also look for the flow's name in the
  server log.
- **"skipped (execute=false)" doesn't always mean the gate said no.** The server logs the
  same words, and the `run` route returns the same `{"executed":false}`, when the previous
  agent is still working (`services/flow_service.py:672-681`) or, from the code, when cleaning
  up its session was put off (`services/flow_service.py:694-699`, `723-726`). In the server
  log, the line just before gives the real reason, such as `session cao-flow-<name> is busy,
  skipping`. `cao schedule run` prints `skipped (session cao-flow-<name> is busy)`
  when its own check or the server finds `processing`, or the check before cleanup cannot
  confirm the same terminal ID (`cli/commands/schedule.py:210-249`). From the code: the web UI says
  "executed" even if the server replies `{"executed":false}` (`web/src/components/FlowsPanel.tsx:131-132`).
- **`cao schedule run` isn't a rehearsal of the scheduled run.** It runs the flow inside the
  CLI process (`cli/commands/schedule.py:170-196`). The gate script and the agent start in
  the CLI's current directory (`services/flow_service.py:615-617`,
  `services/terminal_service.py:1231-1234`). On tmux, the server can report an agent started
  by the CLI as `unknown` after the agent has answered. To test what the schedule will do,
  use `POST /flows/<name>/run`.
- **The next run can kill work that's still going on.** The busy check uses the status of
  the session's first agent (`services/flow_service.py:519-523`, `654-683`).
  If the local check finds no busy agent, the CLI asks cao-server for that agent's
  status. A `processing` reply keeps the session. A refused connection or the server's own
  `Terminal '<id>' not found` allows the run to continue to the terminal ID check.
  Any other `404`, a redirect, an interrupted request, an unreadable reply or one that isn't
  complete after 30 s stops the run before cleanup, and so does a session without a terminal
  row, which another run may be starting (`cli/commands/schedule.py:115-167`, `214-226`).
  An `unknown` reply stops it too while the row's `last_active` is younger than the longest
  start of an agent, 430 s by default (`cli/commands/schedule.py:227-236`,
  `utils/init_allowance.py:171-189`): the row is written before the agent starts.
  These cases can still lose work:
  - a first agent that is waiting for an answer, or that has gone idle while a worker in its
    session is still going;
  - on tmux, an agent started by `cao schedule run` once that time is over: the CLI stops
    watching it when that command ends, so the server says `unknown`;
  - an agent that is ready but has no prompt yet, which the server reports as `idle`, and one
    that another `cao schedule run` is starting while no server is running;
  - an agent of a server on another address than `CAO_API_HOST` and `CAO_API_PORT`, if that
    address refuses the connection;
  - an agent from before a server restart, if the flow came due while the server was down. The
    daemon starts before surviving terminals are re-attached (`api/main.py:2212`, `2230`).

  Leave more time between runs than the longest one needs, use the `run` route for hand runs,
  and disable the flow before you restart the server. On Herdr, a finished
  agent that got its prompt from the server stays `processing` for 10 s after the server first
  reads its native status as done (`providers/base.py:679-722`), so a hand run in that time
  is skipped.
- **Editing the flow file doesn't change its schedule.** A run reads only the prompt and
  `engine` from the file (`services/flow_service.py:591-599`); the schedule, profile, provider
  and script are the copies `add` made. Adding the file again fails with `UNIQUE constraint
  failed: flows.name`. Run `cao schedule remove <name>`, then `add`; that also turns a
  disabled flow back on. `PUT /flows/<name>` changes all but the script in one step, but only
  for a file in `flows/` in the CAO home. For any other file it answers `409` and says "edit
  that file", which leads back here (`api/main.py:12548-12564`, `services/flow_service.py:476-480`).
- **An accepted flow may name a profile or provider that doesn't exist.** `cao schedule add`
  and `POST /flows/validate` don't look them up (`services/flow_service.py:215-235`). An
  unknown provider fails on the first run. An unknown profile may not: `mock_cli` starts
  anyway, without the profile's prompt or tool limits, and reports success
  (`services/terminal_service.py:2994-3004`). From the code, some providers do refuse it
  (`providers/codex.py:2009-2010`). Compare the names with `cao profile list` and
  `GET /agents/providers`.
- **`404` from the `run` route doesn't mean the flow is missing.** Every `ValueError` becomes
  a `404`, including a gate script that exits non-zero and an unknown provider
  (`api/main.py:12634-12637`). Read `detail`.
- **`Enabled: Yes` doesn't mean the flow will run.** `add` and `list` work with the server
  down, and only a running server fires flows. The sign is an enabled flow whose `Next Run` is
  minutes in the past. When the server starts, it runs an overdue flow once, however many
  times it missed (`api/main.py:286-304`, `services/flow_service.py:584-589`). A disabled flow
  keeps its old `Next Run`, which means nothing.
- **`cao schedule remove` doesn't stop the agent, and `cao shutdown` doesn't stop the flow.**
  `remove` deletes only the registration (`services/flow_service.py:389-394`); the session and
  the file stay. After `cao shutdown --session cao-flow-<name>` the flow is still enabled and
  starts again at its next time. To end both, do both.
