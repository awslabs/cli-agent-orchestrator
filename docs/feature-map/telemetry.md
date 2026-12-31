# Telemetry

## What exists

`cao-telemetry-receiver`, in `src/cli_agent_orchestrator/telemetry/`: `receiver.py` (the process),
`intake.py` (its files), `claude_filter.py` (what is kept), `coverage.py` (what is missing) and
`launch.py` (cao-server's side: it starts the receiver and connects each Claude Code agent). See
[telemetry](../telemetry.md).

## How a user reaches it

The setting `telemetry.enabled`. `cao session status` and the `telemetry` field of a terminal show what
arrived. For a Claude Code started by hand: `cao-telemetry-receiver --connect-claude`.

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

## What usually lies

- **The port answers, but it is not CAO.** Another program took the saved port. `receiver_port()`
  in `intake.py` trusts only the lock file of the process that holds the lock.
- **A session ID can change within one sequence.** After `/clear`, CAO can count both IDs together
  when the same export and scope contain the consecutive boundary records in rising time order.
- **No record arrives and Claude Code says nothing.** The state is `silent` after 2 minutes. A managed
  policy that CAO can't see can keep records away; Claude Code shows no error for that (unverified
  with the real CLI).
