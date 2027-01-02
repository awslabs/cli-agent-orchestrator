---
name: cao-supervisor-protocols
description: Coordinate, delegate, and split work across CAO worker agents as a supervisor. Use when choosing between assign (async fire-and-forget) and handoff (sync wait-for-result), fanning tasks out to parallel specialists, managing idle-based inbox delivery, or debugging why worker callbacks aren't arriving. Covers dispatch patterns, result collection, and multi-agent orchestration planning. Not for worker-side task execution, creating skills, managing plugins, or session lifecycle (cao launch/shutdown).
compatibility: Requires cao-server running at localhost:9889 and cao-mcp-server configured on the agent.
---

# CAO Supervisor Protocols

Use this skill when supervising worker agents through CLI Agent Orchestrator.

This skill covers how supervisors should dispatch work, decide between `assign` and `handoff`, and receive worker results without blocking inbox delivery.

## Core MCP Tools

From `cao-mcp-server`, supervisors orchestrate work with:

- `assign(agent_profile, message)` for asynchronous work that returns immediately
- `handoff(agent_profile, message)` for synchronous work that blocks until the worker finishes
- `send_message(message, receiver_id=None)` for direct messages — `receiver_id` defaults to the terminal that created yours via handoff/assign
- `answer_user_prompt(terminal_id, answer)` for answering a Hermes worker that reports `waiting_user_answer`

Your own terminal ID is available in the `CAO_TERMINAL_ID` environment variable. CAO appends it to assigned task messages and records it on worker terminals automatically, so you rarely need to handle it yourself.

## Do It Directly or Delegate

Delegating has a fixed cost: routing the message, starting a worker, and the worker's own verification. Choose by the shape of the task:

- Do a small, fully specified change yourself when you can run its checks. Example: a one-line dependency floor plus a relock.
- Delegate when parallel work saves wall-clock time, when the task needs a specialist profile, or when an independent review is worth the wait.

Your agent profile's rules take priority over this heuristic: `code_supervisor`, for instance, always delegates coding and never writes code itself.

