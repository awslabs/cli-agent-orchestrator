# Claude Code's own telemetry in a local file

Claude Code can send log records about its work: which model it called, how many tokens it used,
what it cost, how long a tool ran. With one setting, CAO takes these records from the Claude Code
agents that it launches, and appends their metadata to one file on your machine. It is off by
default. Nothing leaves the machine.

This is not CAO's own tracing; for that see [OpenTelemetry setup](setup/otel.md).

## Turn it on

```bash
pip install 'cli-agent-orchestrator[otel]'   # in the environment of cao-server; then restart it
cao config set telemetry.enabled true
```

Within about a minute cao-server starts the receiver. Claude Code agents that you launch after that
send their records to it, and the records are in
`~/.aws/cli-agent-orchestrator/telemetry/records.jsonl`. Agents that already run are not changed.

**On a machine that you share with other people, don't turn it on.** If the receiver is stopped and
another program on this machine takes its port, that program gets the records that a running Claude
Code sends.

To turn it off, set `telemetry.enabled` to `false`. New agents then start as before. Agents that
already send go on until they end, and then the receiver ends too.

## See what arrived

`cao session status <session>` shows one line for the agent, and the terminal in the API and in
`--json` has a `telemetry` field:

```text
Telemetry: received, 214 records, gap in the record numbers: 80-93
```

| State | Meaning |
|---|---|
| `waiting` | The agent is new and nothing has arrived yet. |
| `received` | Records arrived. `gaps` lists missing record numbers. |
| `silent` | Records were expected, but none came within 2 minutes. |
| `kept_elsewhere` | Claude Code has its own telemetry settings, or a proxy is in the way. CAO changed nothing. |
| `unsupported` | CAO can't take telemetry from this CLI yet, or the agent runs in a container. |
| `intake_unavailable` | The receiver did not run when the agent was launched, or does not run now. |

A gap shows which numbers are missing, not why. Claude Code numbers its records in each process, but
names only the session. CAO keeps sessions and process starts apart as far as the numbers and times
show them. If that leaves a doubt, for example after `/clear` or a resumed session, `gaps_unknown` is
true and the line says "unknown whether some are missing" or "more may be missing". It never means
that nothing is missing.

A change of the state or of the gaps is also a line in the file, with the event name
`cao.telemetry.coverage` and the fields `cao.coverage.state`, `.reason`, `.gaps` and
`.gaps_unknown`.

## When CAO leaves an agent alone

CAO replaces the whole log route of an agent or nothing. The agent starts as without telemetry, with
the state `kept_elsewhere`, if

- the settings of the user, the project or a managed policy name anything about telemetry, or can't
  be read. A policy that only sets other things doesn't count;
- a proxy is set there or in the environment of the agent, and `NO_PROXY` does not name `127.0.0.1`
  (and `no_proxy` too, if it is set).

Telemetry variables that are only in your shell don't count: CAO has always removed
`CLAUDE_CODE_ENABLE_TELEMETRY` from the line that starts Claude Code, so without this feature such an
agent sends nothing. This was checked with bash. Two cases are different, and CAO then takes the
records over without a word: a shell without `unset`, such as fish, and a `claude` that is your own
wrapper and turns telemetry on itself.

CAO can't see a variable that a shell startup file sets. A proxy there can keep the records away; the
state is then `silent`.

A launch never waits for the receiver and never fails because of telemetry.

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
- Run the printed command in the same shell. If a proxy is set there, `NO_PROXY` must name
  `127.0.0.1`, and `no_proxy` too if it is set; otherwise the command stops and makes no key. It does
  not see a proxy that is set in Claude Code's own settings.
- A managed policy of your organization stays above this file, also for the proxy.

## What is in the file

Each line is one standard OTLP JSON log export (`resourceLogs`). Claude Code's own names stay as
they are; see [its list of events](https://code.claude.com/docs/en/monitoring-usage). CAO adds
names under `cao.`: `cao.provider`, `cao.received_unix_nano`, and `cao.terminal.id` with
`cao.agent.profile` for an agent of CAO, or `cao.manual.id` for a Claude Code started by hand.

Prompts, answers, tool input and output, paths, email addresses, account ids and error texts are not
stored. CAO keeps only fields on a fixed list, and checks each value:

- Events, built-in tools, error types, query sources and models come from closed lists. Anything
  else is `other`, for example the names of your own subagents and MCP tools.
- Counts are whole numbers from 0. A time that can't be right is replaced by the time of arrival,
  and the record is marked with `cao.time.replaced`.
- IDs of sessions, prompts, requests, tool calls and agents stay as Claude Code sends them. CAO
  checks their shape, not what they mean.
- `cao.dropped.names` names fields that were left out, if they are on a fixed list of documented
  names. `cao.dropped.other` counts the rest.

## Limits

- Only Claude Code for now.
- Other users can't read the keys or the records. Every program that runs as you can. The key of an
  agent is in one private file, never on a command line, and ends 15 seconds after the agent.
- A record can be in the file twice, if the receiver was killed after the write and before the
  answer. Claude Code numbers its records in each process and gives no process ID, so compare
  `session.id`, `event.sequence` and `timeUnixNano` together.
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
messages are in `telemetry/receiver.log`. After an update of CAO, stop it (its process number is the
first one in `telemetry/receiver.lock`); cao-server starts the new version within about a minute.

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
its own. cao-server finds it and starts none.

```ini
[Unit]
Before=cao-server.service

[Service]
ExecStart=/path/to/cao-telemetry-receiver
Restart=always
RestartSec=30
RestartPreventExitStatus=2
```

If cao-server was faster and started one itself, this service tries again every 30 seconds and takes
over when that one ends. Exit code 2 means that telemetry is off or the extra is missing; start the
service again after you turn telemetry on.
