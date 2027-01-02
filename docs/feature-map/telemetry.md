# Telemetry

## What exists

`cao-telemetry-receiver`, in `src/cli_agent_orchestrator/telemetry/`: `receiver.py` (the process),
`intake.py` (its files), `claude_filter.py` (what is kept), `coverage.py` (what is missing) and
`launch.py` (cao-server's side: it starts the receiver and connects each Claude Code agent). See
[telemetry](../telemetry.md). The background history reader in `history.py` writes
CAO’s retained observations for every CLI to [history.jsonl](../telemetry.md#a-timeline-for-every-cli).

## How a user reaches it

The setting `telemetry.enabled`. `cao session status` and the `telemetry` field of a terminal show what
arrived. View the private `telemetry/history.jsonl` for CAO’s own timeline.
For a Claude Code started by hand: `cao-telemetry-receiver --connect-claude`.

## How to drive it

The receiver alone, in a checkout, with a scratch CAO home and a stand-in for Claude Code. For an
agent of CAO, put a `claude` that runs the same stand-in first on the `PATH` of a scratch cao-server.

```bash
export CAO_HOME_DIR="$(mktemp -d)"
uv run cao config set telemetry.enabled true
uv run cao-telemetry-receiver & sleep 5
run="$(uv run cao-telemetry-receiver --connect-claude)" && echo "$run"
uv run python test/telemetry/fake_claude.py ${run#claude }
grep -o '"event.sequence","value":{"intValue":"[0-9]*"}' "$CAO_HOME_DIR/telemetry/records.jsonl"
kill "$(cut -d' ' -f1 "$CAO_HOME_DIR/telemetry/receiver.lock")"
```

Output:

```text
2026-12-30T11:02:20+0000 receiving on 127.0.0.1:21060
claude --settings /tmp/…/telemetry/launches/8da7e016.settings.json
fake claude ready
"event.sequence","value":{"intValue":"0"}
"event.sequence","value":{"intValue":"1"}
"event.sequence","value":{"intValue":"2"}
```

The history reader can be exercised with a scratch SQLite database.

```bash
CAO_API_PORT=1 CAO_TUI_AUTOBUILD=0 CAO_TEST_REAL_HOME=0 \
  pytest -q test/telemetry/test_history.py::test_silent_cli_history_is_private_and_backfilled
```

The test checks the records saved to a private `history.jsonl` and verifies that a second
pass leaves the file unchanged.

## What usually lies

- **The saved port answers, but another program holds it.**
  CAO checks the lock holder (`_receiver` in `telemetry/intake.py`). Free the port, or follow
  the steps for changing it in [the receiver guide](../telemetry.md#the-receiver).
- **The launch says `kept_elsewhere`.** CAO preserves a telemetry or proxy route from user, project
  or managed settings (`existing_route` in `telemetry/launch.py`). Review those
  settings and check the shell's loopback exception using [the telemetry guide](../telemetry.md#when-cao-leaves-an-agent-alone).
- **Coverage can show uncertainty after `/clear`.** CAO joins the two IDs when one export and scope
  contain the consecutive boundary records in rising time order (`add_batch` in
  `telemetry/coverage.py`). Check the sequence numbers in the stored records before counting
  missing records.
- **No record arrives and Claude Code says nothing.** CAO shows `silent` after two minutes or
  once the launch ends if that happens sooner
  (`judge` in `telemetry/coverage.py`). An unseen managed policy could prevent export (unverified with
  the real CLI). Check Claude Code's effective settings and `telemetry/receiver.log`.
- **History records can appear out of time order.** Sort log records numerically by `timeUnixNano`.
  A restored database resumes from matching checkpoint rows or produces a `database_replaced`
  gap before rereading retained history. Archives rotate by size and count. See
  [history coverage](../telemetry.md#a-timeline-for-every-cli).
