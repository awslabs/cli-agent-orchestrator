---
name: cao-ephemeral-delegation
description: Decide whether to delegate a task to a temporary ephemeral child or to
  an installed CAO agent profile, write the child's spec, and recover safely when an
  assign or handoff of an ephemeral child fails or its response is lost. Use when a
  supervisor considers create_ephemeral_agent, when cao-agent-routing finds no
  credible installed profile, or when a delegation to an ephemeral child returns an
  error, times out, or loses its response.
compatibility: Requires cao-server running at localhost:9889 and cao-mcp-server configured on the agent.
---

# CAO Ephemeral Delegation

Ephemeral agents are temporary, creator-owned profiles. You create one with
`create_ephemeral_agent`, then launch the returned name once with `assign` or
`handoff`. This skill covers when an ephemeral child fits, how to write its spec,
and how to recover when a launch fails. Routing to installed profiles stays in
`cao-agent-routing`; dispatch mechanics stay in `cao-supervisor-protocols`.

## Step 0: Check That Ephemeral Agents Are Available

`ephemeral.enabled` defaults to false, and only the operator turns it on. If
`create_ephemeral_agent` is not among your tools, ephemeral agents are off for you
(or your MCP connection started before they were turned on). In that case do not
try to create a child: route the task with `cao-agent-routing` and installed
profiles only. If a create is refused with `ephemeral_disabled`, stop using
ephemeral agents for the rest of the session and route with `cao-agent-routing`.

Ephemeral agents are experimental. Their limits are in
[Ephemeral agents](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/ephemeral-agents.md).

## Choosing Between an Ephemeral Child and an Installed Profile

Start with `cao-agent-routing` and `find_profiles`. Then decide:

**Use an ephemeral child** when the task is narrow and self-contained, and at
least one of these holds:

- it needs fewer tools than the closest installed profile;
- no installed profile is a credible match;
- it needs an output contract written for this one task.

A read-only investigation is the clearest case only when the child's tool list
is actually enforced. Read the `enforcement` field in the
`create_ephemeral_agent` response: `hard` means the provider refuses tools
outside the recorded list, while `advisory` means the limits are prompt-only
(on Codex the child runs `--yolo` with a shell). Treat any value you do not
recognize as `advisory`, and do not rely on an advisory child to stay read-only.

**Use an installed profile** when any of these holds:

- the work is a fixed-role chore that already runs on a small model, such as a
  routine git chore;
- it needs Kiro-specific setup, provider configuration, MCP servers, skills or
  hooks, none of which an ephemeral child can be given;
- it needs one long-lived worker that handles several tasks;
- the user named the agent that should do the work. Keep that agent.

**Ask first** when the task is ambiguous: you cannot tell whether it is narrow
and self-contained, or which of the rules above applies. Ask the user or your
creator before creating anything.

An ephemeral delegation costs you more than an installed one: two tool calls
instead of one, a spec you have to write, and refusals that installed profiles do
not have. Prefer the installed profile when both fit equally well.

## Writing the Spec

Call `create_ephemeral_agent` with:

- `purpose`: 3 to 32 characters, a lowercase letter followed by lowercase
  letters, digits or underscores (`^[a-z][a-z0-9_]{2,31}$`). It becomes part of
  the generated name.
- `brief`: the child's role, its constraints, and the output contract it must
  return.
- `tools`: the fewest tools that do the job, chosen from `fs_read`, `fs_list`,
  `fs_write`, `execute_bash` and `web_fetch`, and never more than you hold
  yourself. Omit `tools` to request `fs_read` and `fs_list`.
- `provider` (optional): the provider that runs the child, or `auto`. If
  omitted, the child uses your own provider, which must be in
  `ephemeral.allowed_providers` (default `["claude_code"]`).
- `description` (optional, at most 280 characters).

Put the task itself in the `message` of `assign` or `handoff`, not in the brief.
The brief describes the child's role and output contract, while the message
carries this one task, and keeping task details out of the brief also keeps it
under the brief size limit. Never put credentials or other
secrets in the brief, description or purpose.

Do not set `model_tier` or `effort` unless the user or operator asked for them.

Example: a read-only investigation.

