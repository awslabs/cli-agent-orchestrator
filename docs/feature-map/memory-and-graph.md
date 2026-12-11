# Memory and graph

## What exists

Native notes are Markdown topics; SQLite mirrors lookup metadata and provenance. Each native topic may carry `kind=fact|ruling|state` on a separate line below its original header. Unset and vault notes have no kind. A state note remains recallable but never enters a startup block. Related notes have scoped graph edges.

## How a user reaches it

Use MCP `memory_store` and `memory_recall`, or the local `cao memory store` command. `memory.injection.mode=v2` enables task-ranked startup notes; `memory.injection.note_rulings=["release-check"]` lists approved ruling-note keys, after explicit settings rules. The list defaults to empty.

Forgetting a key that does not exist returns `absent` without creating a project memory directory or topic lock file.

## How to drive it

Use an isolated CAO home (see [feature-map setup](README.md#conventions)) with initialized storage. Run `cao memory store 'Ship after review' --scope global --key release-check --kind ruling`, then `cao memory show release-check --scope global | sed -n '1,5p'`. A scratch-home run prints:

```text
Stored global/release-check
Key:     release-check
Scope:   global
Type:    project
Kind:    ruling
Tags:    (none)
```

The first line is the store command's output; the remaining lines are the show command's output. Store `--kind state` under another key and verify `show` still returns it but the next first-message block does not. Set `memory.injection.mode=v2` and list `release-check` under `memory.injection.note_rulings`, start a fresh terminal, and verify the global ruling appears under Standing rules; the state note must not appear. An update now needs `cao memory store … --approved-rule`; an agent with shell access can invoke the flag, so it is not an OS boundary. Remove the key to unpin it.

## What usually lies

- `memory_type=user` is a classification, not proof that a person wrote a note (`docs/memory.md`).
- Source is not approval: an agent can store `kind=ruling`, but a note is pinned only while its key is listed in CAO settings (`services/memory_injection_v2.py`).
- The settings file is the operator's control, not an OS boundary: a process allowed to edit settings and topic files can already change them (`docs/memory.md`).
