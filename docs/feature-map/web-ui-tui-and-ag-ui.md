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
  `web/src/components/mobile/AgentDetail.tsx:109`).
- The agent screen has an **Output** tab and a **Team** tab. Team draws the agent's
  lineage from `GET /terminals/{terminal_id}/lineage` (issue #1667) as a graph: who
  started it above, whom it started below, each edge labeled with how the child was
  started. A live agent opens its own screen. An ended agent is dashed and does not
  open, because its terminal id may belong to a newer agent. The tab reads the
  route once for its count, then every 5 s only while it is open
  (`web/src/components/team/TeamGraph.tsx`, layout in `web/src/components/team/teamLayout.ts`).
  Per-agent status is not on the nodes; the route returns only live or ended.
- In the live terminal, a one-finger vertical swipe sends line-sized wheel events
  through xterm, so tmux mouse mode can scroll its history. Taps still focus the
  keyboard; desktop wheel input and terminal resizing are unchanged.
- On a touch screen, the live terminal fits the part of the page the soft
  keyboard leaves visible, and has a typing bar: a key row (Esc, Ctrl C, Tab,
  arrows, Enter) and a text field of several lines with the phone's correction
  and dictation (`web/src/components/mobile/TerminalBar.tsx`). Text goes through guarded
  `/input`, keys through `/key`. Both leave tmux's scroll mode first; keys and
  text typed over the terminal's socket are swallowed there. A desktop, or any
  device whose main pointer is a mouse, has no typing bar.
- The agent's window follows the keyboard once, 250 ms after the size stops
  changing, and keeps at least 13rem (about 12 rows). A longer draft or a notice
  never resizes it: the terminal's top lines are cut off instead. Closing the
  view or hiding the page with the keyboard open sends the size without the
  keyboard first. A dropped connection can't do that; the bar says so.
- The draft, the text on its way and the "may have arrived" mark belong to the
  agent, not to a bar; the agent screen's message bar and the live terminal read
  the same ones (`web/src/components/mobile/outbox.ts`). A text leaves the draft
  when it is sent and comes back only if it failed or may not have arrived. The
  page waits up to 95 s, because herdr-app can hold a text that long. The quick
  send on Home and in the agent panel does not use this, and neither do the
  message bar's quick replies: they wait for a text on its way, but a text from
  the live terminal does not wait for them. If Send was refused
  because the agent asks something, a notice says so. It goes after two replies in
  a row from `/answer-options` with `asking: false`; `true`, `null` (unknown) and an
  error start the count again. While the mark is set and the page is visible, it
  reads at once and then every 3 s, more slowly after errors. A delivered key, an edit
  or a refused reply leaves the notice; after an accepted answer the message bar
  shows its own line instead. A new message removes the notice when it is sent, and
  a refusal brings it back. A text or a reply that may have arrived shows that
  mark instead, and keeps it if sending it again fails for any reason.
- Guarded `/input` (`refuse_if_waiting`) refuses by the status. On the herdr
  backends the status can be late, so for a provider that recognizes its dialogs
  (Claude Code) it also reads the screen once, as for an agent's message. Nobody
  retries a person's text, so the words of a dialog are not enough here: the screen
  must show the cursor on one of at least two choices. If the cursor is clipped or
  is on **Chat about this** and choice 1 is clipped, a rail above **Chat about this**
  and the selection footer below it also count. In both cases, the rows below must
  show no sign that the screen moved on (`user_answer_dialog_is_certain`). A screen
  that cannot be read does not refuse, unless a message is already held there.
- In the live terminal's key row nothing queues behind a text, Esc, Ctrl C or
  Enter, and those three never queue behind another key. Another key that waited
  is dropped if the agent's `status` or `status_generation` changed; two questions
  can share both. A text does wait for the keys before it. Hiding the page, closing
  the view or losing the connection drops all that waits. `/key` itself is not bound
  to a question.
- If the view is too low for all notices, they scroll and leave two rows of the
  terminal, the keys, Send and Close in view. With less than that of the terminal in
  view, Enter, Esc and Ctrl C are not sent.
- On a touch screen the live terminal is a dialog that keeps the focus; its
  Close button moves into the typing bar when there is no room for the header.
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

## How a user reaches it

- Tap the phone bottom bar or open `#/inbox`, `#/more` or `#/new`. Cancel or a
  successful spawn returns by browser Back when New was opened in this page;
  a direct `#/new` link returns to Sessions without adding a history entry.
- Look beside an ephemeral profile in the Home and agent panel lists, in the
  Workspace agent tabs or quick switcher (Alt+K, or Ctrl/Cmd+K outside a terminal),
  and in the phone agent detail view to see its `ephemeral` marker.
- Open an agent from Home on a phone, or navigate to `#/agent/<terminal-id>`.
  Tabs have their own hash routes.
- On an agent screen, tap **Team · N**. Expect the agent highlighted, its parents
  above and its children below. Tap a live child: its own screen opens, and Back
  returns. Tests: `web/src/test/team-layout.test.ts`, `web/src/test/team-graph.test.tsx`,
  `web/src/test/agent-detail.test.tsx`.
- On a phone, open an agent and tap **Live terminal**. Write in the bar and tap
  Send; Return makes a new line. Tap the terminal itself to type straight into
  it; the bar then reads **Typing straight into the terminal**. While the agent
  asks something, Send is refused and the text stays: answer with the keys, or
  tap the terminal and type.
- When the terminal waits for an answer and reports `status_generation`, tap a
  supported quick reply. Sending an answer hides quick replies until
  `status_generation` changes. If the prompt remains open at the answered
  generation, the bar first shows **Answer sent; waiting for the agent.**
  Only if a status read started at least six seconds after the answer still
  reports waiting at that generation does it offer **Open live terminal**;
  it never offers a phone retry or arrow keys. Before committing, navigation
  arrows remain available for numbered Hermes prompts. After an arrow or a
  changed-prompt 409, the bar reloads options and asks the user to check the
  prompt before tapping again (`web/src/components/mobile/MessageBar.tsx:108`,
  `web/src/components/mobile/MessageBar.tsx:167`).
  If quick replies fail to load, the bar explains the failure and offers a retry;
  it does not treat that failure as a known empty menu.

## How to drive it

```bash
uv run --python 3.12 --all-extras pytest -q -o addopts='' -p no:cacheprovider test/api/test_prompt_answer_route.py test/api/test_scope_coverage.py::test_prompt_answer_requires_write_scope
```

Expect the provider, stale-prompt, double-tap and write-scope cases to pass.
Observed on this branch: `60 passed, 2 warnings in 1.24s` (pytest command above with the isolated test temp root;
warnings from existing Pydantic model config deprecations).
With Node installed, run `cd web && npm test -- --run src/test/message-bar.test.tsx src/test/latest-output.test.tsx`.
Run `cd web && npm test -- src/test/xterm-session.test.ts` to check swipe direction,
tap focus, desktop wheel, multi-touch and listener cleanup.
Run `cd web && npm test -- src/test/outbox.test.tsx src/test/terminal-bar.test.tsx src/test/terminal-view.test.tsx`
to check the shared draft, the typing bar, the key order and the fit to the visible page.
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

- Symptom: old terminal text disappears after input. Cause: the latest rolling
  buffer is not full history. Fix: use the live terminal or on-disk log for
  history (`src/cli_agent_orchestrator/services/terminal_service.py:7420`).
- Symptom: a waiting prompt receives 409. Cause: the status generation, bound
  output, or server run changed, or that version was already answered. A changed
  prompt makes the bar reload options; check the prompt before tapping again.
  For a confirmed still-open answered prompt, use **Open live terminal**—the
  phone cannot retry that generation (`src/cli_agent_orchestrator/api/main.py:6268`,
  `web/src/components/mobile/MessageBar.tsx:143`,
  `web/src/components/mobile/MessageBar.tsx:186`).
- Symptom: Send in the live terminal says the agent is asking something, but no
  question shows. Cause: the question is above the visible lines, or the status
  is a moment old. Fix: close the keyboard or swipe down to see the whole
  screen, then answer it or send again (`web/src/components/mobile/TerminalBar.tsx`).
- Symptom: a sent text stays under "Still sending". Cause: on herdr-app the
  server holds it after someone typed in the terminal, up to 60 s with an
  unfinished draft there. Fix: finish or clear that draft, or wait.
- Symptom: the agent's window is only about 12 rows high on a desktop. Cause: a
  phone lost its connection with the keyboard open. Fix: open the live terminal
  again on either device (`web/src/components/TerminalView.tsx`).
