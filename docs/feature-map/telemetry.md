# Telemetry

## What exists

`cao-telemetry-receiver` takes Claude Code's own log records on loopback and appends their metadata
to `telemetry/records.jsonl` in the CAO home. The code is `receiver.py`, `intake.py` and
`claude_filter.py` in `src/cli_agent_orchestrator/telemetry/`. See [telemetry](../telemetry.md).

## How a user reaches it

`cao config set telemetry.enabled true`, then `cao-telemetry-receiver`, then
`cao-telemetry-receiver --connect-claude` for a Claude Code that you start by hand.

## How to drive it

In a checkout, with a scratch CAO home and a stand-in for Claude Code:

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
- **No record arrives and Claude Code says nothing.** A managed policy or a proxy can keep the
  records away; Claude Code shows no error for that (unverified with the real CLI).
