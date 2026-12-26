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

For a live drive, start a **scratch** CAO server on port 19889 with its own
`CAO_HOME_DIR`, set `ephemeral.enabled` to JSON `true` in that home's
`settings.json`, and use an authenticated provider that can call CAO MCP tools:

```bash
export CAO_HOME_DIR="$(mktemp -d)" CAO_API_PORT=19889
cao init
# Set ephemeral.enabled to true in this scratch home's settings.json.
cao-server --port 19889
```

For family sharing, enable `memory.role_family.enabled` in the same isolated
home and pass `memory_family="builder"` to two helper creates. An agent-scope
lesson written by one is recallable by the other, not by another family.

In another terminal with the same scratch `CAO_HOME_DIR` and `CAO_API_PORT`,
create a script workflow whose step calls the MCP tool (the operator must approve
the workflow plan before the run; see
[workflow approval](../workflows.md#plan-approval-script-tier)):

```python
from cao_workflow import emit_output, run_step

result = run_step(
    "claude_code", "developer",
    "Call create_ephemeral_agent with purpose 'check', brief 'Check only', "
    "and tools ['fs_read']. Report its refusal rule only.",
)
emit_output({"result": result.output})
```

Save this draft as `ephemeral-check.py`, then run:

```bash
cao workflow create ephemeral-check --from-file ./ephemeral-check.py
cao workflow run ephemeral-check
```

The step's MCP result is `{success: false, rule:
"runtime_ephemeral_disabled_in_workflows"}`; a direct
`POST /ephemeral-agents` with the step's `caller_id` returns HTTP 400 with the
same rule. An operator who sets `allow_runtime_in_workflows: true` permits the
create and the archive records `runtime_unapproved: true` plus both IDs.

**Live drive unverified here:** `mock_cli` prints prompts but does not invoke MCP
tools, and this isolated check has no authenticated interactive provider. No
live server or provider is started by the tests below. They use fake terminals,
the production step recorders, and a mocked HTTP/MCP relay instead.

From the repository root, install the test dependencies with `uv sync --locked --all-extras --dev`, then run
the isolated check with the repository's normal pytest tooling:

```bash
uv run pytest --no-cov -q test/services/test_ephemeral_workflow_boundary.py test/mcp_server/test_create_ephemeral_agent.py
uv run pytest --no-cov -q test/api/test_ephemeral_script_step.py test/services/test_ephemeral_script_claim.py
```

Recorded results for commit `7165c3ced6bcaa926704251db57f86e12e27bd66`
with scratch pytest homes (`--no-cov`, `-p no:cacheprovider`):

```text
test/services/test_ephemeral_workflow_boundary.py test/mcp_server/test_create_ephemeral_agent.py: 89 passed, 7 warnings
test/api/test_ephemeral_script_step.py test/services/test_ephemeral_script_claim.py: 50 passed, 2 warnings
```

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
