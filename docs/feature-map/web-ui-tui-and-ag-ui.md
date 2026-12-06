# Web UI, TUI, and AG-UI

## What exists

- The phone agent screen shows a recent plain-text approximation of terminal
  output, not full scrollback. Its rolling output buffer resets on input and
  can truncate earlier bytes (`services/terminal_service.py:get_output`). The live
  terminal remains available separately (`web/src/components/mobile/AgentDetail.tsx`).
- Prompt chips are offered only for recognized provider/prompt combinations:
  Hermes once approval and Codex's verified approval modal
  shortcuts. Hermes numbered prompts, Claude Code menus and unknown prompts have no answer chips;
  Hermes numbered prompts use the phone's arrow keys and Enter, or Esc to refuse.
  One-tap number answers are not part of this change; the live terminal remains available. While waiting, typed answers
  use guarded `/answer` only for mapped prompts; it refuses unmapped answers
  with 422. Backends without a status generation direct phone users to the live terminal instead of offering unusable controls. Phone messages when not waiting use `/input` with a waiting-status
  guard; a 409 prompts the agent view to refresh and use the answer controls.

## How a user reaches it

- Open an agent from Home on a phone, or navigate to `#/agent/<terminal-id>`.
  Tabs have their own hash routes.
- When the terminal waits for an answer and reports a status generation, tap a
  supported prompt chip; committing answers hide chips until the prompt
  generation changes; navigation arrows remain available for numbered Hermes prompts.

## How to drive it

```bash
uv run --python 3.12 --all-extras pytest -q -o addopts='' -p no:cacheprovider test/api/test_prompt_answer_route.py test/api/test_scope_coverage.py::test_prompt_answer_requires_write_scope
```

Expect the provider, stale-prompt, double-tap and write-scope cases to pass.
Observed on this branch: `40 passed, 2 warnings in 1.01s` (pytest command above with the isolated test temp root;
warnings from existing Pydantic model config deprecations).
With Node installed, run `cd web && npm test -- --run src/test/message-bar.test.tsx src/test/latest-output.test.tsx`.

## What usually lies

- The latest pane is not history. An empty buffer may fall back to tmux history;
  after a send, older text normally disappears (`services/terminal_service.py:get_output`).
- A WAITING_USER_ANSWER label alone cannot justify an answer: the prompt might
  have changed after polling. `/answer` re-reads status and generation and
  refuses a repeated or stale action with 409 (`api/main.py`).
