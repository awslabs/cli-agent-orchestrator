# Memory and graph

Memory has scoped native notes, optional vault-backed notes, and active `relates_to`
edges. The first-message injection defaults to v1; `memory.injection.mode=v2` opts
into a bounded task-ranked index (`services/memory_service.py`,
`services/memory_injection_v2.py`). See [memory.md](../memory.md) for settings.

## How a user reaches it

Use `cao memory` and the memory MCP tools for ordinary reads. A terminal's first
CAO-delivered message (or an interactive provider start prompt) receives the
memory block when enabled. v2 does not write memory into project files.

## How to drive it

Run the isolated synthetic regression test:

```bash
uv run pytest test/services/test_memory_injection_v2.py -q
```

Expect passing tests for defaults, the empty-task fallback, cross-provider
attribution, related edges, and the older-than-24 task match.

## What usually lies

- A first message without task text is not an empty index under v2: it uses
  access count and recency to select hooks (`memory_injection_v2.py`).
- The oldest matching note might be omitted: v2 considers at most the newest
  512 visible candidates per scope (`memory_service.py`).
- A legacy `related_keys` field is not the only source of neighbours: active
  `relates_to` edges take precedence (`memory_service.py`).
