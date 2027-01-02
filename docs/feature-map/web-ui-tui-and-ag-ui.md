# Web UI, TUI, and AG-UI

## What exists

- Below 1024 px, the phone shell offers Agents (Home), Inbox, New agent and More
  in a bottom bar. The desktop Agents tab is Sessions on phones. While the page
  is visible, Inbox polls each session and backs off after failures. Tap a row
  to open that agent. New opens its dialog on `#/new` and closes it when
  the hash changes. The return rule is described under How a user reaches it.
  A failed spawn from New keeps the form open; one from the Sessions Spawn Agent
  button closes it.
  Covering dialogs make the phone bar inert; the inline Add Agent form does not,
  even after its session is deselected.
  On desktop, phone-only Inbox and More hashes display Home instead.
- The Inbox controls on Home and Agents show a count from one pending message.
  Those controls and the phone Inbox show the oldest wait from one minute on.
  Both values refresh with the session details.
- Ephemeral terminals show a small marker beside the profile in Home, the agent
  panel, Workspace agent tabs and switcher, and the phone agent detail view;
  ordinary terminals have no marker.
- The phone agent screen shows recent plain-text output, not full scrollback.
  Its rolling buffer can reset on input or truncate older bytes; the live terminal
  remains available separately (`src/cli_agent_orchestrator/services/terminal_service.py:7188`,
  `src/cli_agent_orchestrator/services/terminal_service.py:7420`,
  `web/src/components/mobile/AgentDetail.tsx:83`).
- In the live terminal, a one-finger vertical swipe sends line-sized wheel events
  through xterm, so tmux mouse mode can scroll its history. Taps still focus the
  keyboard; desktop wheel input and terminal resizing are unchanged.
- The draft, the text on its way and the "may have arrived" mark belong to the
  agent, not to a bar (`web/src/components/mobile/outbox.ts`). A text leaves the draft
  when it is sent and comes back only if it failed or may not have arrived. The
  page waits up to 95 s, because herdr-app can hold a text that long.
- `status_generation` versions the terminal status, but two different prompts
  can share a generation. The phone sends the digest of the server's recent
  output and output generation, plus the server run ID from `/answer-options`.
  `/answer` requires the digest and the run ID for keys and answers; missing
  or stale bindings, server restarts, and repeated answers receive 409
  (`src/cli_agent_orchestrator/api/main.py:6186`,
  `src/cli_agent_orchestrator/api/main.py:6270`).
  For a provider read from the screen, the output generation counts only output that
  changes the screen, so the terminal-mode codes an idle agent repeats do not change
  the digest. For a provider read from raw output, every chunk counts, so they do.
- Quick replies are one-tap answers for recognized prompts: Hermes once approval
  and Codex's verified approval modal. Hermes numbered prompts, Claude Code menus,
  and unknown prompts have no mapped quick replies; use the available navigation
  keys where appropriate or open the live terminal. Typed answers while waiting
  use guarded `/answer` only for mapped prompts; unmapped answers receive 422.
  Backends without `status_generation` direct phone users to the live terminal.
  Messages when not waiting use guarded `/input`; a 409 refreshes the view.

- The AG-UI session timeline assigns sequential `msg-N` IDs to messages with no
  event or message ID. Evicting old entries cannot cause reuse of a generated
  ID. IDs supplied by upstream events can overlap with generated IDs.

