# Claude Code Provider

## Overview

The Claude Code provider enables CLI Agent Orchestrator (CAO) to work with **Claude Code** (Anthropic's CLI) through your Anthropic API key or Claude subscription, allowing you to orchestrate multiple Claude-based agents.

## Quick Start

### Prerequisites

1. **Anthropic API Key** or **Claude Subscription**: Authentication for Claude Code
2. **Claude Code CLI**: Install the CLI tool
3. **tmux**: Required for terminal management

```bash
# Install Claude Code CLI
npm install -g @anthropic-ai/claude-code

# Authenticate
claude setup-token
```

### Using Claude Code Provider with CAO

```bash
# Start the CAO server
cao-server

# Launch a Claude Code-backed session
cao launch --agents developer --provider claude_code
```

Via HTTP API:

```bash
curl -X POST "http://localhost:9889/sessions?provider=claude_code&agent_profile=developer"
```

## Features

### Local inbox socket

Before enabling a local socket, `ClaudeCodeProvider` runs `claude --version` in the launch pane.
If it cannot confirm Claude Code 2.1.224 or later, CAO falls back to terminal paste.
With a supported version and a private socket path, CAO passes `--messaging-socket-path`
and `"crossSessionInbound": "accept"` at launch. The first `assign` or `handoff`
can start a new session's first turn. A later `send_message` leaves any unsent
draft in the composer. Manual input and dialog answers still use the terminal.

After a `cao-server` restart, CAO reattaches to the existing `<terminal_id>.sock`
if its private directory remains reachable. Other processes with the same
UID can send messages. A repository's `.claude/settings.json` can override the
setting with `"crossSessionInbound": "hold"` and delay delivery. Claude Code
2.1.358 can suppress identical messages sent milliseconds apart even with distinct
message IDs. See [inbox delivery](inbox-delivery.md#overview) for fallback rules.

### Status Detection

The Claude Code provider detects terminal states by analyzing output patterns:

- **IDLE**: Terminal shows `>` or `❯` prompt, ready for input
- **PROCESSING**: Spinner characters visible (`✶`, `✢`, `✽`, `✻`, `·`, `✳`) with ellipsis and status text
- **WAITING_USER_ANSWER**: Claude showing numbered selection options with `❯` cursor. CAO recognises the dialog by its footer, a line of hints joined by `·`:
  - `↑/↓ to navigate`, or `Enter to confirm ·`. The `enter to confirm ·` hint is also matched at the start of a line in any letter case (2.1.351 draws it in lower case).
  - A permission footer in which `tab to amend` and `esc to cancel` are each a whole segment, in either order and any letter case. 2.1.310 draws `Esc to cancel · Tab to amend`; 2.1.349 to 2.1.352 draw `tab to amend · ctrl+x r to report unwanted prompt · esc to cancel`.
  - Prose that mentions these words in a sentence is not matched. A line that is exactly a footer, for example one quoted in a code block in the agent's answer, still is, unless the idle prompt box is on screen below it.
  - A footer a narrow pane wrapped or cut (`... report unwanted pr…`, or `esc to cancel` alone on the last row) is recognised **by screen detection only** (the default; `CAO_PYTE_STATUS=false` does not have this rule). It needs numbered choices with a cursor, no prompt box, and a whole `·`-separated segment `esc to cancel` or `tab to amend` in the last row, or in the last two rows read together when the wrap left the last row without a `·`. A footer split inside one of those hints by a character-level wrap (`esc to canc` / `el`) is not recognised.
  - A dialog with numbered choices and a cursor whose footer is none of the above is still read as waiting when its last row has `esc to cancel` or `tab to amend` as a whole `·`-separated segment, under the conditions of the wrapped-or-cut rule just above (it applies to any such footer, not only a wrapped one). Without such a segment it is not reported as waiting. The server log then has one warning per footer saying `unrecognised footer` (screen detection only, 120 characters of each, and at most 32 warned footers per terminal); send that footer text in an issue.
- **COMPLETED**: Response marker `⏺` present + idle prompt visible
- **ERROR**: No recognizable output state

Status detection checks patterns in priority order: PROCESSING → WAITING_USER_ANSWER → COMPLETED → IDLE → ERROR.

#### Answering a dialog from AG-UI

Enter selects the row under the cursor. The **legacy footers** are the four footers CAO recognised before #1783: `↑/↓ to navigate` (AskUserQuestion), `Enter to confirm ·`, `Esc to cancel · Tab to amend` (2.1.310), and `Enter to select · <keys> to navigate` (the multi-question AskUserQuestion page), in that exact case. An approve on a `claude-code:permission_request` dialog with a legacy footer (AskUserQuestion is one) is a bare Enter, as it was before #1783. Every other Claude Code approve sends Enter only on a verified row; everything else is deny only. The exception is the "Review your answers" page of a multi-question AskUserQuestion: it is `claude-code:unknown_prompt`, its approve is a bare Enter, as it was before #1783, and that Enter submits the answers. The plan, trust, bypass and model-upgrade dialogs keep their own reasons whatever their footer: a plan dialog with a legacy footer is still walked to its row, the trust prompt no longer gets a bare Enter, the bypass-mode warning is deny only and the model-upgrade prompt has no action. The rows that can be approved: the plan's "Yes, manually approve edits", the trust prompt's "Yes, I trust this folder" or "Yes, I trust this repository", and a numbered row that is exactly "Yes" in a permission dialog. Each is checked on a live screen, in two reads 0.2 seconds apart, before the one Enter; with no screen to read (`CAO_PYTE_STATUS=false`) none is offered.

- **Plan approval** (`claude-code:plan_approval`): found by its question row or by its option rows ("Yes, and use auto mode", "Yes, manually approve edits"), so a reworded question does not matter. Approve walks the cursor to "Yes, manually approve edits", waits 0.2 seconds, and presses Enter only if the cursor is on that row in two reads 0.2 seconds apart. The first row, "Yes, and use auto mode", is never chosen, so approving a plan does not switch the session to auto mode. If the cursor is not on the row after the walk (a person moved it, or the redraw took more than about 1.2 seconds), no Enter is sent and the card stays open; a later approve or deny starts again from the screen as it is then. If the dialog has no such row (another Claude Code version), or it is the last row, the card offers deny only.
- **Write, Edit and Bash permission dialogs** (`claude-code:permission_request`): approve is one Enter, only while the cursor is on a numbered row that is exactly "Yes", unless the footer is a legacy footer (see Known limit below). "Yes, and don't ask again", "Yes, allow all edits during this session" and "Yes, and use auto mode" are never approved this way.
- **Workspace trust** (`claude-code:trust_prompt`): approve only while the cursor is seen on "Yes, I trust this folder" (or "Yes, I trust this repository", which Claude Code 2.1.354 shows in a git worktree). With the cursor on "No, exit" or no cursor row in view, there is only deny.
- **Bypass-mode warning** (`claude-code:bypass_prompt`): deny only. CAO answers this dialog at startup. Deny sends Escape, the dialog's own "esc to cancel"; it was not checked on a live run whether Claude Code then exits.
- **Model upgrade** (`claude-code:model_upgrade_prompt`): no action. CAO declines it at startup by typing `2`, because Escape left it standing in a live run, so a deny would do nothing.

**Known limit:** a permission dialog with a legacy footer keeps the bare Enter: on a recorded permission dialog that is "Yes", on AskUserQuestion it is the first answer. This includes the raw path, where a legacy footer followed by blank rows used to be missed: with `CAO_PYTE_STATUS=false`, such a screen is now read as waiting and gets that same bare Enter.

**Desktop notifications do not disturb the check.** While a dialog waits, Claude Code sends a desktop notification, inside tmux as `ESC P tmux; ESC ESC ] 9 ; ... BEL ESC \`. tmux draws nothing for it. CAO's rendered screen used to draw the contents as text over the row under the cursor, the `1. Yes` row, so an approve that came a few seconds after the dialog was refused with "the cursor is not on a 'Yes' option" (#2072). The screen now consumes every string control (`ESC P`, `ESC X`, `ESC ^`, `ESC _`) up to its `ESC \` and draws nothing, also when a chunk ends inside one. **Known limit:** With `CAO_PYTE_STATUS=false` there is no rendered screen, so CAO offers no approve that needs this check.

See [AG-UI approval](agui.md#agenthandoffwithapproval) for the options of every reason.

### Message Extraction

The provider extracts the last assistant response by finding the `⏺` response marker:

1. Find all `⏺` markers in the output
2. Take the last one (final response)
3. Extract text until the next `>` prompt or separator line (`────────`)
4. Strip ANSI codes from the result

### Permission Bypass

By default, CAO launches Claude Code with `--dangerously-skip-permissions` to bypass:
- **Workspace trust dialog**: The "Yes, I trust this folder" prompt that appears for new directories. In a git worktree, Claude Code 2.1.354 shows "Yes, I trust this repository" instead, and CAO answers it the same way
- **Tool permission prompts**: Approval dialogs for file edits, command execution, etc.

This is safe because CAO already confirms workspace trust during `cao launch` ("Do you trust all the actions in this folder?") or via `--yolo` flag. Without this flag, worker agents spawned via handoff/assign would block on the trust dialog with no way to accept it interactively.

Profiles can opt into a stricter behavior by setting the `permissionMode` field, which causes the provider to pass `--permission-mode <value>` instead of `--dangerously-skip-permissions`. See [Permission Mode Override](#permission-mode-override) below. `permissionMode` takes priority over `--yolo`; when set, the provider always uses `--permission-mode <value>` regardless of yolo. When running as root/sudo, `--dangerously-skip-permissions` is omitted only for a launch whose tools include `*` (yolo), because Claude Code rejects it under root. A root launch with restricted tools still carries the flag.

A fallback `_handle_trust_prompt()` method also monitors for the trust dialog and sends Enter to accept it, in case the flag doesn't cover all scenarios.

**Your `~/.claude/settings.json`.** Claude Code shows a "Bypass Permissions mode" warning unless `skipDangerousModePermissionPrompt: true` is in that file. What CAO does with the file:

- **Which launches can make CAO write it.** Those that carry `--dangerously-skip-permissions`. That is every launch except two: a profile with a `permissionMode` (it passes `--permission-mode <mode>` instead), and a root launch whose tools include `*` (the flag is left off). A root launch with restricted tools still carries the flag.
- **What CAO writes.** For such a launch, when the key is missing and the file is usable (absent, or a JSON object CAO can read and write), CAO adds `skipDangerousModePermissionPrompt: true` and nothing else. It does not write over an existing value, `false` included, and logs no warning when the key is already there. It keeps the file's mode and writes UTF-8, with non-ASCII values as they are (a value holding a lone surrogate escape is the exception: the file is then written with `\u` escapes). Every write re-indents the whole file with two spaces, and a new file gets mode 0600.
- **What CAO never writes.** It never writes a file it can't read, parse or use as a JSON object. That covers a syntax error, `NaN` or `Infinity` as a value, a list instead of an object, and no read permission. For each of these, Claude Code shows its own Settings Error (see below). It never writes a file whose key is missing and that holds a number too large to write back, such as `1e400` (Python reads it as infinity, and JSON cannot hold infinity) or an integer of more than 4300 digits (Python refuses to convert it). Claude Code reads these numbers fine, so it shows no Settings Error for them. That was checked with Claude Code 2.1.353 in print mode (`claude -p`), where a file holding `1e400` or an integer of 5000 digits loaded with no settings error while `NaN` and a syntax error each printed one; the interactive startup was not run, so treat the same result there as expected, not confirmed. It never writes a read-only file whose key is missing, meaning one with no write bit in its mode (whoever runs CAO, root included) or one the user running CAO can't write. In every case CAO logs one warning, without the file's contents, and the launch goes on. A settings file that is a symlink, as with managed dotfiles, is followed: it stays a symlink and its target is updated, so a dotfiles repository that holds the target will show the change. A target CAO can't write is left alone with a warning.
- **What accepting the dialog causes.** CAO answers Claude Code's bypass dialog at startup, like the trust dialog, and Claude Code then writes `true` into the file itself. That happens when the key is `false` (a launch with the flag), and when the key is missing under `--permission-mode bypassPermissions`. It also happens when the key is missing and CAO skipped its write because the file holds a number it can't write back (such as `1e400`, or an integer of more than 4300 digits). In every case the file ends with `true`, but CAO did not write it. For a file CAO left alone because it is unusable, Claude Code shows its own "Settings Error" dialog (Fix with Claude, Exit, Continue without these settings). CAO does not answer that one: the terminal waits until a person does. The large-number files (`1e400`, or an integer of more than 4300 digits) are the exception: Claude Code 2.1.353 read them without a settings error in print mode (see above), so CAO expects no Settings Error and answers the bypass dialog. If a Claude Code version does show one, the terminal waits there until a person answers it.
- **When CAO answers the bypass dialog.** Only when the launch asked for bypass mode (`--dangerously-skip-permissions`, or `--permission-mode bypassPermissions`) and the dialog is on the visible screen, with its "WARNING" title and a choice cursor on the list. The same words in scrollback, in a file preview or in a shell banner are left alone. If the words are on the screen in a shape CAO doesn't recognise on two checks in a row, CAO logs one warning for that launch, types nothing, and the launch waits at the dialog until a person answers it or `provider_init_timeout` ends the wait.
- **The key stays after CAO stops,** so it also silences the warning for your own `claude --dangerously-skip-permissions` runs. To remove it, delete the key from the file yourself.

## Configuration

### Agent Profile Integration

When launched with an agent profile (e.g., `--agents code_supervisor`), CAO:

1. Loads the profile from the agent store
2. Extracts the system prompt from the Markdown content
3. Passes it via `--append-system-prompt` (newlines escaped to `\n` for tmux compatibility)
4. Injects MCP servers via `--mcp-config` JSON if the profile defines `mcpServers`.
   When CAO has a non-blank `CAO_AUTH_LOCAL_TOKEN` (local-token or IdP mode),
   an entry whose program is one of CAO's MCP servers
   (`cao-mcp-server` or `cao-ops-mcp-server`, also inside the `/bin/sh`
   working-directory wrapper CAO puts around agent-plugin servers) also gets
   `CAO_AUTH_LOCAL_TOKEN: "${CAO_AUTH_LOCAL_TOKEN:-}"` in its `env`. Claude Code
   expands the placeholder from its own environment when it starts the server
   (checked with Claude Code 2.1.351), so the token value is never written into
   the config file.

### Launch Command

The provider builds the command via `_build_claude_command()`:

```
claude --dangerously-skip-permissions [--append-system-prompt "..."] [--mcp-config "..."]
claude --permission-mode auto [--append-system-prompt "..."] [--mcp-config "..."]
```

### Permission Mode Override

The `permissionMode` field on an agent profile lets you replace the default `--dangerously-skip-permissions` bypass with a stricter Claude Code permission tier.

Allowed values: `default`, `acceptEdits`, `plan`, `auto`, `bypassPermissions`. See the [Claude Code permission modes reference](https://code.claude.com/docs/en/permission-modes) for what each tier does.

When set, the provider passes `--permission-mode <value>` instead of `--dangerously-skip-permissions`. `permissionMode` takes priority over `--yolo`; the provider always uses `--permission-mode <value>` when the field is set, even in yolo mode.

Example — a reviewer that runs under the `auto` permission classifier instead of unconditional bypass:

```markdown
---
name: reviewer
description: Code Reviewer
provider: claude_code
role: reviewer
permissionMode: auto
---

You review code for quality and correctness.
```

### Tool Restrictions

CAO turns an agent's `allowedTools` into `--disallowedTools` flags. The full mapping is in [Tool Restrictions](tool-restrictions.md#how-tool-restrictions-are-enforced-implementation-detail).

Claude Code also has its own tools for messaging other agents, starting subagent workflows, scheduling prompts for later and switching into git worktrees: `SendMessage`, `ListAgents`, `SendFile`, `FetchInboxMessage`, `Workflow`, `CronCreate`, `CronDelete`, `CronList`, `ScheduleWakeup`, `RemoteTrigger`, `EnterWorktree`, `ExitWorktree`, `TeamCreate` and `TeamDelete`. None of them goes through CAO. So CAO removes all of them from every Claude Code agent whose grant is not `"*"`, the `developer` default included.

The reason is practical. A Claude Code helper once answered with Claude Code's own `SendMessage` instead of CAO's `send_message`. The answer went nowhere, and its supervisor waited for nothing. CAO's own MCP tools, `send_message` among them, are not affected. See [Claude Code built-ins CAO always removes](tool-restrictions.md#claude-code-built-ins-cao-always-removes).

## Eager Inbox Delivery

Set `CAO_EAGER_INBOX_DELIVERY=true` before starting `cao-server` to deliver queued
messages while Claude Code is `PROCESSING`. When the [local inbox socket](#local-inbox-socket)
is active, CAO uses it instead of terminal paste, leaving drafts untouched.
Otherwise, Claude Code's Ink TUI buffers pasted input during the turn.

Eager delivery holds a message while another caller waits for the receiver's answer.
During `WAITING_USER_ANSWER`, CAO holds messages until the dialog closes because
Claude Code's Ink Select widget would treat a paste as the answer (issue #896).
The herdr backends can report a pane with an open dialog as idle or done, so CAO
also checks the pane for a dialog before each delivery on those backends.

See [Enabling eager delivery](inbox-delivery.md#enabling) for the settings and provider requirements.

## Native Agent Routing

When a CAO profile specifies a `native_agent` field, the provider passes `--agent <name>` directly to Claude Code's native agent store (`~/.claude/agents/`). This is a thin-wrapper mode where Claude Code handles all configuration (MCP servers, hooks, tools, model).

If no CAO profile is found for the given agent name, the provider also falls back to `--agent <name>`, assuming it exists in the native store.

```markdown
---
name: my-wrapper
description: Thin wrapper for a native Claude Code agent
provider: claude_code
native_agent: my-native-agent
---
```

## How CAO knows Claude Code has started

CAO types the `claude` command into the new pane, answers the startup dialogs it knows
(bypass permissions, workspace trust, the Bedrock model-upgrade nudge), and then waits
for the agent to be ready. Each wait is capped by `provider_init_timeout` (60 seconds by
default).

- **A fresh start** is ready once the `Claude Code v…` banner is on screen.
- **A resumed conversation** (`cao launch --resume-session-id`) is ready once the empty
  input box is on screen. Claude Code shows a resumed conversation full-screen, with no
  scrollback, so after a long conversation the banner is no longer on screen. Before
  this was recognised, every resumed launch waited the full `provider_init_timeout`
  first.
- **A supervisor that is already working when the wait runs out** still counts as
  started if its status is processing **and** there is evidence that real work began:
  CAO saw it ready earlier in this start and you have typed into it since, or it has
  already made a CAO call that the server recorded (an `assign`, a `handoff` or a
  `create_ephemeral_agent`). Claude Code must also still be running in the pane, rather
  than the pane being back at its shell. CAO logs a warning and finishes the launch. The
  deadline is not extended. Without that evidence the launch fails as before.

If a launch does fail, the agents it already started are kept. See
[When a launch fails while it starts](terminal-lifecycle.md#when-a-launch-fails-while-it-starts).

### After Claude Code exits

When Claude Code has exited and its pane is back at the shell, CAO refuses messages and keys
for that terminal instead of typing them into the shell. `POST /terminals/{id}/input` and the
key routes answer 409, and a queued inbox message becomes `failed`. Start `claude` again in
the same pane and the terminal takes messages again.

CAO sees the exit by the name of the pane's foreground process. It reads the name of the
shell before the launch, and once more when Claude Code is ready. It records the shell's name
only if the two names differ. If they are the same, or one cannot be read, the terminal has no
such check and CAO types messages as before.

If your `claude` is a wrapper script, start the real program with `exec` as its last line
(`exec /path/to/claude "$@"`). Without `exec`, the pane can show `bash` while Claude Code runs:

- At the first launch, the terminal then gets no check.
- If CAO started `claude` directly and you later start it again in the same pane through such
  a script, CAO takes it for the shell and refuses messages while Claude Code runs.

## Implementation Notes

- **Prompt patterns**: `IDLE_PROMPT_PATTERN` matches both old `>` and new `❯` prompt styles, including non-breaking space (`\xa0`)
- **ANSI handling**: All pattern matching strips ANSI codes first via `ANSI_CODE_PATTERN`
- **Processing detection**: `PROCESSING_PATTERN` matches both old format (`✽ Cooking… (esc to interrupt)`) and new Claude Code 2.x format (`✽ Cooking… (6s · ↓ 174 tokens · thinking)`)
- **Trust prompt exclusion**: `TRUST_PROMPT_PATTERN` ("Yes, I trust this folder" or "Yes, I trust this repository") is excluded from `WAITING_USER_ANSWER` detection to avoid false positives during initialization
- **Shell escaping**: Uses `shlex.join()` for safe command construction with multiline prompts
- **Exit command**: `/exit` via `POST /terminals/{terminal_id}/exit`

### Status Values

- `TerminalStatus.IDLE`: Ready for input
- `TerminalStatus.PROCESSING`: Working on task
- `TerminalStatus.WAITING_USER_ANSWER`: Waiting for user input
- `TerminalStatus.COMPLETED`: Task finished
- `TerminalStatus.ERROR`: Error occurred

## End-to-End Testing

The E2E test suite validates handoff, assign, and send_message flows for Claude Code.

### Running Claude Code E2E Tests

```bash
# Start CAO server
uv run cao-server

# Run all Claude Code E2E tests
uv run pytest -m e2e test/e2e/ -v -k claude_code

# Run specific test types
uv run pytest -m e2e test/e2e/test_handoff.py -v -k claude_code
uv run pytest -m e2e test/e2e/test_assign.py -v -k claude_code
uv run pytest -m e2e test/e2e/test_send_message.py -v -k claude_code
uv run pytest -m e2e test/e2e/test_supervisor_orchestration.py -v -k ClaudeCode -o "addopts="
```

## Troubleshooting

### Common Issues

1. **Trust Dialog Blocking**:
   - Claude Code should launch with `--dangerously-skip-permissions` automatically
   - If the trust dialog still appears, check that the provider code includes the flag

2. **Processing Detection Failure**:
   - Verify Claude Code CLI version (`claude --version`)
   - Newer versions may use different spinner formats — check `PROCESSING_PATTERN`

3. **Authentication Issues**:
   ```bash
   claude setup-token
   # Or set ANTHROPIC_API_KEY environment variable
   ```

4. **Status Stuck on ERROR**:
   - Attach to tmux session and check terminal output
   - Verify Claude Code starts correctly in a regular terminal first

5. **An agent's answer never arrives, and its pane shows `Not sent — no agent named '<id>' is reachable`**:
   - The agent used Claude Code's own `SendMessage`, not CAO's `send_message`
   - CAO builds with the [always-removed list](tool-restrictions.md#claude-code-built-ins-cao-always-removes) cut that tool at launch; relaunch the agent on such a build

### Agent-plugin MCP working directory

Its MCP config format has no working-directory key (checked against the vendor's own MCP documentation, 2026-09-16), so CAO carries an agent plugin's declared `cwd` by launching the server through `/bin/sh -c 'cd -- "$1" && shift && exec "$@"'`. `exec` replaces the shell, the environment passes through, and argument boundaries survive because each argument stays a separate argv element. On a host with no `/bin/sh` such a server is skipped with `mcp.cwd_unsupported` rather than started in the wrong directory.
See [Agent Plugins](agent-plugins.md) for the full per-provider table.
