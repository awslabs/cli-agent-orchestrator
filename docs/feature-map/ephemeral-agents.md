# Ephemeral agents

## What exists

The server creates bounded, creator-owned ephemeral profiles. By default a creator
recorded as a running YAML or script workflow step is refused; see
[operator settings](../ephemeral-agents.md#operator-settings).

## How a user reaches it

`create_ephemeral_agent` in the CAO MCP server or `POST /ephemeral-agents` creates a
name. The operator setting `ephemeral.allow_runtime_in_workflows` defaults to false.

## How to drive it

In a scratch home with `ephemeral.enabled: true`, start a workflow step and call
`create_ephemeral_agent` from that step's terminal. The response is HTTP 400 with
`runtime_ephemeral_disabled_in_workflows`. Set `allow_runtime_in_workflows: true`
and retry: the archive records `runtime_unapproved: true` and both IDs. The
isolated equivalent is
`pytest -q --no-cov test/services/test_ephemeral_workflow_boundary.py test/mcp_server/test_create_ephemeral_agent.py`.

## What usually lies

- A delegated child of a step agent can create despite the default: detection checks
  the creator's live terminal ID in the run registry, not inherited environment
  variables. The child remains bounded by its recorded allowlist
  (`services/script_runner.py`, `workflow_step_of_terminal`).
- A settled step or a run removed from the process-local registry is not matched.
  This is an advisory detector, not an authorization boundary
  (`services/script_runner.py`, `workflow_step_of_terminal`).
