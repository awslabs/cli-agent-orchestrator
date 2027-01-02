# Inbox Delivery

## Overview

When an agent calls the `send_message` tool with a `receiver_id` and a `message`, the message is queued in the database and delivered to the target terminal's input area as a bracketed paste. On the tmux backend, how the bracketing is applied depends on the host's tmux version (issue #413):

- **tmux < 3.7**: CAO wraps the buffer in hand-crafted `ESC [200~` / `ESC [201~` markers and pastes with `paste-buffer -r`. This guarantees bracketed framing even for TUIs that never enable bracketed paste mode (DECSET 2004) themselves — e.g. kiro-cli — so multi-line messages arrive as one input.
- **tmux >= 3.7**: pasted buffer content passes through `vis(3)` sanitization (hardening against bracket-end injection), so hand-crafted markers would render as literal `^[[200~` garbage. CAO loads only the raw message bytes and pastes with `paste-buffer -p`; tmux emits genuine markers conditionally on the pane's DECSET 2004 state. TUIs that never enable 2004 receive raw text and multi-line content submits per line — tmux-sanctioned semantics with no workaround short of `paste-buffer -S`, which CAO refuses because it bypasses the sanitization.

Delivery has four main paths:

1. **Immediate**: the API endpoint (`POST /terminals/{id}/inbox/messages`) attempts delivery right after persisting the message
2. **Status events**: on the tmux backend, `InboxService.run()` consumes the `terminal.*.status` events that the StatusMonitor publishes from terminal output, and attempts delivery each time a terminal reports IDLE or COMPLETED. The two herdr backends (the herdr TUI backend, `terminal.backend: "herdr"`, and the Herdr app backend, `herdr-app`) do not feed that pipeline; their inbox services attempt delivery on herdr's own `idle` and `done` agent-status events instead
3. **OpenCode poller**: every `INBOX_POLLING_INTERVAL` (5s) attempts delivery for OpenCode terminals that have pending messages
4. **Reconciliation sweep**: every `INBOX_RECONCILE_INTERVAL` (30s) attempts delivery for messages the other paths missed (see [Reconciliation Sweep](#reconciliation-sweep))

A few other callers start a delivery attempt too, such as the delegation callback service for the replies it forwards and the herdr TUI inbox service's settle retries. All of them converge on `InboxService.deliver_pending()`, which gates delivery based on terminal status and, on tmux, holds it [while a person types](#while-a-person-types). One call types at most one text: the oldest PENDING message, or, on some terminals, several waiting messages together (see [Messages Typed Together](#messages-typed-together)).

### One Delivery at a Time per Terminal

`deliver_pending()` reads the PENDING message, checks the terminal's status, marks the message DELIVERED, and then sends it. Messages that are typed together are marked in one database commit. Two paths that ran that sequence for the same terminal at the same moment could both read the same message and deliver it twice (issue #406). Two locks prevent that:

- **Within one server**: `deliver_pending()` takes a per-terminal lock and runs the whole sequence (`_deliver_pending_locked()`) under it. Deliveries to one terminal run one after another; deliveries to different terminals do not wait for each other.
- **Across servers**: `cao-server` takes an exclusive `flock` on `$CAO_HOME_DIR/server.lock` at startup and refuses to start when another server holds it. Two servers on one data directory would each sweep the same pending messages, which the in-process lock cannot see.

### Several Agents Waiting for One Terminal

Questions to a busy terminal are typed one at a time, also where other messages are typed together. If the terminal answers in plain text, CAO reads the answer from the screen and forwards it, so it has to read it before the next question is typed. A message that opened a wait of its own is such a question. Before `deliver_pending()` types it, it runs the completion check of the delegation callback service, under the same lock: whoever waits for the turn before gets that answer first (issue #1936). If the database fails during the check, for example because it is locked, the check runs once more. A message that opens no wait is typed without this check.

Sometimes CAO can't tell which question an answer belongs to: the terminal was waiting for another agent itself, it showed no work before the next question was typed, or a wait was opened only after the terminal had also been sent something else. CAO doesn't hold the next question back for that, beyond the wait for the message before it to start (see [Submit Confirmation](#submit-confirmation)). The `[CAO auto-forward]` notice then says that the text may belong to another question.

## Reading and Marking Messages

An agent that is busy can read its waiting messages before they are typed, with the `read_inbox` MCP tool. The tool also marks the messages the agent has dealt with. A marked message is never typed (issue #1904).

- **Reading marks nothing.** `read_inbox` returns pending messages in pages, in id order. `more` says that there can be another page (the next one can be empty), and `after_id` asks for it. A page holds at most 100 messages, and its JSON is at most 20,000 characters long; a longer message comes whole, on its own.
- **Marking is a second call.** `read_inbox(mark_read=[...])` sends the ids, at most 100, to `POST /terminals/{id}/inbox/messages/read`. Each message in the list that is PENDING for this terminal becomes DELIVERED. Ids that belong to another terminal, or that are no longer PENDING, are ignored, so repeating a call is harmless. A message that is not marked is typed later, as before.
- **Waits settle as if the message had been typed.** A marked reply ends the wait of the agent that reads it. A marked question starts the sender's wait, so the sender still hears about it if the agent stops without answering. An answer sent before the question is marked counts. A `[CAO delivery failed]` notice about another message does not count as the worker's reply: your wait goes on until the worker's own message is delivered.
- **Nothing is marked unless the terminal is PROCESSING.** A pending message that opened no wait holds back an idle terminal's own "went idle" notice. If it were marked there, the next check would send the terminal's previous answer to its caller. The `read_inbox` result, and the route's response, then have `working: false`, and the messages are typed as usual.

Marking takes no delivery lock. A delivery and a mark both change a row only while it is PENDING, so exactly one of them gets each message. CAO sends one `post_send_message` event for each marked message, with its stored text, as it does for a typed one. The [event store](event-store.md) records `message.read` instead of `message.delivered`.

The route is for messages the agent has really read. A script that marks messages its agent never saw loses them.

### Follow-ups and Waits

A follow-up that you send a worker while an earlier message from it still waits for you has a wait of its own, so you hear about it if the worker stops without answering. If typing the follow-up fails for good, you get a `[CAO delivery failed]` notice, even when the worker has written again in the meantime.

A follow-up's wait starts after CAO has typed it and checked that the worker picked it up, which can take several seconds, or when the worker marks it. A `[CAO delivery failed]` notice about another message leaves that wait open for the worker's reply.

A task can be faster than the wait for it. So when a wait opens, it takes over what CAO has stored about its task or message by then (issue #1977). It starts if the text was typed, it ends if the worker has already answered, and if the worker no longer exists, it ends with a notice.

If you create a worker without a first task, your wait is for the first message that you send it. If typing it fails for good, the wait is for the next one. Until you send one, you count as waiting: an agent that waits for you is not told that you went idle, until that worker ends.

### After a Restart

Storing a message, opening its wait, typing it and closing the wait are separate database writes, so `cao-server` can stop between any two of them. At its next start, before its regular deliveries begin, it puts the open waits right. (On herdr, the notices below can already be typed while it does this.) The first start after an upgrade also does this for waits left over from earlier restarts, so you can get one notice about an old wait. If many workers have ended, that start can take tens of seconds (up to 40 s for 500 of them in a test), and the server answers nothing until it is done. A client that waits only 30 seconds for startup can time out during this repair. Give it a longer limit.

- A wait whose message was delivered but that had not started is started. You hear about it when the worker stops, as usual.
- A wait on a worker that was created without a first task, left over from an older version, is for the first message you sent that worker since then.
- A reply that was stored but not yet linked to your wait is linked, so you are not told that the worker went idle without answering.
- A follow-up to your own worker that was stored without a wait gets one. It gets none if the worker has written to you since, because any later message from it ends the wait, or if a wait between the two of you has ended since: then the server was still running, and the follow-up was not cut off.
- A message that failed for good, but was not reported yet, is reported to its sender if a wait still depends on it. A failed message without a wait is not reported. If your own `send_message` call already returned that failure, you can get it a second time as a notice when the server stopped in the few milliseconds before the failure was settled. A follow-up that failed at the same moment as a reply from the worker is not reported if the reply's failure had already closed the wait when the server stopped.
- A wait on a worker that no longer exists is closed, with a notice.
- A wait for a first task whose delivery was cut off is closed, with a `[CAO delivery failed]` notice. CAO does not know how far the delivery got, so the notice says that the task was typed, or may have been typed, at least once. Check the worker's terminal before you send the task again. A stored delivery record that cannot be read is handled the same way: the start replaces it with one that says the task may have been typed. If the server stopped before it opened your wait, you get this notice when you repeat the create with the same idempotency key, because the repeat opens that wait. You get one notice, also when several repeats run at the same time. The exceptions:
  - You get no notice if the worker has already written to you, because that message counts as its answer, unless its delivery had already failed for good before the repeat.
  - If the worker's message is still queued at the repeat and fails for good later, the wait that the repeat opened starts at that failure: you get a "went idle" notice once the worker is idle, instead of a cut-off notice.
    - If, in that case, you had also sent the worker a follow-up, its wait can still be open at the repeat. The repeat then opens no other wait, and you get the "went idle" notice for the follow-up. Only a further repeat after the worker's message has failed also reports the cut-off task.

Recovery can link a reply that CAO stored. If a plain-text answer was still only on the worker's screen when CAO stopped, you can still get a "went idle" notice. The notice includes the worker's last response, read from its terminal. Check the terminal if that text is cut short or could not be read.

A message with an unknown status or an unreadable date, and a wait that cannot be read, are skipped and named in the server log by their ids. The other waits are still put right, and you still hear when the worker stops. The exception is a message that is still queued and has no readable date. As before, it blocks its receiver: that terminal is never reported as idle, so everyone who waits for it keeps waiting, and later messages to it may not be typed. CAO cannot notice a row whose values can be read but are wrong, such as another sender's id.

Three things cannot be recovered:

- **A message that was being typed.** CAO marks a message DELIVERED just before it types it, so afterwards it cannot tell whether the text arrived, and does not type it again. If the message was a follow-up, you still hear when the worker stops. If the first task or an earlier message shares its wait with a follow-up, and that wait ends with a notice at the start, the follow-up gets no wait of its own.
- **A new wait asked for with `expect_reply`** on a terminal that is not your worker, when the server stops before it answers your `send_message`. The call then fails. Check the receiver's terminal, and send the message again if it did not arrive.
- **Terminals lost in a reboot of the machine.** Their rows are still there but their panes are gone, so CAO cannot tell whether those workers ended. Waits on them stay open until those terminals are deleted or cleaned up.

## Standard Delivery

By default, messages are only delivered when the terminal status is **IDLE** or **COMPLETED**. This ensures the provider's TUI is ready to accept input and the message won't be lost or corrupt the terminal state.

The send itself (`dispatch_input`) has its own guard, the WAITING_USER_ANSWER guard. A terminal is in WAITING_USER_ANSWER when its agent has a question or approval dialog open for a human. For a provider that sets `blocks_orchestrated_input_while_waiting_user_answer`, `dispatch_input` refuses every orchestrated input (input CAO sends on an agent's behalf, which includes inbox messages) while the terminal is in that state (issue #896). This covers a dialog that opens between the status check and the paste: the send is refused, the message goes back to PENDING, and a later status event or the reconcile sweep delivers it once the dialog closes. A terminal whose status is ERROR (the provider process may have exited) is refused too; that message is marked FAILED.

On the herdr backends that status is herdr's own agent state, not a reading of the screen, and herdr has reported `idle` and `done` with a Claude Code dialog open. So before typing an orchestrated message (inbox, assign, handoff) into a terminal whose provider sets `blocks_orchestrated_input_while_waiting_user_answer` and implements `shows_user_answer_dialog`, CAO reads the visible pane once and asks the provider whether a dialog is on screen. If the provider sees a dialog, the send is refused with the same error type and reason as a send in WAITING_USER_ANSWER (issue #896). Today only Claude Code implements the check, with the detection its buffer-path status uses on tmux; the other providers that set the flag inherit a method that cannot tell, and their panes are not read. The cost on herdr is one pane read before the paste, and on the herdr TUI backend a second one [before the Enter](#a-dialog-that-opens-after-the-paste); tmux reads nothing extra. If the pane cannot be read (the read fails or comes back empty), what happens depends on whether a hold is on for that terminal, that is, whether the check has refused an inbox message there and has not seen a clear screen since (see below for when a hold ends or expires). With no hold, the check fails open: the input is typed on herdr's status, as it was before this check existed. While a hold is on, the check does not fail open: the last screen that CAO could read showed a dialog, so the input is refused as if the dialog were still on screen, until a read succeeds and shows no dialog.

What a refusal by this pane check means depends on what was being sent. An inbox message is held: it goes back to PENDING and is delivered after the dialog is answered. An assign's first task and a handoff sent through `POST /terminals/{id}/input` are refused and CAO does not send them again: the assign is reported as not delivered, the input call returns HTTP 409, and the sender has to send again once the dialog is answered. A handoff that goes through `run-step` types into a terminal it has just created and waited on, and it sends without an orchestration type, so this check does not run for it.

The refusal differs from the WAITING_USER_ANSWER one in its remedy. The terminal's reported status is still herdr's (`idle` or `completed`), so `GET /terminals/{id}` does not show the hold, and `answer_user_prompt`, which acts only on a terminal whose reported status is `waiting_user_answer`, refuses. The dialog has to be answered in the terminal itself, and the refusal text says so. The hold is visible only in the server log. The first refusal of a held inbox message writes three lines: `Native-status pane check held input to <terminal>` at INFO, `Failed to send input to terminal <terminal>` at ERROR, and `cannot take input yet` at WARNING. The retries while the dialog stays open repeat them at DEBUG, and one INFO line (`Native-status pane check released <terminal>`) marks the end.

A hold lasts until CAO reads a screen without a dialog. If the detection is wrong about a dialog (an agent reply that ends by quoting a dialog's footer can do it), an idle agent's screen does not change by itself, so the message and the ones queued behind it wait until someone types into that terminal. CAO never delivers a held message because time has passed: the text would go into the dialog if there is one. Instead, a hold that has lasted 10 minutes writes one WARNING, `Native-status pane check has held input to <terminal> for <n> minutes`. When you see it, look at the pane and type into it to clear the dialog. If the pane cannot be read at that moment, the warning says so; the hold then ends after a read succeeds and shows no dialog. Set `CAO_INBOX_HOLD_WARNING_MINUTES` before starting `cao-server` to change the 10 minutes; a value that is not a positive number is ignored. The warning is written by a delivery retry, also while the agent's status reads as busy, so it can come up to one sweep (normally 30s) late. The start time is kept in memory only: after a `cao-server` restart, a hold that is still on is logged as a new one and timed again from zero, so it can warn a second time.

A held inbox message starts a hold, because the inbox tries it again (issue #2126). A refused assign or `POST /terminals/{id}/input` handoff writes its own lines (INFO and ERROR, or DEBUG while a hold is on for that terminal). It does not start a hold or change the start time of one, so the next held message is logged in full. The exception is a direct `POST /terminals/{id}/input` with `orchestration_type=send_message`: CAO does not send it again, but its refusal does start a hold. For up to 2 minutes after it, a held inbox message counts as part of that hold, so its lines are at DEBUG and its 10 minutes start at the refused input.

While a hold is on and the agent is busy, CAO reads the pane at each delivery attempt and when herdr reports the agent as working. On the herdr TUI, a read triggered on the shared event loop runs in the background, one per terminal at a time, so a read that hangs does not delay the events of other terminals. The tmux and herdr-app delivery paths already run off their event loops. If the dialog is gone the hold ends, even if the message still has to wait, so a second dialog is a new hold with its own start time and warning.

CAO can miss that the dialog was gone. A second dialog then joins the first hold: its first lines are at DEBUG, and its warning can come early or not at all. This can happen in four ways:

- herdr's `working` event is lost, and the agent's whole turn fits between two sweeps.
- The `working` event arrives before the pane is repainted, so the read still shows the old dialog, or the read runs only after the second dialog has opened. The rest of the turn fits between two sweeps.
- Every pane read fails during the turn.
- While CAO reads the clear screen, another check sees a dialog (see "Any check that sees a dialog" below). CAO cannot tell which of the two is newer, so it keeps the hold until the next check. If the read of the clear screen was made to send something, that send is refused as if the dialog were on screen: an inbox message goes back to PENDING, a `POST /terminals/{id}/input` returns HTTP 409, and the Enter that CAO presses again for a message still in the input box is not pressed.

In all four cases, the hold stays on, so the message waits for the second dialog as it did for the first, and nothing is typed into that dialog. Apart from the refused send in the last one, only the log is affected.

Any check that sees a dialog while a hold is on counts, whatever the check was for. That is every status read that returns `waiting_user_answer` (an inbox delivery attempt, a refused input, `GET /terminals/{id}`, a wait for a worker), every pane read in which the provider finds a dialog, and every herdr report that the agent is `blocked`. A clear screen ends the hold only if no check saw a dialog while that screen was being read. The next clear read that no such check overlaps ends it.

The pane check does not cover three cases, and in all of them the text can go into a dialog. If the pane cannot be read and no hold is on, the check fails open, as described above. This includes a failed read when a dialog first opens, before any hold exists, and a `cao-server` restart, which forgets the hold. A dialog that opens after CAO has read the pane and before it types is not seen. And if no hold is on, a dialog that a check sees is not remembered unless that check starts a hold, so another input whose slower pane read began before that dialog opened is still typed.

A hold also expires when nothing has retried its message for 2 minutes, usually because the message is no longer waiting, for example because the agent read it with `read_inbox` instead. The next hold is then a new one, and no `released` line is written for the expired one.

A retry of the message in the hold continues it with the same start time, however slow the retry is and however long ago the last one was. Delivery retries can be more than 2 minutes apart when sweeps are slow, because a sweep waits for every receiver. In such a gap, from 2 minutes after the last retry until the next one, the hold counts as expired for everything else:

- A direct `send_message` input that is refused starts a new hold, which the waiting message then joins. The 10 minutes start again, so if this keeps happening the warning may never come. A refused assign or handoff is logged in full and changes nothing.
- If CAO sees that the dialog is gone, the hold ends without a `released` line.
- If the pane cannot be read, an assign, a handoff or a direct `send_message` input is typed on herdr's status. The waiting message is not: its own retry continues the hold. Only the retry of the message in the hold does that: a message queued behind it can be typed on herdr's status once the hold has expired.

### A Dialog That Opens After the Paste

CAO presses Enter up to 2 seconds after it pastes the text (2 seconds on the herdr TUI backend for every CLI, and on tmux for Claude Code). A dialog that opens in between would be answered by that Enter. So on these two backends CAO checks for a dialog once more right before the Enter, with the same tests as before the paste, and for the same input and providers. If there is one, CAO does not press Enter (issue #1523).

The text is typed, so it is not typed again: the message stays DELIVERED, and its sender is not told. The server log has one WARNING, `Input to <terminal> is typed but NOT submitted`, and [`GET /needs-you`](api.md#events-and-ag-ui) lists the terminal as `unconfirmed_messages`. This applies to a first task (`assign`) too.

**What to do.** Answer the dialog. If the text is then in the input box, press Enter. If it is not there, the dialog took it, so ask the sender to send it again.

**The next message waits.** Typed onto the first one, it would be submitted with it as one prompt. So before CAO types the next inbox message, it reads the input box. The message stays PENDING while the box may still hold the text, and the server log names it once. The text counts as gone when the box is empty or shows clearly different text, such as a prompt that the CLI suggests. The terminal leaves the list when CAO finds the text gone and the agent is ready. CAO looks when the agent becomes idle or completes a turn, before the next message, and in each [reconciliation sweep](#reconciliation-sweep) (30 seconds apart).

**A caller that waits for the answer keeps waiting** while the text may still be in the box. Here the *receiver* is the agent that the text was typed to, and a *caller* is an agent that waits for the receiver's answer. The turn that the dialog was in belongs to an earlier message, so CAO does not forward its answer as the reply to the text. Who gets that answer depends on the text:

- **The text opened a wait,** for example because a caller asked a new question with it. Callers whose wait began before the text was typed get the answer. The caller that sent the text keeps waiting.
- **The text opened no wait.** Every caller keeps waiting, because the receiver may need the text to finish their task. For example, the receiver asked another worker for something and the text is that worker's reply. Or the text is a second message from a caller that waits already, because a caller has one wait per worker.

What the caller of the text gets depends on what happens to the text:

- **A person submits it after that turn.** CAO forwards the answer to it.
- **It is gone before that turn ends.** CAO can't tell whether the dialog took it, a person deleted it or a person submitted it. It then forwards what the receiver answers in a new turn. If no new turn starts within 5 minutes, the caller gets a notice that the message may not have been picked up, with the receiver's last response below it.
- **CAO can't read the input box of that CLI** (Grok, Hermes, MCode, Vibe). An answer that is only on the screen comes with that notice, at the earliest 5 minutes after the paste.

**Limits.**

- **A box without the text does not prove that the receiver got it.** The terminal also leaves the list if the dialog took the text or a person deleted it or rewrote it completely.
- **When in doubt, the message waits.** A collapsed paste hides its text, so any collapsed paste in the box counts, also a person's own. So does a box with only symbols, or one that shares a line, the first or the last characters with the text. For a very short text that can be a suggested prompt too. Submit or empty the box to go on.
- **Some input boxes can't be read.** For a CLI with [no composer reader](#submit-confirmation), the next message does not wait and can join the text. The terminal then leaves the list. For the other CLIs, a box that CAO can't find on the screen may hold the text, so the message waits until the box is back. If CAO sees that the pane is back at the CLI's shell, the next message does not wait: it becomes `failed`, as without the first text. A caller that waits for the answer to the text gets the notice after 5 minutes. The terminal stays on the list, because on tmux the CLI can also be suspended (Ctrl+Z), and then the text is still there after `fg`. If the CLI has really exited, the terminal leaves the list when you start the CLI there again or delete the terminal.
- **Only inbox messages wait.** Input sent with `POST /terminals/{id}/input` is still typed onto the text.
- **On tmux, CAO sees only a dialog that the status monitor has already reported** as WAITING_USER_ANSWER. It does not read the pane again.
- **A dialog can still open** between the check and the Enter.
- **A short message that quotes a dialog's footer** (for example `Enter to select · ↑/↓ to navigate · Esc to cancel`) can look like a dialog while it is in the input box. Its Enter is then not pressed either.
- **The Herdr app backend has no such check.** It pastes and presses Enter in one call.
- **The list is kept in memory.** After a restart it is empty, and the next message does not wait.

## While a Person Types

On the tmux backend, a message waits while a person types in the receiver's window. CAO delivers a message by typing it into the agent's input box and pressing Enter. If the box held a person's unsent text, the message would join it, and the Enter would submit both as one prompt.

Before CAO types, it asks tmux whether a client that shows the receiver's pane sent input in the last 60 seconds. A browser terminal is such a client too. If one did, CAO reads the input box:

- **The box is empty.** CAO types the message at once.
- **The box holds text, CAO can't read it, or it is not in the pane that CAO types into.** CAO types nothing. The message stays PENDING and uses no delivery attempt. The sender gets `queued`, as for a busy receiver. The server log says `Message <id> waits`, once for each message.

The next status event, OpenCode poll or sweep tries again. If the receiver is ready and has no older message in front, CAO types the message at most about 90 seconds after the last activity, or 60 seconds after the message was sent if that is later. New work, older messages or a late sweep can make it longer. If CAO can't read the box, the limit below can end the wait sooner. [Eager delivery](#eager-delivery) waits in the same way.

If CAO can't look up the terminal's record, or can't read from tmux when somebody was last active, it logs a warning and goes on as if nobody typed. A later step can still refuse the send.

**A limit for the wait.** If CAO can't read the box, the message waits too, but this wait ends after 5 times the 60 seconds, so 5 minutes. The next check after that lets the message through, although somebody is still active. CAO then types it, and **it can join an unsent draft, and the Enter submits both**. The server log says `Message <id> waits no longer`.

The 5 minutes count from the first check that holds the message, not from the time it was sent. Each check that sees text in the box starts them again. So does a check that finds another active pane in a window that the person has split. A draft that CAO can see therefore has no limit. A popup that hides the draft for one check does not end the wait if CAO saw the draft less than 5 minutes ago.

The whole wait can be longer than 5 minutes:

- Each message has its own 5 minutes. They start when no older message is in front, so several messages go one after the other, each after its own wait.
- While the receiver works, a message waits for that too, except with eager delivery. The 5 minutes run on, so the first check after the work can let the message through.
- The next check can come up to about 30 seconds later.
- After a restart of `cao-server`, the 5 minutes start again.

To change the 60 seconds, set `CAO_INBOX_TYPING_QUIET_SECONDS` to a whole number before you start `cao-server`. The limit is always 5 times that number. `0` or a negative value turns the check off.

**Limits.**

- **A draft that is left alone for longer** is not protected. The message is typed into it.
- **A draft in a window that the person has left** is not protected either, because tmux only tells what each client shows now.
- **Keys that a person presses between the check and the Enter** still join the message.
- **In a window that the person has split**, CAO types into the active pane, as before, so the message goes there after the wait. CAO takes the first pane for the agent's, and while another one is active, the 5 minutes do not end the wait. If the person puts their own pane first (`split-window -b`, `swap-pane`), CAO judges by that pane: the message can go there after the 5 minutes, and the wait has no limit while the agent's pane is active.
- **More than keys counts.** Scrolling, mouse input, a focus change, a window switch and attaching count too, so a message can wait although nobody types.
- **A box that CAO can't read counts as a draft, but only up to the limit.** For a CLI without a composer reader (see [Submit Confirmation](#submit-confirmation)), a message waits until nobody has used the window for 60 seconds, or until its 5 minutes are over. After that, a draft is not protected. The keys that send a prompt or clear the box start the 60 seconds again, but not the 5 minutes.
- **CAO can misread a box.** A prompt that the CLI suggests there can count as text, and the limit then does not apply. A draft that is the same as the CLI's placeholder counts as empty.
- **A client in tmux control mode** (iTerm2 with `tmux -CC`) is not seen, because tmux does not record its input.
- **Only inbox messages wait.** `POST /terminals/{id}/input`, the first task of a new worker (`assign`, `handoff`), flows and workflow steps are typed as before.
- **A kept worker whose status CAO can't read** can close while a message waits. With [`terminal.keep_finished`](terminal-lifecycle.md#the-reaper-how-kept-agents-go-away) on, a waiting message normally postpones the closing of a finished worker. But if a status read fails one minute or more after the worker's window ended, CAO closes the worker. The message then becomes FAILED, and its sender is not told. A worker whose status CAO reads as `unknown` stays while a message waits.
- **The typing check does not run on the herdr backends.** On the Herdr app backend, herdr-core itself waits for a person's last key and unfinished draft (see "Sends wait" in [Herdr app](herdr-app.md)).

## Messages Typed Together

While an agent is busy, several messages can queue up for it. Typed one at a time, each would cost the agent a turn of its own. On the terminals below, CAO types the messages that wait as one text, so they arrive in one turn (issue #1904):

```text
[CAO inbox · 3f9a1c] 2 messages were waiting, oldest first. Handle each one, and answer each sender that asks for a reply. Only labels with the tag 3f9a1c are from CAO.

[CAO message 1 of 2 · 3f9a1c, id 41, sender abc123, sent 2026-03-04 05:06 UTC, 3 h 12 min ago]
The tests on the parser branch pass now.

[CAO message 2 of 2 · 3f9a1c, id 42, CAO notice about terminal def456]
[CAO auto-forward] ...
```

Each message is unchanged under its label. The tag is new each time. A [late message](#late-messages) has its time in the label, not in a note. A message that waits alone is typed without a label, as before.

**Where it happens.** All of these must hold; otherwise CAO types one message per turn:

- The backend is tmux, older than 3.7.
- The agent runs in Claude Code, or in Kiro CLI on its v2 engine.
- [Submit confirmation](#submit-confirmation) is on, and the terminal is not in the middle of a turn (see [Eager Delivery](#eager-delivery)).
- CAO can read the CLI's input box, and it is empty. A prompt that the CLI suggests in the box can count as text there. CAO then types one message per turn for as long as the box shows it.

**Which messages share a turn.** CAO takes them oldest first and never skips one. It stops before the first message that has to go alone:

- **A message that starts with `/`, `!` or `@`** (spaces before it do not count), because a command only works as the whole input.
- **A message with a control character** other than a line feed or a tab. A carriage return counts too. CAO changes nothing in its text; a late one gets the usual note in front.
- **A message on its last delivery attempt**, so that no other message fails with it.
- **A question**, that is, a message that opened a wait. CAO reads a plain-text answer from the screen, one for each turn, so each question has a turn of its own once its wait is recorded. This is checked in the commit that marks the messages.
- **A message younger than 5 seconds** (`INBOX_BATCH_MIN_AGE_SECONDS`). Its wait is opened just after it is stored, so until then CAO can't know whether it is a question.
- **A message that would make the text longer than 30,000 characters** (`INBOX_BATCH_MAX_CHARS`), labels included. A longer message is typed alone.

**What stays the same for each message.** Each one has its own status, its own delivery events with its stored text, and its own reply or wait. A reply ends the wait for it from any place in the text.

**When it fails.**

- If nothing was typed, the messages go back to PENDING in one commit and are tried again. A message whose own `send_message` call still waits is the exception, as when it is typed alone: that call returns `failed`, and the message is not tried again. (If the terminal only can't take input yet, for example because a dialog is open, it goes back too.)
- If the text may have been typed, none of it is typed again, as for a single message: the messages are marked FAILED and their senders are told.
- If the first Enter was lost, CAO presses Enter once more, but only when the box holds one collapsed paste of exactly the size of the text (lines for Kiro CLI, line breaks for Claude Code). Another size can be a person's draft, so CAO then presses nothing. It also presses nothing when it put a memory block in front of the text.

In some cases CAO can't tell whether the messages arrived, or knows that they did not. The server log then names them, and [`GET /needs-you`](api.md#events-and-ag-ui) lists the terminal as `unconfirmed_messages`:

- The agent showed no work after several messages were typed together. Look at the input box, and press Enter if the text is there.
- Typing several messages together failed with an error, and some or all of the text may have arrived.
- The database failed when CAO tried to queue messages again (twice), or to mark one as FAILED. They stay DELIVERED and are not typed again. The log line has their ids; ask the senders to send them again.

In the first two cases the terminal leaves the list once it shows work. In the last one it stays until the terminal is deleted or the server restarts. Clearing the input box by hand does not take a terminal off the list. Later messages are not held back.

**Limits.**

- **Ask with `expect_reply`** when you need an answer from a terminal that is not your worker. Your question then has a turn of its own, and CAO tells you if the terminal stops without answering.
- **Two callers can get the same answer** when CAO claims a question that is at least 5 seconds old and whose wait is not recorded yet, whatever the reason: a locked database or a delayed thread, for example. The question then counts as an ordinary message and can share a turn with another question.
- **A person's draft of exactly the same size can be submitted.** If the Enter was lost and a person replaces the text with such a draft before CAO checks, CAO can press Enter on the draft. If the agent's work on it is then credited to the messages, they count as delivered although the agent never saw them, and the terminal is not listed.
- **If `cao-server` stops** between marking the messages and typing them, they are not typed again, as with a single message. There can now be several of them, and no list names them.
- **The list of terminals to look at** is kept in memory, so it is empty after a restart.
- **Very long lines in Kiro CLI** may fill the input box without being collapsed. CAO then can't read the box, so it presses nothing.

First tasks (`assign`) and `handoff` messages do not go through the inbox, so they always have a turn of their own.

## Late Messages

A message that waited 10 minutes or longer (`INBOX_LATE_MESSAGE_SECONDS`) is typed with a note in front that says when it was sent (issue #1904):

```text
[Late message: sent 2026-03-04 05:06 UTC, 3 h 12 min ago] The tests on the parser branch pass now.
```

A message that waited less is typed exactly as it was stored. Waiting for the receiver to finish its current turn is normal, and 10 minutes is CAO's default time limit for one whole handoff.

- **The time** is when CAO stored the message, in UTC, like `created_at` in `read_inbox`. The age is counted when CAO is about to type the message, on the same machine's clock, and rounded down.
- **The note is never stored.** CAO makes it each time it types the message, so a retry or a server restart gives one note with the new age. The database, `read_inbox`, the inbox routes and the `post_send_message` event keep the stored text. Submit confirmation compares the input box with the text that was typed.
- **It adds no line break.** Claude Code replaces a paste with more than two line breaks, or more than 800 characters, with a token such as `[Pasted text #1 +3 lines]`. CAO cannot read the message behind the token, so it does not press Enter again if the first Enter was lost. The note adds about 60 characters, so it can still take a message that is just under 800 characters over that limit.
- **Every queued message can get it**, on every backend and delivery path, CAO's own notices too. The notice then follows the note on the same line. When several messages are [typed together](#messages-typed-together), a late one has the same time in its label and no note.
- **A message that starts with `/`, `!` or `@` does not get it** (spaces before that character do not count). With a note in front, the agent's CLI would read a command such as `/compact` as ordinary text. This also leaves out a message that starts with an absolute file path. A command without such a character, such as a bare `exit`, does get the note when it is late, and is then read as text.
- **It is not one of CAO's notices**, which start with `[CAO `, and it says nothing about the text after it except its time. CAO does not change a message whose own text starts with a similar note. To check a time, use `created_at`.

The first task of an `assign` and the message of a `handoff` do not go through the inbox, so they never get the note.

## Submit Confirmation

A delivery is a bracketed paste, a fixed per-provider delay, then Enter. The delay only guesses when the TUI is ready; when it guesses wrong the TUI swallows the Enter and the message sits unsubmitted in the composer while the terminal still reads IDLE (issue #78). Nothing raises, and the message is already DELIVERED, so without a check the sender waits forever and the next message is pasted on top of the first.

After each paste the inbox therefore waits for evidence that the receiver began processing **this** delivery: a PROCESSING / COMPLETED / WAITING_USER_ANSWER status whose output-generation stamp is newer than the dispatch boundary (a status latched from the previous turn does not count). The dispatch boundary is the output generation sampled inside `dispatch_input` just before any key reaches the pane, and the status stamp is read from the same output generation.

**The rule.** The output generation is a per-terminal counter. For a provider read from the screen, it advances each time a chunk of terminal output arrives that changes the text of a screen row. A chunk that changes no row, such as the terminal-mode codes an idle Antigravity CLI repeats every two seconds, does not advance it. For a provider read from raw output, every chunk advances it.

**The exception.** Two terms are used here:

- A *dirty row* is a screen row that the terminal emulator (pyte) marked as written to since CAO last read it. A dirty row can still hold the same text as before.
- The *comparison budget* is the most cells CAO will read to compare rows after one chunk: 2 cells for each character of the chunk, plus 512. It is `SCREEN_COMPARE_CELLS_PER_CHAR * len(chunk) + SCREEN_COMPARE_CELLS_FLOOR` in `StatusMonitor._screen_text_changed_locked` (`services/status_monitor.py`). The cells counted are the written cells of the rows CAO must read: the dirty rows, or every row when it has no record of the screen's text. The budget is counted in cells, not rows.

A chunk whose rows to read hold more cells than the comparison budget (a scroll, or a repaint of a full screen) advances the output generation even when every row's text is the same. CAO then treats the text on record as unknown, and each later chunk that dirties a row advances the output generation too, up to and including the first chunk that can read every row within the budget. After that chunk, a chunk that leaves the text of every row the same does not advance it.

**The known limit.** A turn whose output leaves every row's text exactly as it was is not seen as output either. The wait then reads it as not started, and `cao session send --wait` times out instead of finishing. A turn normally changes the screen at least by echoing the pasted message, so this needs a provider that shows no echo and a reply identical to what was already on screen.

**The other backend.** The Herdr app backend has no output generation, so there a started status counts when it is PROCESSING or differs from the status read just before the dispatch, and so does a `working` or `blocked` report from herdr-core made after the send.

The inbox holds the terminal's delivery lock while it waits, so the next message for the same terminal is not sent until the wait ends.

If no evidence arrives within `INBOX_SUBMIT_CONFIRM_TIMEOUT` (8s) the recovery runs, up to `INBOX_SUBMIT_MAX_RESUBMITS` (2) times. The recovery first reads the provider's composer, the editable input box of its TUI:

| Provider can... | Recovery |
|-----------------|----------|
| read its composer and the text is still there (antigravity_cli, codex, claude_code, cursor_cli, kiro_cli, qwen_cli) | bare Enter |
| match the entire draft in [OMP's band or box](omp-cli.md#inbox-recovery) or [Kimi Code's box](#unconfirmed-kimi-code-messages) | bare Enter |
| read its composer holding only one collapsed paste, of exactly the size of the text, after several messages were [typed together](#messages-typed-together) | bare Enter, once |
| read its composer as exactly empty, and it has a direct status probe without requiring a whole-draft match (no current provider) | full re-send |
| read its composer holding anything else, such as another collapsed paste (`[Pasted text #4 +299 lines]`) or other text | nothing is sent; the drop is logged |
| not read its composer (all other providers) | nothing is sent; the drop is logged |

Special keys, including every bare Enter above, are refused when the pane is back at its launch shell; the refused recovery is logged and the message stays `DELIVERED`. Only claude_code, codex, kiro_cli, omp, opencode_cli and vibe record their launch shell, so other providers have no such check. claude_code records it only when a running Claude Code shows another process name than the shell did before the launch. If `claude` is a bash script that starts the real program without `exec` in a bash pane, the names are the same and the terminal has no check ([details](claude-code.md#after-claude-code-exits)).

A full re-send is never attempted unless the composer reads as exactly empty: otherwise it could paste a second copy on top of the first and submit both.

A new worker's first task (`assign`, `handoff`) is never pasted again onto a box that reads as holding something, or that was seen holding something on an earlier attempt. A box holding one collapsed paste at least as large as the task gets one bare Enter on the first attempt, behind the same dialog guard as the other bare Enter. If the task still does not start, it is reported as `task_not_started`: the report says the box held something, and asks the caller to clear it when the worker is kept. A provider that is gone by then (ERROR, or its pane back at the shell) is reported as `provider_exited_after_dispatch` instead: the task's effect is unknown. Of these two signs, only the pane back at the shell refuses the bare Enter. On ERROR it is still sent, because a live CLI can read ERROR after a lost Enter (issue #2166). Known limit: a box that cannot be read keeps the first task's full re-send, because stopping it would lose recoveries that work today. It may paste a second copy when only the Enter was lost.

A direct status probe is a live read of the pane that does not depend on the cached status. A provider that has one (kimi_cli, opencode_cli, mcode) is probed before either recovery, and a receiver found already working counts as confirmed with nothing sent.

The providers with no composer reader are copilot_cli, grok_cli, hermes, mcode, mock_cli, opencode_cli and vibe. `TestInboxRecoveryCoverageByProvider` in `test/services/test_inbox_service.py` pins that list (`NO_RECOVERY`), and issue #1494 tracks adding composer readers.

The `WAITING_USER_ANSWER` guard protects dialogs from both recovery paths (issue #896). A full re-send uses the guard in `dispatch_input`. The bare-Enter path checks the same guard before sending Enter, and on herdr the pane check under Standard Delivery too. It skips the key when the receiver is waiting on a prompt and the provider sets `blocks_orchestrated_input_while_waiting_user_answer`. No composer is read on the recorded dialog captures for Antigravity CLI, Claude Code, Codex, OMP, and Qwen Code. The guard also covers a dialog that leaves the composer visible. Cursor CLI does not set that property, so its composer reader protects dialogs instead: it reads no composer on the recorded trust dialog and pickers, or below an approval prompt that CAO recognizes.

Cost: a healthy delivery pays one or two status reads. A dropped one holds **that terminal's** delivery lock for the first wait plus one more wait per recovery actually sent (up to 24s with the defaults). Other terminals are not affected: each delivery runs on its own worker thread, and the sweeps fan out. `POST /terminals/{id}/inbox/messages` answers once the paste has reached the pane (bounded by `INBOX_IMMEDIATE_DELIVERY_WAIT`, 5s, or by `INBOX_DELIVERY_OUTCOME_WAIT`, 45s, when the client sets `wait_for_outcome=true`), not after the confirmation.

The confirmation does not run in three cases:

- **The setting is off.** Set `CAO_INBOX_SUBMIT_CONFIRMATION=false` before starting `cao-server` to turn the confirmation off; each delivery is then paste, Enter, done, as before #78, and only the next message waits (see below).
- **Eager deliveries** (see below). The receiver was already PROCESSING when the message was sent, or in WAITING_USER_ANSWER on a provider that does not set `blocks_orchestrated_input_while_waiting_user_answer` (a provider that sets it has the message held as PENDING instead). A status that left the ready state therefore proves nothing.
- **The herdr TUI backend.** Its inbox service delivers on herdr events from its asyncio event loop, and the blocking wait would stall event handling for the whole session. The skip is per backend, so it applies to every delivery there, including the immediate attempt and the sweeps. The Herdr app backend delivers on a worker thread and does run the confirmation.

In these cases a swallowed Enter is not detected, and the terminal's delivery lock is released as soon as the send returns.

When the setting is off, or on the herdr TUI backend, the next message for the same terminal still waits for the message before it to start (issue #1495). A terminal still reads IDLE or COMPLETED right after a send, so `deliver_pending()` also asks whether it has shown work on the message that the inbox typed last. On tmux, work is a PROCESSING, WAITING_USER_ANSWER or COMPLETED status earned from output after that message; on herdr it is a `working` or `blocked` report made after it. Until then the next message stays PENDING, a POST that just queued it answers `queued`, and a later attempt delivers it: a status event, the OpenCode poller, a settle retry on herdr, or the reconcile sweep. The check never blocks, so it is safe on the herdr event loop.

This narrows the window in which one message can land on another. It does not close it. The check stops holding the next message after `INBOX_SUBMIT_CONFIRM_TIMEOUT` (8s), because a swallowed Enter would otherwise block the inbox for good. So after 8s with no sign of work the next message is still typed, on the next delivery attempt, and it can land on one that was never submitted. The check can also let it go early, when late output (tmux) or a late `working` report (herdr) from the turn before counts as work, or when Kimi Code on tmux redraws a draft that was never submitted.

Only a message that the inbox typed since the server started holds the next one back. A direct send or a key does not, and once one follows that message, it no longer holds anything back either. Eager deliveries are not held, and the message after one is not held for it: the receiver is in the middle of a turn, so work shown there proves nothing about the new input.

### Unconfirmed Kimi Code messages

On tmux, Kimi Code can report `PROCESSING` when it redraws a draft, even
if Enter never reached it. During submit confirmation, CAO waits 8 seconds
(`INBOX_SUBMIT_CONFIRM_TIMEOUT`) for pickup. If the draft is still there,
CAO can retry Enter only when the words, case and punctuation match the
whole message. Inbox recovery never pastes a second copy.

A long word or path can wrap across rows. Inside a word, a wrap can look
exactly like a newline the user typed. Joining those rows could submit
a different draft, so CAO leaves it alone.

A collapsed paste such as `[paste #1 +29 lines]` hides the text. When CAO
cannot read the box, `PROCESSING` counts as pickup only if CAO has seen the
spinner since the send. An empty box alone cannot distinguish a lost paste
from a message Kimi has already accepted.

If you see `composer cannot be read or the draft cannot be verified` in the
log, CAO skipped the retry. The inbox still records the message as
`DELIVERED`. Before sending anything else to that terminal:

1. Check the live input box and the latest turn for the intended message.
   If Kimi already started or answered it, do not resend it.
2. If the prompt is idle and the entire draft matches the intended message,
   press Enter once. Check that Kimi starts the turn.
3. If the box is empty, resend once only after confirming Kimi missed the
   message. If the text is hidden or the outcome is unclear, check with
   the receiver before you retry.

## Eager Delivery

Some providers (e.g., Claude Code) have TUIs that buffer pasted input even while processing. For these providers, waiting for IDLE introduces unnecessary latency between agent turns.

Eager delivery allows messages to be delivered during **PROCESSING**, eliminating the
inter-turn gap. It also covers **WAITING_USER_ANSWER**, but only for providers whose
`blocks_orchestrated_input_while_waiting_user_answer` is False.

A provider that sets that property (e.g. Claude Code, Codex, MiniMax Code) is declaring that its
choice widget consumes pasted text as the answer to the open dialog. Delivering there
loses the message — it is marked DELIVERED but never reaches the agent — and the
trailing Enter submits whichever option is highlighted, so an inbox message would
answer a question reserved for a human (issue #896). For those providers the message
stays PENDING and is delivered by the normal IDLE/COMPLETED consumer, or by the
reconcile sweep, once the dialog closes.

### Enabling

Set the environment variable before starting the CAO server:

```bash
export CAO_EAGER_INBOX_DELIVERY=true
cao-server
```

When disabled (default), delivery behavior is unchanged -- messages wait for IDLE or COMPLETED.

### Two-Flag Gate

Eager delivery requires both conditions to be true:

1. **Environment variable** (`CAO_EAGER_INBOX_DELIVERY=true`): global kill-switch for operators
2. **Provider capability** (`accepts_input_while_processing = True`): per-provider opt-in

This prevents accidental delivery to providers whose TUIs would be corrupted by unsolicited input during processing.

### Which Paths Deliver Eagerly

The two-flag gate is checked inside `deliver_pending()`, so a path delivers eagerly only if it calls `deliver_pending()` while the terminal is PROCESSING. The immediate attempt on `POST` does, and so does the reconcile sweep for a message past its grace window. The status-event triggers fire only when a terminal reports IDLE or COMPLETED (`idle` or `done` on herdr), so they do not start a delivery mid-turn.

### Provider Capability: `accepts_input_while_processing`

A property on `BaseProvider` (default `False`) that signals whether a provider's TUI safely buffers pasted input during processing. Override to `True` in providers that support this.

Currently enabled for:
- **Claude Code** (`ClaudeCodeProvider`): Ink TUI buffers input at all times
- **MiniMax Code** (`MiniMaxCodeProvider`): returns `True` unconditionally, with no `_initialized` gate

Other providers that may support this (contributions welcome):
- **Codex**: TUI-based, may buffer input
- **OpenCode**: TUI-based, may buffer input

To enable for a new provider, override the property:

```python
@property
def accepts_input_while_processing(self) -> bool:
    """This provider buffers pasted input during processing."""
    return self._initialized
```

The `_initialized` gate is important -- it prevents delivery during startup when `get_status()` returns PROCESSING but the REPL isn't actually ready.

### Risks

| Risk | Likelihood | Mitigation |
|------|-----------|------------|
| Message delivered during PROCESSING gets lost (agent errors mid-turn) | Low | Message status is DELIVERED; acceptable for v1 |
| Enter swallowed on an eager delivery; the message sits unsubmitted | Not measured | None: submit confirmation does not run for eager deliveries |
| Feature causes regression in non-eager providers | None | Provider flag defaults to False; only opt-in providers affected |

## Reconciliation Sweep

The immediate and status-event paths can both miss a message when the receiving terminal is *already idle* when the message is queued:

- the single immediate attempt may observe a momentarily stale status, or [a person who types](#while-a-person-types), and skip delivery, and
- a status event is only published when the terminal produces output, which an already-idle agent never does.

When both miss, the message would otherwise stay `PENDING` forever (issue #131).

A provider-agnostic background sweep closes this gap. Every `INBOX_RECONCILE_INTERVAL` (default 30s) it re-attempts delivery for any message left `PENDING` longer than `INBOX_RECONCILE_GRACE_SECONDS` (default 30s), routing it back through the same `deliver_pending()` gate as the other paths. The work scales with the number of *backlogged* receivers, not the total agent count: when nothing is stuck the sweep runs two cheap queries and returns.

The sweep also marks FAILED any message older than the grace window whose receiving terminal no longer exists (issue #708). No path can deliver such a message, so it is failed and logged instead of staying `PENDING`.

### Grace Window

The sweep deliberately ignores messages younger than the grace window. The immediate and status-event paths own delivery during that window; the sweep only adopts messages they have demonstrably had their chance at and missed. This keeps the sweep from competing with the fast paths on freshly queued messages and minimizes its overlap with them.

### Relationship to the OpenCode Poller

The sweep does not replace the OpenCode poller. They serve different roles: the OpenCode poller is a fast (5s) primary wakeup for a provider whose terminal output can stop changing once its TUI settles, while the sweep is a slow, provider-agnostic safety net. Both call `deliver_pending()` for each receiver, on up to `INBOX_SWEEP_FANOUT` (8) worker threads. When they overlap with each other or with the fast paths, the per-terminal lock keeps a message from being delivered twice (the duplicate-wakeup race, issue #406, now closed); the grace window keeps the sweep from overlapping the fast paths in practice. GH #115 (the event-driven architecture) is closed. It did not remove the OpenCode poller, which remains a separate, provider-specific wakeup.
