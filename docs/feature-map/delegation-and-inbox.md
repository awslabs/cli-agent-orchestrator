# delegation-and-inbox

Supervisors delegate work with `handoff` and `assign`, and agents
exchange messages through `send_message` and `read_inbox`. All queued messages
converge on `InboxService.deliver_pending()`, which pastes into the target terminal
only when its status allows. On tmux, a message also waits while a person types there.

Code citations in this entry were checked against commit
`8ab4cae9d0e71882e62451cdb754aafd9c94675b`.

## What exists

- **`handoff`** (`mcp_server/server.py:400, 532`; `utils/orchestration.py:2263`):
  synchronous delegation over `POST /terminals/run-step`. Waits for the worker's
  output and cleans up the worker unless `terminal.keep_finished.enabled` is on (see [terminal-lifecycle.md](../terminal-lifecycle.md)).
  A waiting message normally postpones the closing of a kept worker ([exception](../inbox-delivery.md#while-a-person-types)).
- **`assign`** (`mcp_server/server.py:766, 812`, and `981, 1028` with optional `task_id` when `TASKS_ENABLED`;
  `utils/orchestration.py:2988`): asynchronous delegation. Returns immediately with
  the worker `terminal_id`; `services/delegation_callback_service.py` tracks open
  waits and forwards replies or idle notices back to the caller.
- **`send_message`** (`mcp_server/server.py:1234`): queues an inbox message via
  `POST /terminals/{receiver_id}/inbox/messages` (`api/main.py:11515`), updates
  delegation edges, and attempts immediate delivery.
- **`read_inbox`** (`mcp_server/server.py:1701`): reads pending messages via
  `GET /terminals/{terminal_id}/inbox/messages` (`api/main.py:11697`) and optionally
  marks up to 100 IDs as `delivered` via
  `POST /terminals/{terminal_id}/inbox/messages/read` (`api/main.py:11674`) so they
  are not typed into the pane.
- **`InboxService`** (`services/inbox_service.py`): delivers what waits for a
  ready terminal under a per-terminal lock, one message per turn or, for Claude Code and Kiro CLI
  (v2) on tmux before 3.7, [several together](../inbox-delivery.md#messages-typed-together).
  With the submit confirmation off, and on the herdr TUI backend, the next message waits up to 8 s for the
  terminal to show work on the one before it ([limits](../inbox-delivery.md#submit-confirmation)).
  Four triggers: immediate POST, status
  events (`IDLE`/`COMPLETED` on tmux, `idle`/`done` on herdr), the OpenCode 5 s poller,
  and the 30 s reconciliation sweep. On tmux, a message waits for these triggers
  [while a person types](../inbox-delivery.md#while-a-person-types) in the receiver's
  window. See [inbox-delivery.md](../inbox-delivery.md).

- **Worker worktrees** (`services/worktree_service.py`). With `use_worktree`, a
  worker starts from the requesting checkout's committed HEAD. When Git exposes
  a main checkout, CAO puts the worker under its `.cao/worktrees/` directory,
  so removing a linked checkout does not remove the worker's files.
  Linked launches fail without a safe main checkout. For a separate Git
  directory at `store/.git`, Git reports `store` as main, so clean there.

## How a user reaches it

- From inside an agent: the MCP tools `handoff`, `assign`,
  `send_message`, and `read_inbox`.
- From a CLI or operator shell (direct `/terminals/{id}/input`, requires `IDLE` or `COMPLETED`, skips the inbox): `cao session send <session> "<message>" [--terminal <id>]`.
- Over HTTP (default `http://localhost:9889`):
  - `POST /terminals/{receiver_id}/inbox/messages?sender_id=<id>&message=<text>[&expect_reply=true][&wait_for_outcome=true]`
  - `GET /terminals/{terminal_id}/inbox/messages[?status=pending&limit=10&order=asc&after_id=<id>]`
  - `POST /terminals/{terminal_id}/inbox/messages/read` with `{"ids": [...]}`

## How to drive it

Start a scratch server on port `19889` with `mock_cli` on `PATH` (see
[README](README.md#conventions) and [providers](providers.md)):

```bash
export CAO_HOME_DIR="$(mktemp -d)" CAO_API_PORT=19889
export PATH="$PWD/test/providers/fixtures/bin:$PATH"
cao init
cao-server --port 19889
```

In another terminal with the same `CAO_HOME_DIR` and `CAO_API_PORT`, launch two
`mock_cli` terminals and resolve their 8-character IDs:

```bash
L1=$(cao launch --agents developer --provider mock_cli --headless "init conductor")
S1=$(echo "$L1" | sed -n "s/^Session created: //p" | head -n1)
T1=$(cao session status "$S1" --json | python3 -c "import sys,json; print(json.load(sys.stdin)['conductor']['id'])")

L2=$(cao launch --agents developer --provider mock_cli --headless "init worker")
S2=$(echo "$L2" | sed -n "s/^Session created: //p" | head -n1)
T2=$(cao session status "$S2" --json | python3 -c "import sys,json; print(json.load(sys.stdin)['conductor']['id'])")
```

Send an inbox message from `T1` to `T2`, inspect `T2`'s inbox, and check `mark_read`
while `T2` is not `PROCESSING`:

```bash
curl -s -X POST "http://127.0.0.1:19889/terminals/$T2/inbox/messages?sender_id=$T1&message=hello+from+conductor" | python3 -m json.tool
```
```json
{
    "success": true,
    "message_id": 1,
    "sender_id": "eb9b3206",
    "receiver_id": "c5c3af8c",
    "created_at": "2026-12-24T14:37:55.891954+00:00",
    "delivery": "delivered",
    "error": null
}
```

```bash
curl -s "http://127.0.0.1:19889/terminals/$T2/inbox/messages" | python3 -m json.tool
```
```json
[
    {
        "id": 1,
        "sender_id": "eb9b3206",
        "receiver_id": "c5c3af8c",
        "message": "hello from conductor",
        "status": "delivered",
        "created_at": "2026-12-24T14:37:55.891954+00:00",
        "is_system_notice": false
    }
]
```

```bash
curl -s -X POST "http://127.0.0.1:19889/terminals/$T2/inbox/messages/read" \
  -H "Content-Type: application/json" -d '{"ids": [1]}' | python3 -m json.tool
```
```json
{
    "marked": [],
    "working": false
}
```

```bash
cao shutdown --session "$S1"
cao shutdown --session "$S2"
```

**Live MCP drive unverified here:** `mock_cli` prints prompts and does not invoke MCP
tools, so `handoff` and `assign` tool calls from a live LLM terminal
were not run in this check.

From the source checkout, exercise linked-worktree placement and cleanup using
temporary Git repositories. The tests check that a plain `git worktree remove`
leaves the worker's file in place and that `cao worktrees clean` finds the
worker from the main checkout without changing cleanup scope.

```bash
uv run pytest -q test/services/test_worktree_service.py test/cli/commands/test_worktrees.py
```

## What usually lies

- **A fresh `PROCESSING` status can come from a draft redraw.** On tmux,
  [Kimi Code](../inbox-delivery.md#unconfirmed-kimi-code-messages) and
  [Oh My Pi](../omp-cli.md#inbox-recovery) can still be waiting for Enter.
  Check the input box before sending another copy (`terminal_service.inbox_draft_pending`).
- **Symptom:** Sender sees `"delivery": "in_progress"` on `POST /terminals/{id}/inbox/messages`
  and retries, delivering the message twice.
  **Cause:** The POST waits at most `INBOX_IMMEDIATE_DELIVERY_WAIT` (5 s) by default, or
  `INBOX_DELIVERY_OUTCOME_WAIT` (45 s) with `wait_for_outcome=true`, while delivery
  keeps running in the background (`api/main.py:11529-11536`, `11570-11583`).
  **Fix:** Only treat `"failed"` as safe to resend; `"uncertain"` means some or all of
  the message may have been typed, so check the receiver's terminal before resending.
  `"in_progress"` and `"queued"` are already stored and handled by the server.
- **Symptom:** After a `cao-server` restart, a first task is assigned again and runs twice.
  **Cause:** A first task stays `pending` until the worker is seen to start, so a delivery
  that the restart cut off may already have been typed. The `[CAO delivery failed]` notice
  says so ([inbox-delivery.md](../inbox-delivery.md#after-a-restart)).
  **Fix:** Check the worker's terminal before sending the task again.
- **Symptom:** `POST /terminals/{id}/inbox/messages/read` (or `read_inbox(mark_read=[...])`)
  returns `{"marked": [], "working": false}` and the message is still typed later.
  **Cause:** Marking is rejected whenever the terminal is not `PROCESSING`, so an idle
  terminal's pending message is not dropped before it can suppress a stale idle notice
  (`api/main.py:11675-11689`, [inbox-delivery.md](../inbox-delivery.md#reading-and-marking-messages)).
  **Fix:** Only call `mark_read` while the agent is actively in a turn (`PROCESSING`).
- **Symptom:** A message to a terminal becomes `failed`, while its status still reads `idle`.
  **Cause:** The agent has exited and the pane is back at its shell, so CAO did not type the
  message. Only claude_code, codex, kiro_cli, omp, opencode_cli and vibe have this check, and
  a Claude Code terminal does not always have it
  ([claude-code.md](../claude-code.md#after-claude-code-exits)).
  **Fix:** Look at the pane, start the agent again there, and send the message again.
- **Symptom:** On herdr, messages to a Claude Code terminal stay `pending` while its status
  reads `idle` or `completed`.
  **Cause:** The screen reads as an open dialog that herdr did not report. The API does not
  show this hold; the server log has `Native-status pane check held input to <terminal>`, and
  one WARNING once it has lasted 10 minutes (`CAO_INBOX_HOLD_WARNING_MINUTES`).
  While the hold is on, a failed pane read keeps it on. The herdr TUI schedules the
  deferred-delivery pane read off its shared event loop; tmux and herdr-app already run
  the whole delivery off-loop.
  **Fix:** Look at the pane and type into it to clear the dialog. CAO does not deliver a held
  message because time has passed. With no hold on, a pane that cannot be read does not stop a
  delivery ([inbox-delivery.md](../inbox-delivery.md#standard-delivery)).
- **Symptom:** Calling `read_inbox` without `mark_read` still causes the same message to
  be typed into the pane later.
  **Cause:** Reading is non-destructive and leaves messages `PENDING`; only a second
  `mark_read` call transitions them to `DELIVERED`
  ([inbox-delivery.md](../inbox-delivery.md#reading-and-marking-messages)).
  **Fix:** Pass `mark_read=[...]` with the IDs the agent handled.
- **Symptom:** A message stays `PENDING` although the receiver is idle.
  **Cause:** On tmux, a person used the receiver's window in the last 60 s
  (`CAO_INBOX_TYPING_QUIET_SECONDS`), and its input box is not known to be empty.
  Scrolling and attaching count too. The server log says `Message <id> waits`
  ([inbox-delivery.md](../inbox-delivery.md#while-a-person-types)).
  **Fix:** Wait. If the receiver is ready and has no older message in front, CAO types the
  message at most about 90 seconds after the last activity, or 60 seconds after the message
  was sent if that is later. New work, older messages or a late sweep can make it longer.
  If CAO can read the input box of this CLI, you can also empty it: the next trigger then
  types the message. For another CLI, the keys that clear the box start the 60 s again. But
  the wait has a limit there: 5 minutes (5 times the 60 s) after the first check that held
  the message, the next trigger types it, also into an unsent draft. The log then says
  `Message <id> waits no longer`. `0` turns the check off.
- **Symptom:** `handoff` or `assign` launches a different CLI than the caller's provider.
  **Cause:** Neither `handoff` nor `assign` accepts a `provider` argument; the target
  profile's `provider:` field decides (`mcp_server/server.py:400-532`, `766-812`).
  **Fix:** Set `provider:` in the worker's agent profile (or `cao install` it there).
- **Symptom:** Multi-line `send_message` payloads submit line-by-line instead of as one
  paste on `tmux >= 3.7`.
  **Cause:** On `tmux >= 3.7`, CAO uses `paste-buffer -p` instead of hand-crafted
  `ESC [200~` / `ESC [201~` markers, and tmux only emits bracketed paste markers if the
  TUI enabled DECSET 2004 (`clients/tmux.py:1996`, `2077-2108`,
  [inbox-delivery.md](../inbox-delivery.md#overview)).
  **Fix:** Collapse newlines before `send_message` when targeting a TUI that does not
  enable DECSET 2004.
