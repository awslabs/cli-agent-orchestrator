# flows-and-schedule

Code citations in this entry were checked against commit `87f9ae2d8b165ee52a46647b49300a84147ae19f`.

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
  `next_run` has passed, one after another (`api/main.py:284-302`,
  `clients/database.py:6420-6426`).
- **The gate script**: optional. It prints `{"execute": true|false, "output": {…}}`. `false`
  skips the run, and `output` fills the `[[name]]` placeholders in the prompt
  (`services/flow_service.py:585-630`).
- **The flow session**: always `cao-flow-<name>`. A run that isn't skipped deletes the
  previous one and starts a new agent in its place (`services/flow_service.py:633-711`).

`cao workflow` is a different feature: a multi-step plan, not a timer
([workflows.md](../workflows.md)).

## How a user reaches it

- `cao schedule add <file>`, `list`, `run`, `enable`, `disable`, `remove`. `cao flow` is a
  deprecated alias. These commands work on the CAO database directly, not through the server
  (`cli/commands/schedule.py`).
- `/flows` routes: list, read, validate, create, edit, delete, `enable`, `disable` and `run`
  ([api.md](../api.md#flows)). A flow created with `POST /flows` gets its file in `flows/`
  in the CAO home (`api/main.py:12442-12443`).
- The Flows tab of the web UI.

## How to drive it

Start the [scratch server](README.md#conventions). The manual server run below
uses the mock provider. Disable the schedule before the manual run to keep the daemon out of the check.

```bash
(
set -eo pipefail
if ! declare -F fmap_ready >/dev/null || ! fmap_ready; then
    echo "Run the feature-map scratch setup in this same Bash shell first." >&2
    exit 1
fi
cat > "$fmap_root/cao/map-flow.md" <<'FLOW'
---
name: map-flow
schedule: "0 0 1 1 *"
agent_profile: developer
provider: mock_cli
---

The flow ran.
FLOW
fmap_run cao schedule add "$fmap_root/cao/map-flow.md"
fmap_run cao schedule disable map-flow
fmap_run curl -fsS -X POST "$fmap_url/flows/map-flow/run"
printf '\n'
fmap_run cao session status cao-flow-map-flow --json |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["conductor"]["provider"])'
fmap_run cao schedule remove map-flow
fmap_run cao shutdown --session cao-flow-map-flow
)
```

Expect `{"executed":true}` and `mock_cli`. The response confirms dispatch.
Read the session's output to see the agent's reply. See [flow examples](../flows.md)
for cron and script gates. The daemon checks once a minute, so an otherwise idle
scheduler can dispatch a flow nearly a minute after its scheduled time.

## What usually lies

Every symptom was seen in a run on 2026-12-25 on CAO 2.7.0 with tmux, except where it says
"from the code".

- **`0 9 * * 1-5` isn't Monday to Friday.** CAO's scheduler counts Monday as `0`, so this
  flow runs Tuesday to Saturday, and nothing warns you (`services/flow_service.py:118-119`).
  Write `mon-fri`. `POST /flows/validate` returns the next three fire times, so check those.
- **"executed successfully" means the prompt was sent, not that the agent did the work**
  (`services/flow_service.py:713-723`). `Last Run` says even less: it's set before the gate
  script runs, so skipped and failed runs move it too (`services/flow_service.py:568-573`).
  Read the session's output. For a run the server made, also look for the flow's name in the
  server log.
- **"skipped (execute=false)" doesn't always mean the gate said no.** The server logs the
  same words, and the `run` route returns the same `{"executed":false}`, when the previous
  agent is still working (`services/flow_service.py:656-658`) or, from the code, when cleaning
  up its session was put off (`services/flow_service.py:671-676`, `700-702`). In the server
  log, the line just before gives the real reason, such as `session cao-flow-<name> is busy,
  skipping`. `cao schedule run` prints the same words and logs no reason
  (`cli/commands/schedule.py:131-135`). From the code: the web UI ignores the answer and says
  "executed" either way (`web/src/components/FlowsPanel.tsx:131-132`).
- **`cao schedule run` isn't a rehearsal of the scheduled run.** It runs the flow inside the
  CLI process (`cli/commands/schedule.py:131`). The gate script and the agent start in your
  current directory, not the server's (`services/flow_service.py:599-601`,
  `services/terminal_service.py:1223-1230`), and on tmux the server still reports the session
  as `unknown` after the agent has answered. To test what the schedule will do, use
  `POST /flows/<name>/run`.
- **The next run can kill work that's still going on.** A run deletes the old session unless
  it finds it busy, and busy means only that the session's first agent is `processing`
  (`services/flow_service.py:519-523`, `638-660`). These don't count, and were all replaced
  mid-task:
  - a first agent that is waiting for an answer, or that has gone idle while a worker in its
    session is still going;
  - an agent started by the other process: `cao schedule run` can't see that the server's
    agent is busy, and the server can't see that the CLI's is;
  - an agent from before a server restart, if the flow came due while the server was down. The
    daemon starts before surviving terminals are re-attached (`api/main.py:2172`, `2190`).

  Leave more time between runs than the longest one needs, use the `run` route for hand runs,
  and disable the flow before you restart the server. From the code, herdr reads the status
  live (`services/status_monitor.py:1829-1843`), so there only the first case should apply.
- **Editing the flow file doesn't change its schedule.** A run reads only the prompt and
  `engine` from the file (`services/flow_service.py:351-373`); the schedule, profile, provider
  and script are the copies `add` made. Adding the file again fails with `UNIQUE constraint
  failed: flows.name`. Run `cao schedule remove <name>`, then `add`; that also turns a
  disabled flow back on. `PUT /flows/<name>` changes all but the script in one step, but only
  for a file in `flows/` in the CAO home. For any other file it answers `409` and says "edit
  that file", which leads back here (`services/flow_service.py:476-480`).
- **An accepted flow may name a profile or provider that doesn't exist.** `cao schedule add`
  and `POST /flows/validate` don't look them up (`services/flow_service.py:215-235`). An
  unknown provider fails on the first run. An unknown profile may not: `mock_cli` starts
  anyway, without the profile's prompt or tool limits, and reports success
  (`services/terminal_service.py:2989-2990`). From the code, some providers do refuse it
  (`providers/codex.py:2009-2010`). Compare the names with `cao profile list` and
  `GET /agents/providers`.
- **`404` from the `run` route doesn't mean the flow is missing.** Every `ValueError` becomes
  a `404`, including a gate script that exits non-zero and an unknown provider
  (`api/main.py:12569-12570`). Read `detail`.
- **`Enabled: Yes` doesn't mean the flow will run.** `add` and `list` work with the server
  down, and only a running server fires flows. The sign is an enabled flow whose `Next Run` is
  minutes in the past. When the server starts, it runs an overdue flow once, however many
  times it missed (`api/main.py:284-302`, `services/flow_service.py:568-573`). A disabled flow
  keeps its old `Next Run`, which means nothing.
- **`cao schedule remove` doesn't stop the agent, and `cao shutdown` doesn't stop the flow.**
  `remove` deletes only the registration (`services/flow_service.py:389-394`); the session and
  the file stay. After `cao shutdown --session cao-flow-<name>` the flow is still enabled and
  starts again at its next time. To end both, do both.
