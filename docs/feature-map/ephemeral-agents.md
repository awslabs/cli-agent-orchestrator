# Ephemeral agents

## What exists

The server creates bounded, creator-owned ephemeral profiles. Their lifecycle is
**create**, **claim**, **launch**, **release**, periodic **sweep**, and an **archive**
of creation and later events. Launch uses `assign` or `handoff`. By default a
creator recorded as a running YAML or script workflow step is refused; see
[Ephemeral agents](../ephemeral-agents.md) for the lifecycle and operator settings.

## How a user reaches it

`create_ephemeral_agent` in the CAO MCP server or `POST /ephemeral-agents` creates a
name; `POST /ephemeral-agents/{name}/claim` claims it. The creator launches it with
`assign` or `handoff`. The operator setting `ephemeral.allow_runtime_in_workflows`
defaults to false.

## How to drive it

Live workflow drive: **unverified**. In a scratch home with `ephemeral.enabled: true`,
start a workflow step and call `create_ephemeral_agent` from that step's terminal.
The response is HTTP 400 with
`runtime_ephemeral_disabled_in_workflows`. Set `allow_runtime_in_workflows: true`
and retry: the archive records `runtime_unapproved: true` and both IDs. The
isolated check (with the repository's test environment wrapper) is:

```bash
pytest -q --no-cov test/services/test_ephemeral_workflow_boundary.py test/mcp_server/test_create_ephemeral_agent.py
```

Actual isolated result (with `PYTHONPATH=src`):

```text
87 passed, 8 warnings in 4.96s
```

## What usually lies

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
  (`src/cli_agent_orchestrator/services/ephemeral_service.py:772`).
