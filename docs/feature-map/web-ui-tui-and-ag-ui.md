# Web UI, TUI, and AG-UI

## What exists

- The phone agent screen shows a recent plain-text approximation of terminal
  output, not full scrollback. Its rolling output buffer resets on input and
  can truncate earlier bytes (`services/terminal_service.py:6914`). The live
  terminal remains available separately (`web/src/components/mobile/AgentDetail.tsx`).
- Prompt chips use a provider-aware answer route; ordinary typed messages still
  use `/input` (`api/main.py`, `services/prompt_answer_service.py`).

## How a user reaches it

- Open an agent from Home on a phone, or navigate to `#/agent/<terminal-id>`.
  Tabs have their own hash routes.
- When the terminal waits for an answer and reports a status generation, tap a
  prompt chip; the chip hides until the prompt generation changes.

## How to drive it

```bash
uv run --python 3.12 --all-extras pytest -q -o addopts='' -p no:cacheprovider test/api/test_prompt_answer_route.py test/api/test_scope_coverage.py::test_prompt_answer_requires_write_scope
```

Expect the provider, stale-prompt, double-tap and write-scope cases to pass.
With Node installed, run `cd web && npm test -- --run src/test/message-bar.test.tsx src/test/latest-output.test.tsx`.

## What usually lies

- The latest pane is not history. An empty buffer may fall back to tmux history;
  after a send, older text normally disappears (`services/terminal_service.py:6955`).
- A WAITING_USER_ANSWER label alone cannot justify an answer: the prompt might
  have changed after polling. `/answer` re-reads status and generation and
  refuses a repeated or stale action with 409 (`api/main.py`).
