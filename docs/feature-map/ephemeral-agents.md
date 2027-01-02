# Ephemeral agents

## What exists

The server creates bounded, creator-owned ephemeral profiles. Their lifecycle is
**create**, **claim**, **launch**, **release**, periodic **sweep**, and an **archive**
of creation and later events. Launch uses `assign` or `handoff`. By default a
creator recorded as a running YAML or script workflow step is refused; see
[Ephemeral agents](../ephemeral-agents.md) for the lifecycle and operator settings.
Declared `cao_workflow.ephemeral(...)` script steps instead create and claim
in-process without a creator terminal. Their ceiling defaults to `fs_read` and
`fs_list`, intersected with the run owner's delegation ceiling and any request
`caller_id` allowlist. Re-executing the same running step does not mistake its
own recorded child for a requester.

## How a user reaches it

`create_ephemeral_agent` in the CAO MCP server or `POST /ephemeral-agents` creates a
name; `POST /ephemeral-agents/{name}/claim` claims it. The creator launches it with
`assign` or `handoff`. The operator setting `ephemeral.allow_runtime_in_workflows`
defaults to false.
The optional `memory_family` on create shares agent-scope notes among helpers
in the same local family only when `memory.role_family.enabled=true` (default
false); otherwise it is stored but inert. See [memory scopes](../memory.md#memory-scopes).
Collected helpers retain their resolved family in the registry so later lessons
still reach that family; pre-existing rows without it need a verified live spec.

## How to drive it

Run these isolated tests from the checkout with the dev dependencies installed.
They use fake terminals and the production step recorders. No provider login or
server process is needed.

```bash
CAO_API_PORT=1 CAO_TUI_AUTOBUILD=0 uv run --no-sync pytest --no-cov -q test/services/test_ephemeral_workflow_boundary.py test/mcp_server/test_create_ephemeral_agent.py test/api/test_ephemeral_script_step.py test/services/test_ephemeral_script_claim.py
```

Expect the tests to pass, including `runtime_ephemeral_disabled_in_workflows`.
To observe the refusal in a live workflow, first enable ephemeral agents in an
isolated CAO home and sign in to a provider with the CAO MCP tool available. Run a script workflow whose step calls `create_ephemeral_agent` to obtain the refused plan ID. A person must approve that plan
before the second run can start the step. Follow [workflow plan approval](../workflows.md#plan-approval-script-tier)
and [ephemeral helper setup](../ephemeral-agents.md) for the live check.

## What usually lies

- **Symptom:** The helper prompt omits family-sharing guidance. **Cause:**
  Memory or role families are disabled, or `CAO_MEMORY_API_URL` points at a
  remote memory owner, so this server cannot promise local family sharing.
  **Fix:** Enable memory and role families for local guidance; with remote
  memory, check the memory owner's registry and setting instead of assuming
  the local helper spec controls remote scope.

- **Symptom:** a delegated child can create despite the default. **Cause:** only its
  own terminal ID is checked against the live run registry, not inherited environment
  markers (`src/cli_agent_orchestrator/services/script_runner.py:611`). **Fix:**
  use its recorded tool allowlist to limit delegation; do not rely on this detector
  to constrain children.
- **Symptom:** a step terminal may create after its run settles or disappears.
  **Cause:** only running runs and running steps still in the registry match
  (`src/cli_agent_orchestrator/services/script_runner.py:615`). **Fix:** treat this
  check as advisory, not as an authorization boundary, and keep the feature off
  unless the operator accepts the documented limitations
  (`src/cli_agent_orchestrator/services/ephemeral_service.py`, `runtime_ephemeral_disabled_in_workflows`;
  [operator settings](../ephemeral-agents.md#operator-settings)).
- **Symptom:** a timed-out YAML step worker can create during a later retry.
  **Cause:** completion timeout leaves that worker alive; the next attempt replaces
  its recorded terminal ID (three retries by default), so the earlier worker is
  no longer matched. **Fix:** tear down timed-out workers separately; treat the
  refusal as advisory ([limits](../ephemeral-agents.md#operator-settings)).