- `GET /events/history` (MCP Apps, default off) returns events from before the last server start
  as well as the ring's: session and terminal starts and ends and messages sent through the inbox
  come from the durable journal, with `detail.source == "journal"`. UI cards and status changes
  are live only.
  Details: [mcp-apps.md](../mcp-apps.md#history-across-a-restart).

## How a user reaches it

- Tap the phone bottom bar or open `#/inbox`, `#/more` or `#/new`. Cancel or a
  successful spawn returns by browser Back when New was opened in this page;
  a direct `#/new` link returns to Sessions without adding a history entry.
- Look beside an ephemeral profile in the Home and agent panel lists, in the
  Workspace agent tabs or quick switcher (Alt+K, or Ctrl/Cmd+K outside a terminal),
  and in the phone agent detail view to see its `ephemeral` marker.
- Open an agent from Home on a phone, or navigate to `#/agent/<terminal-id>`.
  Tabs have their own hash routes.
- When the terminal waits for an answer and reports `status_generation`, tap a
  supported quick reply. Sending an answer hides quick replies until
  `status_generation` changes. If the prompt remains open at the answered
  generation, the bar first shows **Answer sent; waiting for the agent.**
  Only if a status read started at least six seconds after the answer still
  reports waiting at that generation does it offer **Open live terminal**;
  it never offers a phone retry or arrow keys. Before committing, navigation
  arrows remain available for numbered Hermes prompts. After an arrow or a
  changed-prompt 409, the bar reloads options and asks the user to check the
  prompt before tapping again (`web/src/components/mobile/MessageBar.tsx:107`,
  `web/src/components/mobile/MessageBar.tsx:166`).
  If quick replies fail to load, the bar explains the failure and offers a retry;
  it does not treat that failure as a known empty menu.

## How to drive it

To check history across a restart, run (no server needed):

```bash
uv run --all-extras pytest -q -o addopts='' -p no:cacheprovider test/services/test_event_history.py test/api/test_events_history_durable.py
```

Expect all to pass. Live: start a throwaway `cao-server` with `CAO_MCP_APPS_ENABLED=true` (own HOME,
`CAO_HOME_DIR`, `TMUX_TMPDIR` and port), launch a `mock_cli` session, restart the server, then
`curl -s localhost:$PORT/events/history`. Events from before the restart have
`"source": "journal"` in `detail`; on a build without this change the list is empty.

```bash
uv run --python 3.12 --all-extras pytest -q -o addopts='' -p no:cacheprovider test/api/test_prompt_answer_route.py test/api/test_scope_coverage.py::test_prompt_answer_requires_write_scope
```

Expect the provider, stale-prompt, double-tap and write-scope cases to pass.
Observed on this branch: `60 passed, 2 warnings in 1.24s` (pytest command above with the isolated test temp root;
warnings from existing Pydantic model config deprecations).
With Node installed, run `cd web && npm test -- --run src/test/message-bar.test.tsx src/test/latest-output.test.tsx`.
Run `cd web && npm test -- src/test/xterm-session.test.ts` to check swipe direction,
tap focus, desktop wheel, multi-touch and listener cleanup.
Run `cd web && npm test -- src/test/outbox.test.tsx` to check the shared draft.
For the phone shell, run `cd web && npm test -- src/test/bottom-bar.test.tsx src/test/inbox-screen.test.tsx src/test/more-screen.test.tsx src/test/app-routes.test.tsx`.
Expect four passing test files covering navigation, Inbox loading and failures, More, and hash routes.
From `web/`, run `npm run test:e2e:install` once, then
`npx playwright test e2e/phone.spec.ts e2e/desktop.spec.ts --project=chromium-390x844 --project=desktop-1280 --project=desktop-1024 --workers=1`.
Expect phone and desktop Chromium checks to pass against the fixture-backed production build.
To exercise the ephemeral marker, run:

```bash
npm --prefix web test -- --run src/test/agent-description-views.test.tsx src/test/agent-detail.test.tsx src/test/workspace-panel.test.tsx
```

Expect the marker on ephemeral terminal rows only.

## What usually lies

- Symptom: `/events/history` after a restart lacks the first message an `assign` gave a worker
  or the task message of a `handoff`, or shows a message with `orchestration_type: null`. Cause:
  that first prompt and that task message are pasted straight into the terminal and never go
  through the inbox, so the journal has no row for them; a reply queued without a type has none.
  Fix: none; it is live only.
- Symptom: a replayed terminal event has `session_name: null`. Cause: no launch record fits the
  event's time (a launch from before records existed, or a pruned one), or a record from an older
  version was saved just after the event and the terminal id was reused within 60 s. It is left
  unknown on purpose.
- Symptom: `/events/history` answers with `"incomplete": "journal_unreadable"`. Cause: the event
  store could not be read; the events are the in-memory ring's only. Look for the WARNING
  "Event history: the journal could not be read" in the server log.

- Symptom: old terminal text disappears after input. Cause: the latest rolling
  buffer is not full history. Fix: use the live terminal or on-disk log for
  history (`src/cli_agent_orchestrator/services/terminal_service.py:7420`).
- Symptom: a waiting prompt receives 409. Cause: the status generation, bound
  output, or server run changed, or that version was already answered. A changed
  prompt makes the bar reload options; check the prompt before tapping again.
  For a confirmed still-open answered prompt, use **Open live terminal**—the
  phone cannot retry that generation (`src/cli_agent_orchestrator/api/main.py:6268`,
  `web/src/components/mobile/MessageBar.tsx:142`,
  `web/src/components/mobile/MessageBar.tsx:185`).
- Symptom: a sent text stays under "Still sending". Cause: on herdr-app the
  server holds it after someone typed in the terminal, up to 60 s with an
  unfinished draft there. Fix: finish or clear that draft, or wait.
