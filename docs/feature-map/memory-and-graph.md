# Memory and graph

## What exists

Native notes are Markdown topics; SQLite mirrors lookup metadata and provenance. Each native topic may carry `kind=fact|ruling|state` on a separate line below its original header. Unset and vault notes have no kind. A state note remains recallable but never enters a startup block. Related notes have scoped graph edges.

## How a user reaches it

Use MCP `memory_store` and `memory_recall`, or the local `cao memory store` operator command. `memory.injection.mode=v2` enables task-ranked startup notes; `memory.injection.note_rulings=true` (off by default) additionally allows local operator CLI rulings into standing rules, after explicit settings rules.

## How to drive it

Use an isolated CAO home (see [feature-map setup](README.md#conventions)) and local server. Run `cao memory store 'Ship after review' --scope global --key release-check --kind ruling`, then `cao memory recall release-check`; the note appears with its native kind. Store `--kind state` under another key and verify recall still returns it but the next first-message block does not. Set `memory.injection.mode=v2` and `memory.injection.note_rulings=true`, start a fresh terminal, and verify the CLI ruling appears under Standing rules; the state note must not appear. Reset the opt-in when finished.

## What usually lies

- `memory_type=user` is a classification, not proof that a person wrote a note (`docs/memory.md`).
- MCP and remote contextless `kind=ruling` notes do not acquire operator ruling status; the local CLI outside an agent terminal is the only source (`services/memory_service.py`).
- Operator-source classification is not an OS boundary: a process allowed to edit settings and topic files can already change them (`docs/memory.md`).
