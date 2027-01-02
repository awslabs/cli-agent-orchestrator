# Web UI

CAO includes a web dashboard for managing agents, terminals, and flows from the browser.

![CAO Web UI](https://github.com/user-attachments/assets/e7db9261-62b1-4422-b9f5-6fe5f65bdea4)

## When you need Node.js

The pre-built Web UI is bundled inside the CAO wheel (at `src/cli_agent_orchestrator/web_ui/`), so a regular `uv tool install` ships everything you need. **You do not need Node.js or `npm install` to use the Web UI.**

Node.js 22.22.2 or later is only required if you want to:

- Run the frontend dev server for hot-reload development (Option A below), or
- Rebuild the bundle from source.

Install Node only if one of those applies:

```bash
# macOS (Homebrew)
brew install node

# Ubuntu/Debian
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo bash -
sudo apt-get install -y nodejs

# Amazon Linux 2023 / Fedora
sudo dnf install nodejs22

# Verify
node --version   # 22.22.2 or higher
```

## Starting the Web UI

### Option A: Development mode (hot-reload, two terminals)

```bash
# Terminal 1 — start the backend server
cao-server

# Terminal 2 — start the frontend dev server
cd web/
npm install        # First time only
npm run dev        # Starts on http://localhost:5173
```

Open http://localhost:5173 in your browser.

### Option B: Production mode (single server, no Vite needed)

The built Web UI is bundled into the CAO wheel, so a plain `uv tool install` ships everything you need. Just start the server:

```bash
cao-server
```

Open http://localhost:9889 in your browser.

To rebuild the frontend from source:

```bash
cd web/
npm install && npm run build   # Outputs to src/cli_agent_orchestrator/web_ui/
uv tool install . --reinstall
```

> **Custom host/port:** `cao-server --host 0.0.0.0 --port 9889` exposes the
> server to the network. Review the
> [network configuration and PTY WebSocket guidance](configuration.md#network-network--env-var-only)
> before doing this.

## Remote machine access

If you are running CAO on a remote host (e.g. a dev desktop), forward the ports over SSH:

```bash
# Dev mode (proxy both frontend and backend)
ssh -L 5173:localhost:5173 -L 9889:localhost:9889 your-remote-host

# Production mode (backend serves UI directly)
ssh -L 9889:localhost:9889 your-remote-host
```

Then open the same URLs (localhost:5173 or localhost:9889) in your local browser.

## Features

Manage sessions, spawn agents, browse, install (by name, https:// URL, or from local `.md` files) and author agent profiles (create from templates or from scratch, edit, clone, delete — with server-side validation before every write), create scheduled flows, configure agent directories, and interact with live terminals — all from the browser. Includes live status badges, an inbox for agent-to-agent messaging, output viewer, and provider auto-detection.

### Send a message to an agent

The agent page has a message bar. Press Enter to send or Shift+Enter for a new
line. The message bar and the phone's [live terminal typing bar](#type-in-the-live-terminal-on-a-phone)
share the same unsent draft for the browser session.

A text leaves the field when you send it. From these two fields, only one text
at a time is on its way to an agent. If it takes longer than a second, a line
shows its words as "Still sending". On the herdr-app backend this can take up to
60 seconds after someone typed straight into the terminal. The page waits up to
95 seconds. Without a clear answer, the text comes back with the note that it
may have arrived already: look at the terminal, then tap Send and Send again.
The note stays if that second try fails too.

The quick send on Home and in the agent panel is separate, so a text from there
can be on its way too. The quick replies to a question on the agent's page, such
as y, n or Enter, are separate as well: they don't use your draft, and a text
from the live terminal doesn't wait for one. If it isn't clear whether a quick
reply arrived, the page says so: look at the terminal before you tap again.

A duplicated browser tab starts with a copy of the draft and doesn't know what
the first tab sends, so the same text can go out from both.

### Type in the live terminal on a phone

On a touch screen the live terminal stays above the phone's keyboard and has a
typing bar. Write in its text field as in any other app: the phone corrects and
suggests words, dictation works, and you can tap into a word to fix it. Return
makes a new line; Send types the text into the terminal and presses Enter.
Pasted lines arrive as one text.

| Phone | Phone on its side |
|---|---|
| ![The live terminal on a phone: the agent's last lines, a row of keys and a text field, all above the keyboard](media/web-phone-terminal.png) | ![The same on a phone on its side, with the keys, the text field and Close in one row](media/web-phone-terminal-sideways.png) |

The agent in these pictures is made up, and the keyboard is drawn.

The row above the field has Esc, Ctrl C, Tab, the arrows and Enter. The keys go
to the terminal and never change your draft. They are sent one at a time, in the
order you tapped them. While a text, or an Esc, Ctrl C or Enter, is still being
sent, other keys do nothing and the page says why. Enter, Esc and Ctrl C never
wait behind another key, because that key may have changed what they would
answer: the page asks you to look and tap again. A text does wait for the keys
you tapped before it. Tab or an arrow that had to wait is dropped if the agent's
status changed meanwhile; the page can't see a change that the status doesn't
show. If you close the terminal, switch to another app or lose the connection,
everything that still waits is dropped, also a text behind a key; the text stays
in the field. Without a connection the keys and Send do nothing until you open
the terminal again.

With very little room above the keyboard, the notices scroll, so that a part of
the terminal stays in view. If there is no room for that, Enter, Esc and Ctrl C
are not sent: close the keyboard first.

This order covers the typing bar only. What you type straight into the terminal
goes there at once and can land before or inside a text that is still being
sent. A key can't tell one question from the next while it is on its way: on
herdr-app it can be held for about 3 seconds after someone typed, and then hit a
question that opened in that time.

While CAO sees that the agent waits for an answer, Send is refused, so a message
can't answer a question by accident. Your text stays. Answer with the keys, or
tap the terminal and type there. The notice goes after CAO found no question
twice in a row, about 3 seconds apart, or when you send again. A key that arrived
doesn't remove it.

This guard has limits:

- CAO goes by the agent's status. With herdr or herdr-app that status can be
  late. For Claude Code CAO then also looks at the screen, and refuses only if it
  surely shows a dialog with choices. For other agents, for a dialog it doesn't
  recognize and for a screen it can't read, the status alone decides, so a
  message can still go out. If CAO can't read the screen while it is already
  holding a message from another agent there, it refuses the text too.
- CAO checks once, before it types. On herdr-app, a text that is held can still
  meet a question that opens later.

The agent's window follows the space on your phone. If you close the terminal or
switch to another app with the keyboard open, the agent gets its size without
the keyboard back. If the connection drops, the page says so, and the agent
keeps the small window until you open the terminal again.

With a hardware keyboard, Tab and Shift+Tab stay inside the terminal view and
skip the terminal itself, where they go to the agent. Escape also goes to the
agent; use the Close button to leave.

### Edit agent descriptions

In Home or Agents, use the pencil beside an agent's description to edit it.
Choose Save or press Enter to save; choose Cancel or press Escape to discard
the draft. Save an empty or whitespace-only value to clear the description.
Descriptions persist across reloads. Polling updates and transient read failures
preserve an open draft; deleting the selected session closes its detail panel
when the next poll returns `404`.

The editor normalizes line separators to spaces, removes C0/C1 controls
(including interior tabs), and trims outer whitespace before validating the
64 Unicode code point limit. Overlong edits show an error and keep the draft.
See the [terminal description API contract](api.md#terminal-descriptions) for
creation defaults, clearing, and retry behavior.

### Workflows

The Workflows tab lists the stored workflows. Pick one to validate it, run it,
and follow its runs. New workflow opens the workflow builder, which makes a
YAML workflow step by step: pick an agent profile for each step, fill in the
params the profile declares, and write the prompt. A YAML workflow also gets
Edit and Delete. The CLI and the MCP tools write Python workflows only, so the
builder and the HTTP routes are the only ways to write YAML. See
[CAO Workflows](workflows.md).

A step can also say what it returns. Its Answer format lists the names the step
returns, each with a type: text, whole number, or true or false. A text or
whole-number name can list its allowed values, separated by commas. The builder
writes the list as the step's `output_schema`, with every name required, and
shows an example answer, such as `{"verdict": "pass"}`. CAO asks the agent to
return its answer in this format, through the `workflow_return` tool. The agent's
profile must declare `cao-mcp-server`, which provides that tool.

Every step after the first has Run this step, which is Always or Only if. Pick
Only if, and the builder lists every name the earlier steps return, grouped by
step, such as `check › verdict`. Then pick how to compare it, and the value.
Every name offers is and is not. A whole-number name also offers is more than,
is at least, is less than and is at most. A text name also offers contains and
does not contain, and that match ignores case. A name with allowed values offers
them as a list, and so does a true-or-false name. The builder writes the choice
as the step's `when`,
and the flow preview draws the step's line dashed, with the condition under it,
such as "if check.verdict is pass". Renaming a step or one of its names updates
the conditions that read it. See
[YAML step field: `when`](workflows.md#yaml-step-field-when).

Every step also has Then, which says where the run goes after it. Go to a step
picks a step below this one. End the run stops the run after this step. Decide
makes the step a decision: each case picks a name that this step or an earlier
one returns, a comparison and a value, and the step the run goes to when it
holds. The first
case that holds wins, so the order matters. Add Otherwise to cover every other
answer. A decision needs an Otherwise unless its cases cover every allowed value
of one name, and it always needs one when a case reads a step that can be
skipped. A step with Only if cannot decide. The builder writes Then as the
step's `next`, and the flow preview draws a decision as a diamond with one
branch per case. A new step goes after the last one, which points to it.
Renaming a step updates every `next` that names it. Removing a step points the
steps that went to it at the step it went to. When the removed step was a
decision, they ask for a new target instead. See
[Spec format versions](workflows.md#spec-format-versions).

To clone an existing workflow, pick it under Clone from at the top of New
workflow. Clone from shows only when a YAML workflow is stored, and it lists
the YAML workflows by name. The form fills with the description, inputs and
steps of the one you pick, under a free name such as `nightly-check-copy`, and
saving creates a new workflow, leaving the original unchanged. When the form
already has content, the builder asks before it replaces it.

The YAML beside the form follows the form, and you can also edit it directly,
in New workflow and in Edit. Once you edit the YAML by hand, the form and the
flow preview are paused, and Validate and Save use the YAML as written,
comments included. Discard YAML edits gives the form back. Save always
validates the YAML on the server first, and saves nothing when validation
fails.

A note at the top of the builder says what a YAML workflow can and cannot do. It
runs a list of steps, one at a time. Each step says where the run goes after it:
on to a step below it, into a decision between paths, or to the end of the run.
A step can run only when an earlier step's answer matches a value. It cannot
loop, run steps in
parallel, decide on more than one comparison, or run `assign` and
`send_message` steps.
For those, write a Python workflow. You can still pick and save `assign` and
`send_message`. The step editor marks them "not built yet", the notice after a
save says a run is refused until they are built, and the run routes refuse them.

The builder opens only a YAML workflow it can save back without losing data.
For any other workflow it shows the file's path and the fields that block
editing. An `output_schema` opens as the step's Answer format when it is an
object of up to 32 properties, all required, each a `string`, an `integer` or a
`boolean`, with an optional `enum`. A `when` opens as the step's Run this step
when it is one comparison the grammar accepts. Any other shape blocks editing,
and so do `engine` and the loop fields. Edit that file in a text editor instead. The Workflows tab reads the
workflow files again each time it lists them, so reopen the tab to see the
change, and use Validate to check it.

The step editor warns when a param value starts or ends with a space, such as
"This value starts with a space." It does not trim the value and does not
block saving, because the space can be what you meant.

When you edit a workflow that has runs, the builder says that changes apply to
new runs only. Runs that already started, including runs you resume, keep the
version they started with. Resume reads the copy of the workflow saved with the
run, not the file.

#### Following a run

The Workflows tab opens on its home view. The left column is the workflow
library, and it stays on screen while you work: New workflow, Upgrade all, a
search box (it matches the name and the description), filters (All, Last run
failed, Needs upgrade, YAML and Python), every stored workflow with when it last
ran and how that run ended, and "Approve a plan id". A workflow in an older spec
format carries a Needs upgrade badge. Runs of a workflow that is no longer
stored, or that was run from a file path, are under Other runs at the end of the
list.

Pick a workflow to open it on the right. Its header shows the description, Edit
and Delete for a YAML workflow, and a small flow diagram. The diagram is drawn
from each step's `next`: a step points to the next step, ends the run, or makes
a decision. A decision draws as a diamond with one labelled branch per case, and
a path that ends draws an edge to a "Run ends" marker. A workflow that needs
upgrading shows a disabled Run button with the reason and an Upgrade button; the
Upgrade dialog shows the file before and after and saves the new format. Upgrade
all first shows one confirm step. It lists each file with the keys its upgrade
drops and whether it has comments, which the rewrite does not keep. Nothing is
written until you confirm, and Cancel writes nothing. The results then list each
file, with the keys removed from it. Click the diagram, or press F, to open the
full flow. The Open flow button under the diagram does the same. In the full
flow, What if lets you pick a value for each field a condition reads and shows
which steps would run, and Run history lights up the path one of the last 5 runs
took. For a whole-number field, What if offers a number on each side of each
comparison, such as 1 and 2 for `items > 1`. A step skipped because its
condition is false stays on the lit path, because the run goes on through it to
its `next`. So does a step whose prompt reads the answer of a skipped step: the
engine skips it too. Hover a step for its agent, condition, prompt and params,
or click it to keep that card open. Drag to pan, scroll to zoom, and Fit shows
it all. Below it are the run form (inputs, an optional run id, Run workflow,
Validate and View spec), four numbers from its runs (the last run, the number of
runs, how many completed, and the typical duration), and its last 5 runs. "Show
all" lists the rest. The page reads the newest 500 runs of all workflows. When
there are more, the numbers count only those runs: Runs shows a "+", such as
"120+", and a workflow with no run among them says "No recent runs" instead of
"Never run". Each run row shows the run's state, a
short run id, when the run started, how long it ran and how far it got, such as
"2 of 3" for a run on its second of three steps. Select a run to open its run
page. A run you start from the run form opens its run page too.

The run page fills the window below the tab row. The Workflows button at its top
left goes back to the home view. Next to it are the workflow's name and the run's
state. While the run runs, the state's icon spins and shows how long the run has
been running, and a hint says Live or Reconnecting. A finished run says
"Completed in 1 min 12 s", Failed or Cancelled, and a run that waits at a gate says
Awaiting approval. On the right are Cancel while the run is live or waits at a gate,
Resume for a failed, cancelled or waiting run, and More, with Export
diagnostics, Compare runs and Delete run. Resume goes past a gate only after someone
has [approved it](workflow-scripts-authoring-guide.md#stopping-for-a-person-with-gate),
which this page cannot do. When Resume needs a new approval,
because the workflow changed since its plan was approved, a prompt under the bar
offers Approve & resume. A failed run shows its failure detail there too: the last
step, the failing attempt, the error kind and the terminal.

The left column lists the steps in run order, with how far the run got, such as
"Steps · 2 of 3". The line between them is green below a finished step and blue
below the running one. Each step shows its state, its name, how long it took, and
its agent and provider. A finished step shows the first two lines of its answer.
The running step spins and counts its time, such as "0:48", and shows its attempt,
such as "Attempt 1 of 2", and the names of its params. A step that has not started
says which step it waits for, or, when it has a `when` condition, "Runs only if"
and the condition. A step skipped by its condition says so, with the condition, and
a completed run counts it in "Steps · 3 of 3". A step skipped because its prompt uses
the answer of a skipped step says that instead. A failed step shows its error kind
and the first line of its error. If your system asks for reduced motion, the icons stay still,
and the text still says what each step is doing. Once the run has ended or waits at a
gate, a last node, Result, shows the run's result, its report files and the run
comparison. For a run that waits, it says "State: awaiting_approval".
Under the steps are when the run started, how long it ran, its run id and its
tier.

The console on the right shows the selected step. While the run is live, "Follow
the running step" is on: the console shows the running step and moves to the next
one when it starts. Selecting another step turns Follow off, and turning it on
again goes back to the running step. A run that has ended opens on the step that
failed, or else on its last step with an answer. The console has four tabs, and
Copy copies the text of the tab you are on:

- **Terminal** shows the step's terminal as plain text. While the step runs, the
  tab shows "Live", refreshes once a second and says how many seconds ago it last
  updated. It pauses while the browser tab is hidden. It is a read-only capture of
  the screen, marked "Watch only", so it cannot type into the agent's terminal or
  resize it. The view stays at the newest output and says "Following the output".
  When you scroll up to read, it stays where you are and offers "Jump to latest".
  After the step ends, the tab shows the step's saved transcript instead. CAO saves
  the transcript when the terminal closes, and deletes it with the terminal's other
  files after 14 days (`RETENTION_DAYS`). A step that timed out or crashed keeps its
  terminal open, so until that terminal ends, the tab shows its screen as "Terminal
  still open". When there is no transcript and no open terminal, the tab says "No
  transcript was saved for this step."
- **Output** shows the step's answer: its structured output, pretty-printed, when
  the step has one, and otherwise the agent's final answer. A badge says when the
  answer was truncated or had secrets redacted. A running step shows "Still
  running". A step that finished with neither, such as a step of a run from an older
  CAO version, shows "No answer was recorded".
- **Params** shows the step's params with its agent, provider and call type. They
  come from the current workflow file, so a file edited after the run started shows
  its new values, and the tab says so.
- **Events** lists the step's events with plain labels.

A running step opens on its Terminal tab, and a finished step on its Output tab.
The Result node shows the last answer the same way: the output of the last step
that has one, with that step's name, so a run that halted before its last step
still shows what its steps said.

The row under the console shows the run's three newest events. "All N events"
opens the full timeline in a panel on the right, and selecting one of the three
events opens it on that event. The timeline lists the run's events in order. Each
row shows the local time, the step and a plain label, such as "Attempt 2 failed
(timeout)" or "Step completed in 29 s". Only an event that records an outcome has
an outcome badge. While the run is live, the selection follows the newest event
until you select one. Latest jumps back to the newest event and follows again. The
pane under the timeline shows the selected event's step through the same live view
and transcript, and says so when an event belongs to the run rather than to a step.
When the journal declared events missing, the row under the console says how many
gaps there are, and the timeline marks each one.

## Related

- [web/README.md](../web/README.md) — frontend architecture and component details
- [docs/configuration.md](configuration.md) — agent directory configuration
- [docs/control-planes.md](control-planes.md) — where the Web UI fits alongside `cao session` and `cao-ops-mcp`
- [docs/kiro-crew.md](kiro-crew.md) — the CAO Shelf, a session page inside the Kiro Crew dashboard
