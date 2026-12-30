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

- The settings file holds a key that only allows sending records. It ends after 24 hours. Only you
  can read the file, and the key is in no other place. Make a new file for each Claude Code.
- **CAO does not look at whether this Claude Code already sends its records somewhere else. With
  this file they go to CAO instead.** Metrics and traces are turned off for that run.
- A managed policy of your organization stays above this file.
- If your shell sets a proxy, `NO_PROXY` must name `127.0.0.1`, or no record arrives.

CAO does not start the receiver yet, and agents that CAO launches do not use it yet.

## What is in the file

Each line is one standard OTLP JSON log export (`resourceLogs`). Claude Code's own names stay as
they are; see [its list of events](https://code.claude.com/docs/en/monitoring-usage). CAO adds
names under `cao.`: `cao.provider`, `cao.manual.id`, `cao.received_unix_nano`.

Prompts, answers, tool input and output, paths, email addresses, account ids and error texts are not
stored. CAO keeps only fields on a fixed list, and only when the value has the expected shape. The
names of other fields are in `cao.dropped.names` (at most 40), the rest is counted in
`cao.dropped.other`. So a new field, a model name that is not a Claude name, and the names of your
own subagents, plugins and MCP servers are left out.

## Limits

- The receiver answers after the records are on disk. A record can be in the file twice, if the
  receiver was killed between the two: `session.id` with `event.sequence` tells them apart.
- Claude Code tries again for about 10 seconds. Records from a longer outage are lost. A jump in
  `event.sequence` shows that something is missing, not exactly what.
- A file has at most 32 MiB, then it becomes `records-<time>.jsonl`. With more than 8 files, the
  oldest is deleted. One request has at most 4 MiB and 5,000 records.
- Linux and macOS, on the same machine: a Claude Code in a container does not reach the receiver.

## Run it as a service

One receiver runs per CAO home. It listens only on `127.0.0.1`, on a port that is chosen once and
kept in `telemetry/port`, so a restart does not disturb a running Claude Code. If another program
has taken the port, the receiver says so and stops, and `--connect-claude` gives out no key. Free
the port, or stop every connected Claude Code and delete that file.

```ini
[Service]
ExecStart=/path/to/cao-telemetry-receiver
Restart=on-failure
RestartPreventExitStatus=2
```

Exit code 2 means that telemetry is off or the extra is missing. When you turn telemetry off, the
receiver ends by itself once the last key has ended; stop it to end it now. After an update of CAO,
restart it.
