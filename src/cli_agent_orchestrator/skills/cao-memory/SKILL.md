---
name: cao-memory
description: Store, recall, and forget durable facts with CAO memory — user preferences,
  project conventions, decisions, and corrections that should persist across sessions and
  agents. Use proactively to check memory before asking the user, and to save anything
  worth remembering. Distinct from any provider-native memory.
---

# CAO Memory

CAO memory is shared by every agent, session and provider, and is separate from any
provider-native memory. This skill is technique only: each tool's description and reply say
what it accepts and what to do next, and `docs/memory.md` in the CAO repository has the
full contract.
The tools are `memory_store`, `memory_recall`, `memory_get`, `memory_related` and `memory_forget`.
`memory_restore` is exposed only when `memory.supersede.auto` is on at server startup.
`memory_map` is exposed only when `memory.entities.enabled` is on at MCP server startup.

## What to save, and when

Save the moment you learn something durable, not at the end of the task:
- **a correction** from the user ("we use DynamoDB here, not SQL");
- **a decided convention** ("every endpoint has a pytest test before merge");
- **a preference** of the user's: how they like work done;
- **a constraint** you could not have read from the code.

Save the conclusion, not the conversation: one fact per note, one or two sentences, with a
short stable `key=` you would search for later. Never save a secret.

```
memory_store(content="Use DynamoDB for widgets-api; never SQL.", key="widgets-database")
```

## Cues for recall

Recall before you ask the user anything they may have told you before, and at the start of a
task. The `<cao-memory>` block at the top of your first message is already loaded; recall
for what it doesn't cover.

- Query with the words the note would contain: the system, the file, the decision
  (`memory_recall(query="widgets database")`), not the question you were asked.
- No scope searches every scope, nearest first. Narrow with `scope=` or `memory_type=`
  only when you know where it lives.
- A miss is an answer: if two specific queries find nothing, ask the user or work it out,
  then save what you learned.

If the `memory_recall` reply `cards` is present, each card is only a summary: open the note you need with `memory_get(key=..., scope=...)` before you rely on it, unless its card has the full text in `content`. In `memory_recall`, `detail="full"` returns whole notes and `detail="snippet"` a short excerpt. `memory_get` fetches one note's latest entry, and `include_history=True` adds its history.

## Chains, and when to stop

A note can point to others. `memory_related(key=..., scope=...)` returns one-line hooks and
edges, not bodies; `depth=` is capped at 2.
- Follow a chain only when the note you hold is about your task but doesn't settle it.
- Open a neighbour only when its hook names your work item; recall it by key.
- Stop when you have the answer, when two hops added nothing, or when hooks drift
  off-topic. Don't walk the graph to be thorough.
- With `memory_map` on, `memory_map(entity_id="pr:42")` lists notes that mention an
  entity; recall a returned key and use only a result whose key matches.

## When a note is wrong

Found a note wrong or out of date while using it? Fix it then, before you move on.
- **Still true in part:** store the corrected fact with the same `key=` and `scope=`. That
  updates the note; it doesn't add a second one.
- **No longer true at all:** `memory_forget(key=..., scope=...)`. The `memory_forget` reply
  `action` says what happened (for a vault note, only CAO's index entry is removed).
- If a `memory_store` reply lists `superseded`, an older version was replaced. Each entry
  carries its `undo` call; run it only if the replacement was a mistake (that is
  `memory_restore`, which is exposed only when `memory.supersede.auto` is on).

## Scope

Pick where the fact holds, not where you are:

| Scope | Holds for |
|-------|-----------|
| `project` (default) | this repository or working directory |
| `global` | every project of this user: who they are, standing preferences |
| `federated` | every project on this machine: repo-independent lessons; credentials are refused; recalled across projects, not auto-injected |
| `session` | this run only |
| `agent` | this agent profile only |

Choose by who needs to see the note: anything about one repository belongs in `project`.
When unsure, keep the default `project`, not `global`. Task state and progress belong in `project` or `session`,
never `global`.

When `memory.store_scope_feedback.enabled` is on, a store also reports `reach`. For a
`global` note that looks specific to the current repository it adds a `hint`: move it with
`memory_store(..., scope="project")`, then `memory_forget(key=..., scope="global")` only after the
store succeeds. The move is not atomic, and the hint is advisory and never blocks the store.
