---
name: cao-memory
description: Store, recall, and forget facts with CAO memory, shared across sessions and
  agents. Use proactively to check memory before asking the user, to save what lasts and you
  could not have read from the code, such as corrections, preferences, references and user
  decisions, and to fix a stale note. Distinct from any provider-native memory.
---

# CAO Memory

CAO memory is shared across agents, sessions and providers and is separate from
provider-native memory. See the tool descriptions and `docs/memory.md` in the CAO
repository for the full contract.
The tools are `memory_store`, `memory_recall`, `memory_get`, `memory_related` and `memory_forget`.
`memory_restore` is exposed only when `memory.supersede.auto` is on at server startup.
`memory_map` is exposed only when `memory.entities.enabled` is on at MCP server startup.

## What to save, and when

Save corrections, conventions, preferences and constraints you could not have read
from the code as soon as you learn them.
Keep one fact per note. Use a short, stable `key=` and save the conclusion in one or
two sentences. Never save a secret.

- Use `kind="fact"` for lasting knowledge a later session will need, including lessons.
- Use `kind="ruling"` only for decisions the user made. Keep agent opinions out of
  rulings. The operator approves standing rules in `memory.injection.note_rulings` in settings.
- Use `kind="state"` for current progress. State is recallable and never injected.
  Use `project` or `session` scope and update the same key as progress changes.

Omit `kind` for vault-mapped scopes. Without it, new notes have no kind and updates keep the existing kind.

`memory_store(content="The user chose DynamoDB for widgets-api.", key="widgets-database", kind="ruling")`

## Cues for recall

At task start and before asking the user to repeat something, recall what the
`<cao-memory>` block in your first message leaves out.

- Query with the words the note would contain: the system, the file, the decision
  (`memory_recall(query="widgets database")`), not the question you were asked.
- No scope searches every scope, nearest first. Narrow with `scope=` or `memory_type=`
  only when you know where it lives.
- A miss is an answer: if two specific queries find nothing, ask the user or work it out,
  then save what you learned.

When the `memory_recall` tool offers cards, use them to skim results. Later cards
may omit their summary if the reply gets too long.
For a reply with `cards`, open the note you need with `memory_get(key=..., scope=...)` plus any `open_with` arguments before you rely on it, unless `whole` is true or the card has the full text in `content`.
Use `detail="snippet"` for a short excerpt near a query match and `detail="full"` to read complete recalled content in one call.
`memory_get` fetches one note's latest entry, and `include_history=True` adds its history.

## Chains, and when to stop

`memory_related(key=..., scope=...)` returns one-line hooks and edges, with `depth=` capped at 2.
- Follow a chain only when the note you hold is about your task but doesn't settle it.
- Open a neighbour only when its hook names your work item; recall it by key.
- Stop when you have the answer, two hops add nothing, or the hooks drift off-topic.
- With `memory_map` on, `memory_map(entity_id="pr:42")` lists notes that mention an
  entity; recall a returned key and use only a result whose key matches.

## When a note is wrong

Found a note wrong or out of date while using it? Fix it then, before you move on.
- **Still true in part:** store the corrected fact with the same `key=` and `scope=`. That
  updates the note; it doesn't add a second one.
- **No longer true at all:** `memory_forget(key=..., scope=...)`. The `memory_forget` reply
  `action` says what happened (for a vault note, only CAO's index entry is removed).
- If a `memory_store` reply lists `similar` and one of them holds the same fact, update that
  `key=` in the same `scope=`. Forget the new note only after that update succeeded.
- If a `memory_store` reply lists `superseded`, run the entry's `undo` call only if
  replacing the older version was a mistake.

## Scope

Pick where the fact holds, not where you are:

| Scope | Holds for |
|-------|-----------|
| `project` (default) | this repository or working directory |
| `global` | every project of this user: who they are, standing preferences |
| `federated` | every project on this machine: repo-independent lessons; credentials are refused; recalled across projects, not auto-injected |
| `session` | this run only |
| `agent` | this agent profile only |

Use `project` for notes about one repository and when unsure. Reserve `global` for
notes that apply in every project.

When `memory.store_scope_feedback.enabled` is on, a store also reports `reach`. For a
`global` note that looks specific to the current repository it adds a `hint`: move it with
`memory_store(..., scope="project")`, then `memory_forget(key=..., scope="global")` only after the
store succeeds. The move is not atomic, and the hint is advisory and never blocks the store.