Measured on [#1119](https://github.com/awslabs/cli-agent-orchestrator/pull/1119): the same dependency-floor change took 1m 18s done directly and about 2m 57s routed through a conductor to a developer seat. Both produced byte-identical lockfiles. The delegated result had the better code comment, which is the value an independent pass adds.

## Gotchas

| Mistake | Fix |
|---------|-----|
| Keeping the terminal busy after `assign` — polling in a loop, or running `sleep`/`echo` to wait. | Inbox messages are delivered when your terminal goes **idle**. Dispatch everything first, then end the turn. |
| Answering a Hermes worker that reports `waiting_user_answer` with `assign`, `handoff` or `send_message`. | Use `answer_user_prompt(terminal_id, answer)` with the exact selection to submit, such as `1` or `o`. |
| Doing a small coding task yourself because the do-or-delegate heuristic allows it, on a profile that forbids it. | Your agent profile's rules win. `code_supervisor`, for instance, always delegates coding. |
| Treating a `send_message` callback as proof the work landed, when the worker wrote files. | Ask workers for the deliverable up front, and for **absolute paths** in the callback message. |
| Assuming you must hand-write callback instructions into every assigned message. | CAO appends your terminal ID and records you as the worker's caller automatically. An explicit callback ID is optional emphasis; it is required only when `CAO_ENABLE_SENDER_ID_INJECTION=false`. |

## Choosing Between Assign and Handoff

Use `assign` when the worker should continue independently and report back later. This is the normal pattern for fan-out work or parallel execution.

Use `handoff` when the next step is blocked on the worker result. The orchestrator waits for completion, captures the worker output, and returns it directly to the supervisor.

Typical pattern:

- Use `assign` for analysis, research, or code changes that can run in parallel.
- Use `handoff` for report generation, blocking review steps, or any task where you need the result before you can continue.

## Idle-Based Message Delivery

Assigned workers usually return results through `send_message`. Those inbox messages are delivered to the supervisor automatically when the supervisor terminal becomes idle.

This means supervisors should:

- Dispatch all planned worker tasks first
- Finish the turn after dispatching work
- Avoid running placeholder shell commands just to wait
- Read messages that arrive during a long turn with `read_inbox`: read every page, act on them, then call it again with `mark_read` set to the ids you dealt with. Those are never typed to you again. A message you don't mark is typed later.
- Expect several waiting messages in one turn. A `[CAO inbox · <tag>]` line then says how many there are, and each has its own label with that tag. Handle every one, and answer each sender that asks for a reply.

Do not keep the terminal busy with `sleep`, `echo`, or similar commands while waiting. A busy terminal delays inbox delivery.

If you need multiple worker results, dispatch them all first, then end the turn. Do not poll manually in a loop.

## Callback Pattern

By default, CAO appends your terminal ID and callback instructions to every assigned message automatically, and records your terminal as the worker's caller — workers can reply with `send_message` without a `receiver_id`. You do not need to hand-write callback instructions.

You may still include an explicit callback ID in the task message for emphasis:

```text
Analyze dataset A. Send results back to terminal abc123 using send_message.
```

If your deployment disables the automatic suffix (`CAO_ENABLE_SENDER_ID_INJECTION=false`), the explicit pattern above is required: the structural caller record still works, but the worker gets no in-message reminder.

## Direct Supervisor Communication

Use `send_message` when you need to contact an existing terminal directly rather than spawning a new worker.

Examples:

- Relay follow-up instructions to a worker you already created.
- Forward a worker result to another coordinator terminal.
- Send a concise status update to a collaborating supervisor.

When sending direct messages, include enough context that the receiver can act without re-reading the full original task.

## Interactive Worker Prompts

Hermes workers can stop on approval prompts or clarify pickers and report `waiting_user_answer`. When a Hermes worker is in that state, do not use `assign`, `handoff`, or `send_message` to answer it. Use `answer_user_prompt(terminal_id, answer)` with the exact selection or text to submit, such as `1`, `o`, or a custom answer.

Other providers may still emit prompts in their terminal output without reporting `waiting_user_answer`. For those providers, treat the prompt as ordinary terminal output and answer it with `send_message` or direct input according to the workflow you are running.

## Practical Workflow

1. Dispatch asynchronous workers with `assign` — callback routing is automatic (your terminal ID is appended to the message and recorded as the worker's caller).
2. Use `handoff` only for steps that must finish before you can continue.
3. End the turn so asynchronous worker messages can be delivered.
4. When messages arrive, synthesize the results and continue the workflow.

## Optional Comprehension Gate

Some workflows pause after each Reviewer report until the user understands the slice. For this gate, assign a worker that loads the `cao-code-coach` skill, with a profile that has `role: reviewer` and no rules to use memory tools or to write output files. The built-in `reviewer` profile has both kinds of rule, which conflict with coach Hard Rules 1-2. On providers with soft enforcement, the prompt is all that keeps the worker read-only.

1. Keep each slice to at most about 80-120 changed code lines, and split a larger slice into several gates, with each Reviewer finding in exactly one of them. In the assign message, identify the part by `SLICE_REF` (a diff file, or files with line ranges). Give your own terminal ID and the Reviewer report with only this part's findings, numbered as in the review. For a reviewed part with no findings, send `REVIEWER_FINDINGS: NONE`. Never infer this from a missing review.
2. `COACH_READY` only means that the gate opened. Unlike step 4 of the Practical Workflow, tell the user the coach terminal ID (the `terminal_id` of the `assign` result, or the ID in the automatic `[Message from terminal <id>. ...` suffix), then end the turn and wait for the result.
3. The delivered `COACH_READY` ends your wait for the coach's reply, so CAO sends no `[CAO worker ended]` notice if the coach terminal closes early. If you or the user confirm that the active coach terminal has ended or is gone before `GATE_STATUS`, treat the attempt as `STOPPED_BEFORE_MASTERY`. Keep the last valid report for this part unchanged. The failed attempt adds no decisions or evidence. Without a prior report, every finding is undecided.
4. The final report closes the gate. It starts with `GATE_STATUS`, and its status is `MASTERY_CERTIFIED`, `SKIPPED_MECHANICAL`, or `STOPPED_BEFORE_MASTERY`. Accept only the first report from the active coach with the matching `SLICE_REF`.
5. On `STOPPED_BEFORE_MASTERY`, route nothing yet and do not continue as if the user were certified. If the reason is `slice too large`, assign each part of the user's split as its own gate, as in step 1. For any other reason, ask the user whether to waive the gate or to resume it.
   To resume, repeat step 1 with the same `SLICE_REF` and its original review inputs. Include this part's latest cumulative `STOPPED_BEFORE_MASTERY` report with `MASTERY_EVIDENCE`, `ACCEPTED_EDITS`, `REJECTED_FINDINGS` with reasons and `UNDECIDED_FINDINGS`. Start fresh only if this part has no valid report.
6. Route the slice only after every part is certified (`MASTERY_CERTIFIED`), skipped (`SKIPPED_MECHANICAL`), or waived by the user.
   For each part, use only its latest valid cumulative `GATE_STATUS` report, even on waiver. It replaces all earlier reports for that part, including user requests. If the part has no valid report, put all its findings in `UNDECIDED_FINDINGS` and assume no edits or rejections.
   Send each `ACCEPTED_EDITS` entry once to the developer and the `REJECTED_FINDINGS` reasons to the Reviewer. Send `UNDECIDED_FINDINGS` to the user or the developer, as your workflow decides.

## Keep Long Conversations Affordable

Each turn sends the agent's whole conversation to the model again, so a long conversation makes even a small turn cost more.

- Don't wake or message an agent when nothing has changed. For a timer or a flow, [check for news first](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/flows.md#run-only-when-there-is-news).
- Give an unrelated new task to a fresh worker, not to one with a long old conversation. Send follow-ups on the same work to the worker that has the context. Keep a worker that the user named, or that is meant to handle several tasks.
- Before a fresh start or a compaction, have the agent write a handover file with the goal, open work, blockers and next action. A summary can drop details, so anything that must survive goes in a file.
- An agent can't safely reset itself in the middle of its work. Another agent or the user sends the reset when the agent is idle and its inbox is empty. Follow [these steps](https://github.com/awslabs/cli-agent-orchestrator/blob/main/docs/long-running-agents.md#start-a-fresh-conversation-in-the-same-terminal).
- `cao shutdown --session` stops every terminal in the session, the supervisor and all workers. To restart one worker, start a fresh one with its handover file, then close the old one with `delete_terminal`.
- To change the cache time or the context limit, ask the user first. Then follow `cao setup show lower-cost`, or give the user that command if you have no shell.

## Reliability Guidelines

- Tell workers exactly what deliverable they should return.
- When workers create files, ask them to return absolute paths in their callback message.
- Do not assume results will be delivered while your terminal is still busy.
- Keep orchestration instructions separate from domain requirements so workers can parse both cleanly.