```json
{
  "purpose": "review_auth_module",
  "brief": "Role: read-only reviewer of the authentication module. Constraints: do not modify files or run commands. Output contract: a list of findings, each with file path, line number and a one-sentence explanation.",
  "tools": ["fs_read", "fs_list"]
}
```

Example: a task that needs a written report.

```json
{
  "purpose": "summarize_build_logs",
  "brief": "Role: build-log summarizer. Constraints: read only the log files named in the task. Output contract: a Markdown file listing each failing step with its first error line.",
  "tools": ["fs_read", "fs_list", "fs_write"]
}
```

The create response contains the generated `name`, of the form
`<band>-<purpose>-<four-hex-digits>`. Copy that name exactly and pass it as
`agent_profile` to `assign` or `handoff`. Each name launches once.

## Launch and Cleanup

- Prefer `handoff`. On success it tears the worker down and releases the name.
- Use `assign` only for parallel work. Delete the child with `delete_terminal`
  once you have its result.

## Recovery

A failed or lost response does not prove that no worker exists. `assign` has no
idempotency key, and a retried `assign` gets `already_claimed`.

After a failed or ambiguous `assign` or `handoff`, or a lost response:

1. Do not create a second child for the same task yet.
2. If `handoff` returned `pending=True`, the worker may still be running. Poll
   `get_handoff_result` with the returned `job_id` until it finishes, before you
   inspect or delete anything.
3. Otherwise use the `terminal_id` from the `assign` or `handoff` result when
   you have one. If you have neither a `terminal_id` nor a `job_id`, do not
   guess: the default supervisor role has no shell, and no MCP tool lists the
   session's workers. Ask the user or operator to list them with
   `cao session status <session> --workers`. When the session has an ephemeral
   worker, the table adds an `EPHEMERAL` column with `yes` on those rows, and
   `--json` marks them `"ephemeral": true`.
4. Find the child by the exact name you created, shown in the `AGENT` column
   (`agent_profile` in `--json`), or by the `terminal_id` you already have.
5. If it exists, delete it with `delete_terminal` once you no longer need it, or
   inspect it first. Inspecting with `cao session status <session> --terminal
   <id>` needs a shell; without one, ask the user or operator to run that check.
   A `handoff` that timed out or whose worker errored can leave a launched
   worker; handle it the same way.
6. Only after that check, decide whether the task still needs a new child.
7. Report any name you created but did not launch, so it can be cleaned up.

## Refusals

| Rule | What to do |
|------|------------|
| `ephemeral_disabled` | Ephemeral agents are off. Route with `cao-agent-routing`. |
| `invalid_spec` | Fix the field the message names, or remove the extra field. |
| `tool_exceeds_creator` | Ask for fewer tools, or use an installed profile. |
| `secret_detected` | Remove the credential-like text. Never retry with it. |
| `brief_too_large` | Shorten the brief; move task details into the message. |
| `unknown_ephemeral`, `ephemeral_expired` | The name is gone. Follow Recovery before creating a replacement. |
| `already_claimed` | The name was already launched, or its claim is still in progress. Follow Recovery; do not create a second child first. If no worker exists, retry the same name after `claim_lease_seconds`. |
| `provider_not_allowed` | The provider is not in `ephemeral.allowed_providers`. Set `provider` to an allowed one, or ask the operator. |
| `provider_unsupported` | That provider cannot run ephemeral agents. Set `provider` explicitly to a supported one. |
| `max_live_exceeded` | The session is at `ephemeral.max_live_per_session`. Delete finished children, then retry. |
| `store_busy` | The store lock was busy. Retry the create. |
| `name_space_exhausted` | No free name was found for this purpose. Retry the create. |
| `runtime_ephemeral_disabled_in_workflows` | A running workflow step cannot create ephemeral agents unless the operator opted in. Route with `cao-agent-routing`. |
| `policy_config_error:<key>` | An operator setting is invalid. Stop and report it; do not retry until the operator fixes it. |
| `claim_expired` | The claim lapsed before the worker was bound, and no terminal was created. Retry the same name if it is pending again; otherwise create a new child. |
| `policy_changed_since_create:<rule>` | Policy changed after the create and the name was collected. Follow Recovery, then create a new child if one is still needed. |
| `unexpected_failure` | The launch failed for an unclassified reason. Follow Recovery before creating another child. |

The full list of create and launch refusals is in
[Ephemeral agents](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/ephemeral-agents.md).
