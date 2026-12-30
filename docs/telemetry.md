# Claude Code's own telemetry in a local file

Claude Code can send log records about its work: which model it called, how many tokens it used,
what it cost, how long a tool ran. `cao-telemetry-receiver` takes these records on your own machine
and appends their metadata to one file. It is off by default. Nothing leaves the machine.

This is not CAO's own tracing; for that see [OpenTelemetry setup](setup/otel.md).

## Turn it on

```bash
pip install 'cli-agent-orchestrator[otel]'
cao config set telemetry.enabled true
cao-telemetry-receiver                    # stays in the foreground
cao-telemetry-receiver --connect-claude   # in a second terminal: prints a command
```

Run the printed `claude --settings <file>` for one Claude Code. Its records are then in
`~/.aws/cli-agent-orchestrator/telemetry/records.jsonl`.

- The settings file holds a key that only allows sending records. It ends after 24 hours, and the
  receiver then deletes the file. If no receiver runs at that moment, the next start deletes it.
  Make a new file for each Claude Code; at most 64 keys work at a time.
- Other users can't read the key or the records. Every program that runs as you can.
- **CAO does not look at whether this Claude Code already sends its records somewhere else. With
  this file they go to CAO instead.** Metrics and traces are turned off for that run.
- Run the printed command in the same shell. If a proxy is set there, `NO_PROXY` must name
  `127.0.0.1`, and `no_proxy` too if it is set; otherwise the command stops and makes no key. It does
  not see a proxy that is set in Claude Code's own settings.
- A managed policy of your organization stays above this file, also for the proxy.

CAO does not start the receiver yet, and agents that CAO launches do not use it yet.

**On a machine that you share with other people, don't turn it on.** If the receiver is stopped and
another program on this machine takes its port, that program gets the records that a running Claude
Code sends.

## What is in the file

Each line is one standard OTLP JSON log export (`resourceLogs`). Claude Code's own names stay as
they are; see [its list of events](https://code.claude.com/docs/en/monitoring-usage). CAO adds
names under `cao.`: `cao.provider`, `cao.manual.id`, `cao.received_unix_nano`.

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

- A record can be in the file twice, if the receiver was killed after the write and before the
  answer. Claude Code numbers its records in each process and gives no process ID, so compare
  `session.id`, `event.sequence` and `timeUnixNano` together.
- Records from an outage can be lost. In one test, records that were almost 10 seconds old still
  arrived, and stops of a minute and more left gaps. That is no promise. A jump in `event.sequence`
  shows a gap, not how many records are lost or why.
- A half line, left by a kill, is cut when the receiver starts again. The log says so.
- A file has at most 32 MiB, then it becomes `records-<number>.jsonl`. With more than 8 files, the
  oldest is deleted, and the log says so. A Claude Code that sends very much can push out older
  records of others.
- One request has at most 4 MiB and 5,000 records, and one line at most 8 MiB. What is larger is
  refused for good. So are requests without a length, which Claude Code sent before 2.1.212.
- Linux and macOS. A Claude Code in a container reaches the receiver only if it shares the
  machine's own `127.0.0.1` (host network).

## Run it as a service

One receiver runs per CAO home. It listens only on `127.0.0.1`, on a port that is chosen once and
kept in `telemetry/port`, so a restart does not disturb a running Claude Code. If another program
has taken the port, the receiver says so and stops, and `--connect-claude` gives out no key. Free
the port, or stop every connected Claude Code and delete that file. It also stops if its folder or a
file in it belongs to someone else, is open to others, or has a second name; the log names it.

```ini
[Service]
ExecStart=/path/to/cao-telemetry-receiver
Restart=on-failure
RestartPreventExitStatus=2
```

Exit code 2 means that telemetry is off or the extra is missing. When you turn telemetry off, the
receiver ends by itself once the last key has ended; stop it to end it now. After an update of CAO,
restart it.
