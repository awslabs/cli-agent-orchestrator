# Claude Code's own telemetry in a local file

Claude Code can send log records about its work: which model it called, how many tokens it used,
what it cost, how long a tool ran. With one setting, CAO takes these records from the Claude Code
agents that it launches, and appends their metadata to one file on your machine. It is off by
default. Nothing leaves the machine.

This is not CAO's own tracing; for that see [OpenTelemetry setup](setup/otel.md).

## Turn it on

**On a machine that you share with other people, don't turn it on.** If the receiver is stopped and
another program on this machine takes its port, that program gets the records that a running Claude
Code sends.

```bash
pip install 'cli-agent-orchestrator[otel]'   # in the environment of cao-server; then restart it
cao config set telemetry.enabled true
```

Within about a minute cao-server starts the receiver. Claude Code agents that you launch after that send
their records to it, if [nothing is in the way](#when-cao-leaves-an-agent-alone). The records are in
`~/.aws/cli-agent-orchestrator/telemetry/records.jsonl`. Agents that already run are not changed.

To turn it off, set `telemetry.enabled` to `false`. New agents then start as before. Agents that
already send go on until they end, and then the receiver ends too.

## See what arrived

`cao session status <session>` shows one line for the session's first agent; with
`--terminal <id>` it shows a worker's. The API and `--json` have a `telemetry` field there. The list
of `--workers` leaves it out, also with `--json`.

```text
Telemetry: received, 214 records, gap in the record numbers: 80-93
```

| State | Meaning |
|---|---|
| `waiting` | The agent is new and nothing has arrived yet. |
| `received` | Records arrived. `gaps` lists missing record numbers. |
| `silent` | Records were expected, but none came within 2 minutes, or before the agent ended. |
| `unknown` | The receiver was stopped hard, so CAO can't tell whether something came before. |
| `kept_elsewhere` | Claude Code has its own telemetry settings, or something is in the way. CAO changed nothing. |
| `unsupported` | CAO can't take telemetry from this CLI or this shell yet, or the agent runs in a container. |
| `intake_unavailable` | No receiver was ready at the launch, or none is ready now, or the setup took too long. |

A gap shows which numbers are missing, not why. Claude Code numbers its records in each process and
can change session IDs with `/clear`. CAO treats the IDs as one sequence when the consecutive boundary
records rise in time, arrive in the same export and scope, and fit one sequence from zero. A resume
in a new CAO terminal can start its own sequence at zero. When CAO cannot tell how to group records,
`gaps_unknown` is true and the line says "unknown whether some are missing".
After a hard stop this holds for each agent from before until it ends, also if a new start fails.

A change of the state or of the gaps is also a line in the file, with the event name
`cao.telemetry.coverage` and the fields `cao.coverage.state`, `.reason`, `.gaps`, `.gaps_unknown`.

## When CAO leaves an agent alone

CAO replaces the whole log route of an agent or nothing. The agent starts as without telemetry, with
the state `kept_elsewhere`, if

- the settings of the user, the project or a managed policy name anything about telemetry or a proxy,
  or can't be read. A policy that only sets other things doesn't count;
- a proxy is set in the agent's shell, including by a start-up file, and the loopback exception
  is missing. At least one of `no_proxy` and `NO_PROXY` must be set, and each list that is set must
  include `127.0.0.1` or be exactly `*`;
- the agent's shell has another `HOME` than cao-server, or this check fails there, for example
  without `awk` or `mv`. A failed check never stops the agent, also with `set -e`;
- the agent's shell is not bash, zsh or sh. The state is then `unsupported`.

Telemetry variables that are only in your shell don't count: CAO has always removed
`CLAUDE_CODE_ENABLE_TELEMETRY`, and `CLAUDE_CONFIG_DIR` too, on the line that starts Claude Code, so
without this feature such an agent sends nothing. **If your `claude` is your own wrapper that turns
telemetry on, CAO doesn't see that, and the records go to CAO instead.**

A launch never waits for the receiver and never fails because of telemetry. If no receiver is ready,
CAO only notes that. Otherwise it prepares for at most 2 seconds; after that the agent starts as
without telemetry.

## A Claude Code that you start by hand

```bash
cao-telemetry-receiver --connect-claude   # prints a command; a receiver must run
```

Run the printed `claude --settings <file>` for one Claude Code.

- The settings file holds a key that only allows sending records. It ends after 24 hours, and the
  receiver then deletes the file. If no receiver runs at that moment, the next start deletes it.
  Make a new file for each Claude Code; at most 64 keys work at a time.
- **CAO does not look at whether this Claude Code already sends its records somewhere else. With
  this file they go to CAO instead.** Metrics and traces are turned off for that run.
- If a proxy is set, `--connect-claude` requires at least one of `no_proxy` and `NO_PROXY`.
  Each list that is set must include `127.0.0.1` or be exactly `*`. If the check fails,
  `--connect-claude` makes no key. Run the printed command in the same shell with the same
  proxy settings. The check sees shell variables only.
- A managed policy of your organization stays above this file, also for the proxy.

## What is in the file

Each line is one standard OTLP JSON log export (`resourceLogs`). Claude Code's own names stay as
they are; see [its list of events](https://code.claude.com/docs/en/monitoring-usage). CAO adds
names under `cao.`: `cao.provider`, `cao.received_unix_nano`, and `cao.terminal.id` for an agent of CAO
or `cao.manual.id` for a Claude Code started by hand. `cao.agent.profile` is there only if the name of
the profile starts with a letter or digit, has at most 64 characters, all of them letters (`A-Z`,
`a-z`), digits, dots, dashes or underscores, and has no run of 6 or more digits.

Prompts, answers, tool input and output, paths, email addresses, account ids and error texts are not
stored. CAO keeps only fields on a fixed list, and checks each value:

- Events, built-in tools, error types, query sources, cache outcomes and models come from closed
  lists. The query sources include `generate_session_title`. The cache outcomes are `cold` and
  `hit`. Anything else is `other`, for example the names of your own subagents and MCP tools.
- Counts are whole numbers from 0. A time that can't be right is replaced by the time of arrival,
  and the record is marked with `cao.time.replaced`.
- IDs of sessions, prompts, requests, tool calls and agents stay as Claude Code sends them. CAO
  checks their shape, not what they mean.
- `cao.dropped.names` names fields that were left out, if they are on a fixed list of known
  names. `cao.dropped.other` counts the rest.

## Limits

- Other users can't read the keys or the records. Every program that runs as you can. The key of an
  agent is in one private file, never on a command line. It ends about 75 seconds after CAO has
  removed the agent and its pane is proven gone. If a pane dies but CAO still lists the agent, or if
  the pane can't be checked, the key stays valid until that changes. It only allows sending records.
- A record can be in the file twice, if the receiver was killed after the write and before the
  answer. Claude Code numbers its records in each process and gives no process ID, so compare
  `session.id`, `event.sequence` and `timeUnixNano` together.
- If a second Claude Code process in the same terminal resumes the same session and loses its first
  records, CAO can take both processes for one and miss the loss.
- The receiver answers only after a record is on disk, so a slow disk can delay its answers.
- Records from an outage can be lost. In one test, records that were almost 10 seconds old still
  arrived, and stops of a minute and more left gaps. That is no promise.
- A half line, left by a kill, is cut when the receiver starts again. The log says so.
- A file has at most 32 MiB, then it becomes `records-<number>.jsonl`. With more than 8 files, the
  oldest is deleted, and the log says so. A Claude Code that sends very much can push out older
  records of others.
- One request has at most 4 MiB and 5,000 records, and one line at most 8 MiB. What is larger is
  refused for good. So are requests without a length, which Claude Code sent before 2.1.212.
- Linux and macOS. A Claude Code in a container reaches the receiver only if it shares the
  machine's own `127.0.0.1` (host network).

## The receiver

One receiver runs per CAO home, as a process of its own. cao-server starts it, looks about every
minute whether it still runs, and never stops it, so a restart of cao-server loses no records. Its
messages are in `telemetry/receiver.log`. If that file is larger than 256 KiB when cao-server starts a
receiver, cao-server empties it first, so older messages are lost. After an update of CAO, stop the
receiver with `kill <number>`; the number is the first one in `telemetry/receiver.lock`. cao-server
starts the new version within about a minute. If the two versions don't fit, new agents start without
telemetry until then, and their state says "another version of the receiver is running, restart it".

It listens only on `127.0.0.1`, on a port that is chosen once and
kept in `telemetry/port`, so a restart does not disturb a running Claude Code. If another program
has taken the port, the receiver says so and stops, and no agent gets an address or a key. Free
the port, or stop every connected Claude Code and delete that file. It also stops if its folder or a
file in it belongs to someone else, is open to others, or has a second name; the log names it.

### If cao-server is a service

A service manager can stop all processes of a service together; systemd does so by default
(`KillMode=control-group`). Then each restart of cao-server also stops the receiver that it started.
The new cao-server starts a new one at once, on the same port, and running agents go on sending to
it, but records from the time between can be lost. To avoid that, run the receiver as a service of
its own. It must run as the user of cao-server and with the same `CAO_HOME_DIR`; then cao-server finds
it and starts none. Otherwise cao-server doesn't see it and starts its own.

```ini
[Unit]
Before=cao-server.service

[Service]
# The user of cao-server. Leave this line out in a user unit (systemctl --user).
User=<user of cao-server>
# Only if cao-server has a CAO_HOME_DIR: the same value.
Environment=CAO_HOME_DIR=/path/to/cao-home
ExecStart=/path/to/cao-telemetry-receiver
Restart=always
RestartSec=30
RestartPreventExitStatus=2
```

If cao-server was faster and started one itself, this service tries again every 30 seconds and takes
over when that one ends. Exit code 2 means that telemetry is off or the extra is missing; start the
service again after you turn telemetry on. An unreadable settings file exits with code 1.

## A timeline for every CLI

With `telemetry.enabled` on, cao-server also writes CAO's own history to
`telemetry/history.jsonl` under CAO_HOME_DIR. This works on the base install and
for CLIs that send no telemetry. Both local files contain one OTLP JSON logs
export per line. Read `history-*.jsonl` in archive order, then `history.jsonl`.
Records can arrive out of time order. Sort the log records numerically by
`timeUnixNano` for a timeline. History and native logs rotate independently.
Each keeps up to eight files of 32 MiB. Older files are removed as new files fill
up. File rotation uses size and file count, so a file can outlast the source
database's age window. CAO sends neither file anywhere in this release.

The first export reads the journal records still retained and marks them with
`cao.history.backfill`. After a restart, or when the reader sees telemetry turn
back on, it marks newly read rows already present at resume as backfill.
Launches and status observations use the journal's age window, including an
earlier launch that is still open. The writer skips older status observations
and reads larger batches while catching up. The journal has its own
recording setting and retention. A disabled journal, known pruning and
journal write failures are visible where CAO can detect them. A later remote exporter
will decide its own start position.

History includes observed launches, ends, reported outcomes, agent state
changes, dispatches, assignments and human waits. Status and journal records
carry the terminal ID when the source has one. Launch lifetime matching and
derived durations come in a follow-up. Failed starts before a launch record
is saved also remain outside this release's coverage.
An observation marked `cao.match=unknown` has no matching saved launch.

`cao.launch.id` uses the saved launch UUID where the database has one. Older
records use `cao.launch.legacy_id`, a local store identifier plus row ID.
`cao.terminal.id` can repeat. Use the launch ID to join launch observations.
Native records keep their own IDs. History is marked with `cao.history`, and
no prompts, answers, tool data, labels entered
by users, paths or credentials are included.

The reader checks its saved positions against the source rows. A restored copy
with matching rows resumes from those positions. If a row has changed or is
missing without evidence of journal pruning, the reader writes a
`database_replaced` gap, reads the retained window again and gives legacy
launches a new store identifier. That window can include launches also present
in the old database. A damaged `history-state.json` stops history export until
the file is removed. The next export starts from the retained window.

A crash between a file write and saving its position can repeat a record with
the same `cao.record.id`. Launch phases use the age window. Late ends and
outcomes are picked up by a sweep that can take longer on large launch tables.
A full disk or an unreadable database pauses history without delaying launches
or changing live state.
