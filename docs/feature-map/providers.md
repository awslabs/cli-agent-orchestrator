# providers

A provider is the code that drives one coding CLI in a terminal. It turns the CLI's
screen into a CAO status, and every handoff, assign and inbox delivery depends on that
status being right. Most provider bugs look like "the agent is stuck" or "the answer
never came", so this file is mostly about which signals to trust.

Code citations in this entry were checked against commit `5a417bb55c4c32a1c7cc0255d20d274252603283`,
except the `providers/claude_code.py` line numbers in the `claude_code` entries, which were checked
against the change that last edited them (pull request #1822), the
`opencode_cli` startup facts, which were checked against commit `c864393fa465da00f31bd4b2c9d77874b8714907`,
and the `vibe` entries, which were checked against commit
`7bd7e684e1766916e21403cea4794bdc1d20d348` and Mistral Vibe 3.2.0, except the
session-store retention facts, which were checked against commits
`b43039570884627cfa0aedae5a2eb2480cbfda14` (the retention sweep) and
`5ef8121a8cf0640c7e8969c29945c21326fda41a` (a store with an unreadable
subdirectory is kept), the dispatch-status, `mode=full` and `mode=last` facts,
which were checked against commit `c3e0a7ece847e46e948aa577f8c950b0cfa96b61`, and the
`mode=screen` facts, which were checked against the change that added them (pull
request #2048).
The failed-turn entries under `omp` and `vibe` were checked against the change that
added them (pull request #2171).

## What exists

Memory injection uses a provider's runtime start prompt on interactive v2
launches, including sessions with a context manager; v1 preserves curator
selection for the first CAO-delivered task. On a v2 launch, provider plugins
remove existing CAO-managed project-file blocks even if legacy writes are opted
in; tracked files can appear changed in `git status`.

- **`ProviderType`** (`models/provider.py:4-22`): 14 real providers and `mock_cli`.
  Each has one class under `src/cli_agent_orchestrator/providers/`.
- **Statuses** a provider reports: `IDLE`, `PROCESSING`, `COMPLETED`,
  `WAITING_USER_ANSWER`, `ERROR`. A detector can also return `UNKNOWN`, which means "no
  signal" and never replaces a known status (`services/status_monitor.py:515-519`).

| Provider | Binary | Doc |
|---|---|---|
| `claude_code` | `claude` | [claude-code.md](../claude-code.md) |
| `codex` | `codex` | [codex-cli.md](../codex-cli.md) |
| `kiro_cli` | `kiro-cli` | [kiro-cli.md](../kiro-cli.md) |
| `kimi_cli` | `kimi` | [kimi-cli.md](../kimi-cli.md) |
| `qwen_cli` | `qwen` | [qwen-cli.md](../qwen-cli.md) |
| `copilot_cli` | `copilot` | [copilot-cli.md](../copilot-cli.md) |
| `opencode_cli` | `opencode` | [opencode-cli.md](../opencode-cli.md) |
| `hermes` | `hermes` | [hermes.md](../hermes.md) |
| `cursor_cli` | `agent` | [cursor-cli.md](../cursor-cli.md) |
| `antigravity_cli` | `agy` | [antigravity-cli.md](../antigravity-cli.md) |
| `omp` | `omp` | [omp-cli.md](../omp-cli.md) |
| `grok_cli` | `grok` | [grok-cli.md](../grok-cli.md) |
| `mcode` | `mcode` | [minimax-code.md](../minimax-code.md) |
| `vibe` | `vibe` | [vibe-cli.md](../vibe-cli.md) |
| `mock_cli` | `mock_cli` (test fixture) | [mock-cli-provider.md](../mock-cli-provider.md) |

Binary names come from `GET /agents/providers` (`api/main.py:4192-4218`).

Claude Code supports per-profile and server-default cache lifetime and
compaction settings. Codex supports a compaction threshold. With neither a
profile override nor a CAO default, the provider uses its own settings.
[Profile and provider support](../agent-profile.md#cache-lifetime-and-compaction).
An agent can set them up with `cao setup show lower-cost`
([guide](../setup/lower-cost.md)).

## How a user reaches it

- `cao launch --agents <profile> --provider <name>`. Without `--provider`, the profile's
  `provider:` decides.
- `cao install <profile> --provider <name>` writes the CLI's own agent file where the
  CLI needs one (Kiro, for example).
- Supervisors pick a worker's provider through its profile's `provider:` field;
  `handoff` and `assign` have no `provider` argument (`mcp_server/server.py:340-378`,
  `665-697`).

## How to drive it

Which provider CLIs can the server see?

```bash
curl -s http://localhost:9889/agents/providers | python3 -m json.tool
```
```json
[
    {"name": "kiro_cli", "binary": "kiro-cli", "installed": false},
    {"name": "claude_code", "binary": "claude", "installed": false},
    …
]
```

**With no credentials, use `mock_cli`.** Its binary ships only in the repo's test
fixtures, so you need a checkout:

```bash
export PATH="$PWD/test/providers/fixtures/bin:$PATH"   # in the repo root, before cao-server
cao-server &
cao launch --agents developer --provider mock_cli --headless "hello map"
```
```
Session created: cao-<id>
Terminal created: developer-<suffix>
hello map
```

```bash
cao session status cao-<id> --json
```
```json
{
  "session": "cao-<id>",
  "conductor": {
    "id": "<terminal-id>",
    "agent_profile": "developer",
    "provider": "mock_cli",
    "model": null,
    "model_honored": false,
    "status": "completed",
    "last_output": "hello map"
  }
}
```

What the provider read from the screen:

```bash
curl -s "http://localhost:9889/terminals/<terminal-id>/output?mode=last"
```
```json
{"output": "hello map", "mode": "last"}
```

`mode=full` returns the raw pane text (`> MOCK: hello map` then the `❯` prompt).
`mode=screen` returns the backend's rendered current screen as plain text (no ANSI
escapes, trailing blank lines stripped). It reads the visible viewport directly from
the backend, not the StatusMonitor buffer. On tmux this is the exact visible pane;
on herdr CLI it is the 50 most recent rendered lines; on herdr app it is
`terminal.read` with `lines=0` (screen only). On both herdr backends a screen that
could not be read answers HTTP 500 (`TerminalBackend.get_screen`), not an empty
`output`. On tmux a window whose active pane is not the one it is read in (a person
split it and selected the new pane) answers 500 as well (`TmuxBackend.get_screen`,
`input_pane=True`): a screen of one pane must not validate input typed into another. On tmux a missing session or window is 404 as for `mode=full`, but a
`capture-pane` that fails without libtmux raising still reads as `""`
(`clients/tmux.py` `get_history`).
`GET /terminals/<terminal-id>` re-detects the status; `GET /sessions/cao-<id>/terminals`
lists every terminal with `provider`, `status` and `identity_verified`.

For a real provider, run the same three steps with `--provider <name>`, using any
provider that shows `installed: true` above. Mock-free provider tests are gated: `CAO_RUN_LIVE_PROVIDER_TESTS=1` with the
`live_provider` marker, or `pytest -m e2e` (see each provider doc's end-to-end section).
Unit tests replay captured screens in `test/providers/fixtures/*_output.txt`.

Run `pytest -q test/utils/test_text.py` to check raw terminal normalization.
Cursor positioning at column one starts a new logical line for prompt detection,
including when the terminal omits the column (for example, `ESC [ H`).

## What usually lies (all providers)

- **`installed: true` only means a binary with that name is on the server's `PATH`.**
  It says nothing about login, version or whether the CLI starts
  (`api/main.py:4214-4217`). `cursor_cli` looks for a binary called `agent`, so any
  `agent` on `PATH` counts (`api/main.py:4208`). `mock_cli` is not listed at all.
- **`GET /sessions/{name}/terminals` shows the last status the monitor applied.** It
  doesn't re-detect, so a terminal nothing polls can still say `processing` after it went
  idle ([api.md](../api.md), line 226). `GET /terminals/{id}` re-detects.
- **`mode=full` is not the whole history.** It's the rolling buffer, 32 KB by default
  ([api.md](../api.md), lines 276-280). The full log of a live terminal is
  `logs/terminal/<terminal-id>.log` in the CAO home. After the terminal is deleted, its
  saved screen is `logs/terminal/<terminal-id>.scrollback`
  (`services/terminal_service.py:6931-6932`).
- **`mode=screen` is not history either.** It is the visible viewport at the instant of
  the request, as rendered plain text. For a TUI with a differential renderer (Claude
  Code), this is the whole screen; `mode=full` holds the last `state_buffer_max` bytes
  of the raw stream, which for such a TUI can be cursor moves plus only the cells that
  changed, without the frame that drew the rest of the screen.
- **The inbox delivers one pending message per idle cycle.** Several corrections sent
  to a busy worker are acted on one by one, each after a full turn, and a "stop" lands
  only after the worker has acted. Send one consolidated message
  (`services/inbox_service.py:244-248`).
- **`mock_cli` is not on `PATH` in an installed CAO.** `cao launch --provider mock_cli`
  fails outside a repo checkout until you add `test/providers/fixtures/bin`
  ([mock-cli-provider.md](../mock-cli-provider.md#design)). It also writes no MCP
  config, so it can't test MCP delivery. The opening list in mock-cli-provider.md names 9
  providers; there are 14.

## claude_code

- **An answer that never arrives: look for `Not sent — no agent named '<id>' is
  reachable` in the pane.** The agent replied with Claude Code's own `SendMessage`, not
  CAO's `send_message`, and the reply went nowhere. CAO now removes `SendMessage` and 13
  other Claude Code coordination tools from every agent whose grant is not `"*"`
  (`utils/tool_mapping.py:170-186`;
  [tool-restrictions.md](../tool-restrictions.md#claude-code-built-ins-cao-always-removes)).
  An agent with `"*"`, or one running on a CAO older than that change, still has it. Read
  the pane with `GET /terminals/<terminal-id>/output?mode=full`.
- **A 409 "bare shell" means that Claude Code has exited, but not always.** CAO refuses input
  when the pane's foreground process has the shell's name again. A `claude` started again by
  hand through a bash script without `exec` shows that name too, and is refused while it runs.
  If the first launch used such a script, the terminal has no check, and input after an exit
  still goes into the shell ([claude-code.md](../claude-code.md#after-claude-code-exits)).
- **Ephemeral Claude Code helpers are cut down further.** `Agent`, `Task`, `Monitor`,
  `Skill`, `AskUserQuestion`, `EnterPlanMode` and `ExitPlanMode` are removed whatever the
  grant (`utils/tool_mapping.py:208-218`). A helper that "can't use skills" is expected:
  CAO skills stay reachable through the `load_skill` MCP tool.
- **Unknown `--disallowedTools` names are not a reliable deny.** The code records
  `TeamCreate` and `TeamDelete` being ignored by Claude Code 2.1.318
  (`utils/tool_mapping.py:165-167`); verify the effective deny list on your build.
- **`WAITING_USER_ANSWER` means a dialog is open, and the inbox holds messages until it
  closes.** Pasting into Claude Code's choice widget would answer the dialog, so even eager
  delivery (`CAO_EAGER_INBOX_DELIVERY=true`) skips that state
  (`services/inbox_service.py:370-384`; [claude-code.md](../claude-code.md#eager-inbox-delivery)).
- **A slow start that "times out" may still be running.** CAO answers the bypass and
  workspace-trust dialogs (the folder row, or the repository row in a git worktree)
  and declines the Bedrock model-upgrade nudge
  (`providers/claude_code.py:1330-1364`). A dialog it doesn't know waits out
  `provider_init_timeout` (60 s). A supervisor already working when the wait ends can
  still count as started ([claude-code.md](../claude-code.md#how-cao-knows-claude-code-has-started)).
- **An unanswered Claude Code startup screen read on herdr-app gets one retry.** CAO
  retries on a new connection if the prompt handler has at least 20 seconds left for
  the terminal lookup and screen read.
- **A Claude Code launch can add one key to your own `~/.claude/settings.json`.** CAO adds
  `skipDangerousModePermissionPrompt: true` only for a launch with
  `--dangerously-skip-permissions`, and never over an existing value or a file it can't
  use (`providers/claude_code.py:1175-1328`). It answers Claude Code's bypass dialog only
  when the launch asked for bypass mode and the dialog is on the visible screen, not
  merely in the history (`_handle_startup_prompts`, `providers/claude_code.py:1456-1518`;
  the shape helpers are at `1063-1173`). Which launches write, when Claude Code writes
  `true` itself, and the unanswered Settings Error dialog:
  [claude-code.md](../claude-code.md#permission-bypass).

## qwen_cli

- **Inbox submit recovery reads the live composer, not conversation history.**
  In a supported ready pane, matching draft text can be submitted by another
  Enter without repeating the paste. An empty box, a picker or an unfamiliar
  layout leaves Qwen untouched. See
  [Qwen inbox recovery](../qwen-cli.md#recovering-an-unsubmitted-inbox-message).

## codex

- **Codex can refuse the first task and return to its prompt.** On Codex 0.155
  or later with a recognized status bar, CAO reads the pane and its recent
  scrollback for the refusal before trying to send the task again. Launch
  reports the CLI's error line, such as a 429. Delivery recovery still retries
  a paste that the pane never received.

- **Codex 0.174.0 can appear stuck after finishing a task.** This release draws
  horizontal borders around the idle input area (composer). Older CAO versions
  can mistake these borders for conversation text and miss the completion footer.
  CAO now recognizes matching borders around known idle placeholders and excludes
  them from response extraction. Unknown placeholders and malformed borders are
  not treated as a bordered idle composer. See
  [codex-cli.md](../codex-cli.md#implementation-notes) for detection rules and
  limitations.

- **`UNKNOWN` right after you send a message is normal.** When Codex shows the user
  message with nothing under it yet, CAO can't tell a redraw from a turn that hasn't drawn
  its first row, so it returns `UNKNOWN` and the last status stays
  (`providers/codex.py:2861-2871`; `services/status_monitor.py:515-519`).
  A missing status bar can also cause `UNKNOWN` when CAO cannot establish
  that the turn has completed. Wait for the next poll before calling it stuck.
- **Your Codex sandbox settings don't apply to a default CAO worker.** CAO passes
  `--yolo` (`--dangerously-bypass-approvals-and-sandbox`), so the
  `[sandbox_*]` tables in `~/.codex/config.toml`, network settings included, are inert.
  `codexProfile` drops `--yolo`, but `allowedTools: ["*"]` forces it back
  (`providers/codex.py:1718-1771`; [codex-cli.md](../codex-cli.md#launch-flags)).
- **The launch command shows the reasoning effort CAO requested.** CAO sends
  `model_reasoning_effort` as a `-c` override (`providers/codex.py:1988-1992`).
- **A Codex release with a new folder-trust dialog stalls startup.** CAO knows three
  versions of the dialog, the newest from Codex 0.156 (`providers/codex.py:251-263`).
  If a new release shows different text, the start waits out `provider_init_timeout`.
- **A `codexConfig` override on a CAO server entry drops its bearer.**
  Codex passes an MCP server only the variables named in its `env_vars`. CAO names
  `CAO_AUTH_LOCAL_TOKEN` for CAO's MCP servers (`cao-mcp-server` and
  `cao-ops-mcp-server`), in every launch shape
  `launches_bundled_cao_server` accepts, unless any `codexConfig` key sets
  `mcp_servers`, `mcp_servers.<name>` or a key under that entry, a timeout such as
  `mcp_servers.<name>.tool_timeout_sec` included. Then the server's API calls get 401
  with auth on until the profile lists the name itself (the `overridden` check
  in `CodexProvider._build_codex_command`;
  [codex-cli.md](../codex-cli.md#mcp-server-integration)).

## kiro_cli

- **Private-home cleanup can stay pending.** Only ephemeral Kiro helpers
  get a private home for each launch. Kiro and Grok cleanup skips a zombie
  after verifying that no other threads remain. On Linux, a process can
  show as a zombie while a thread still writes. A candidate whose
  environment reads as empty, as can briefly happen during `exec`, is
  also uncertain; a candidate whose environment stays empty (for
  example from `env -i python3`) keeps cleanup pending until it exits.
  For Grok, an empty executable or command line is uncertain too. CAO looks
  at an uncertain process again for up to 0.2 s, because one that is starting
  a program or ending is unreadable only for a moment. If CAO still
  cannot rule out a living owner, it keeps the home for a retry.
  `delete_terminal` reports
  "Retry delete_terminal after any remaining provider processes exit."
  Exercise this cleanup locally with
  `uv run pytest -m "not e2e" test/providers/test_kiro_launch_home.py
  test/providers/test_grok_cli_unit.py test/mcp_server/test_terminal_cleanup.py`.

- **A Kiro terminal can show a status but refuse input.** CAO types into a `kiro_cli`
  terminal only after its identity check passes (`identity_verified: true`). A terminal
  from before CAO kept that record shows `null` and still takes input. While it is `false`,
  input is refused whatever `status` says: transiently while it's still starting, and
  permanently if the start failed (`terminal_input_refusal` in
  `services/terminal_service.py`). Check `identity_verified` on
  `GET /sessions/{name}/terminals`. Other providers show `null` too.
- **A verified Kiro terminal can still refuse a message.** Before each send to a terminal
  with `identity_verified: true`, CAO reads the header again
  (`KiroCliProvider.check_running_agent`). If it names another agent, for
  example plan mode, the send fails with `agent_changed`. If the header is hidden, the
  send is refused for now with `identity_pending`, and an inbox message stays queued.
  Once the start check has passed, keys, `/exit` and answers to an open dialog are not stopped by a hidden header
  ([kiro-cli.md](../kiro-cli.md#troubleshooting), item 7).
- **A Kiro launch can be refused in one folder and work in another.** An agent of the
  launched name in `.kiro/agents/` of the launch folder, or of a parent up to the home
  folder, refuses the launch before any window exists, on v2 as well
  (`check_kiro_workspace_agent` in `providers/kiro_workspace.py`;
  [kiro-cli.md](../kiro-cli.md#common-issues), 8). When you test a launch, use a folder
  without such an agent.
- **Kiro v3 runs only on listed kiro-cli versions.** 2.35.1 is measured. The listed
  versions from 2.36.0 through 3.1.0 are pending and refused unless the operator
  opts in with `kiro.v3_allow_unverified_versions`. Any other version is refused with
  `kiro_v3_unsupported_version`, and v2 is unaffected
  (`providers/kiro_v3_schema.py:393-404`;
  [kiro-cli.md](../kiro-cli.md#supported-kiro-cli-versions)). A newer kiro-cli on the
  machine is the usual cause.
- **v3 refuses a non-default Kiro home.** `KIRO_HOME` other than `~/.kiro` fails with
  `kiro_v3_home_unsupported` (`services/kiro_v3_launch.py:190-200`), and
  `CAO_AGENTS_DIR` fails with `kiro_v3_agents_dir_unsupported`. A test with a scratch Kiro
  home therefore can't launch v3. The refusal table is in
  [kiro-cli.md](../kiro-cli.md#when-a-v3-launch-is-refused).
- **CAO never answers Kiro's approval prompt on v3.** The terminal reads as
  `WAITING_USER_ANSWER` until you or a supervisor answer it
  ([kiro-cli.md](../kiro-cli.md#faq)).
- **Kiro CLI 3.14.0 adds a hint to the `/mcp` completion row.** CAO recognizes
  the plain `Show MCP server status` row with or without ` (tab for sub-commands)`.
  It requires the cancel/select footer and an unselected palette before pressing Enter.
- **On a loaded machine, a v3 start can outlast the client's wait.** With
  `provider_init_timeout` above about 90 s, `cao launch` reports a failure while the
  server goes on to start the agent ([kiro-cli.md](../kiro-cli.md#known-limitations)).

## kimi_cli

- **Inbox recovery can retry Enter for a matching Kimi Code draft.**
  CAO never pastes the message a second time.
- CAO reads only the input box above the context meter. The transcript
  can contain an earlier copy of the same message.
- On tmux, a draft redraw can look like `PROCESSING`. Submit confirmation
  waits 8 seconds (`INBOX_SUBMIT_CONFIRM_TIMEOUT`) for pickup before retrying.
- If Kimi hides the draft, CAO needs to see the spinner after the send
  before it treats `PROCESSING` as pickup. See
  [how to check an unconfirmed delivery](../inbox-delivery.md#unconfirmed-kimi-code-messages).
- Replay the captures with `uv run pytest test/providers/test_kimi_cli_composer.py`.

## omp

- **A paste can read as `PROCESSING` before OMP receives Enter.** On tmux,
  [inbox recovery](../omp-cli.md#inbox-recovery) checks the current band or
  box and retries Enter only for a matching, complete draft. Replay the
  captures with `uv run pytest test/providers/test_omp_composer.py`.
- **`error` can mean a failed turn while OMP still runs.** CAO then types a person's
  direct send from the web dashboard, and refuses other text. The rule is the same as
  for Vibe: see "`error` does not always mean that the CLI is gone" under
  [vibe](#vibe). For OMP, the foreground process must be named exactly `omp`. If OMP
  reports no turn within 15 seconds of that send, the status reads `error` again and
  CAO refuses the next message ([omp-cli.md](../omp-cli.md)).

## cursor_cli

- **Inbox recovery can press Enter again for a message left in Cursor's input box.**
  CAO never pastes the message a second time. An empty box, a running turn, a
  picker or an unfamiliar layout leaves Cursor untouched. See
  [Cursor inbox recovery](../cursor-cli.md#recovering-an-unsubmitted-inbox-message).
- **The box can hide part of a draft.** Cursor shows only the last six rows and does
  not mark the cut. A bare `→` without the placeholder is a draft that ends in blank
  lines, not an empty box.
- **`ctrl+c to stop` disappears when there is a draft in the box.** During a turn, only
  the spinner row above the box then shows that Cursor is working.
- Replay the captures with
  `uv run pytest test/providers/test_cursor_cli_unit.py -k current_composer`.

## vibe

- **The status comes only from Vibe's OSC 7501 reports; the screen is not read.**
  With no report yet the status is `unknown` (`providers/vibe_cli.py`,
  `VibeCliProvider.get_status`). The launch line turns the reports on with
  `VIBE_EXPERIMENTAL_ENABLE_TAB_STATUS=true`.
- **After a `cao-server` restart, a rebuilt Vibe provider seeds its state from the tail of `logs/terminal/<terminal-id>.log`.**
  `VibeCliProvider._seed_state_from_log` reads only the last 64 KiB (65,536
  bytes) of that log and stays `unknown` when the tail has no OSC 7501 report.
  To recover, send one turn with `POST /terminals/<terminal-id>/input?message=<text>`
  (`api/main.py`, `send_terminal_input`), so Vibe emits a new report
  ([vibe-cli.md](../vibe-cli.md#known-limitations)).
- **A hook retry is not a completion.** When a `post_agent` hook sends a turn back,
  the pane shows "Requested turn revision" (also in
  `logs/terminal/<terminal-id>.log`) and the status stays `processing` until Vibe
  reports `done` for the revised answer.
- **A message that starts no Vibe turn reads `error` after 15 seconds.** When CAO
  sends a message, the status reads `processing` at once
  (`VibeCliProvider.assume_processing_on_dispatch`), and the echo of the pasted text
  confirms no delivery: `VibeCliProvider.get_status` gives no verdict until Vibe
  reports a turn. When no turn ran at dispatch and Vibe reports no `working`,
  `blocked` or `error` within 15 seconds (a swallowed Enter), the status reads
  `error`, also on a silent pane (`status_recheck_on_empty_buffer`), so the previous
  turn's answer is never read as this message's. CAO sends no input to a terminal in
  this `error`: submit the message or start a turn in the tmux pane
  ([tmux.md](../tmux.md)); that turn reads `error` until Vibe reports `blocked`,
  `error` or `done` (next entry). A message sent during a running turn keeps that
  turn's status ([vibe-cli.md](../vibe-cli.md#status)).
- **`error` does not always mean that the CLI is gone.** `dispatch_input` refuses text in
  `error`, with one exception: `POST /terminals/<terminal-id>/input` with
  `allow_failed_turn=true` and neither an `orchestration_type` nor a `sender_id`, when
  OMP or Vibe itself reported a failed turn
  (`BaseProvider.error_is_failed_turn`) and the foreground process is in the provider's
  `foreground_commands`. Only the web dashboard sets the parameter; it is for a
  person's direct send, and an agent-side caller must not set it. Any client
  with write scope can. The log names the foreground process that was refused.
  `assign`, `handoff`, the inbox and `/exit` stay refused, and `cao session send`
  refuses in the client. Special keys are still sent in `error`, and refused only when
  the pane is back at its launch shell. An inbox message waits, but it is marked
  `FAILED` if the turn fails between the inbox's status read and the send. Details:
  [omp-cli.md](../omp-cli.md), [vibe-cli.md](../vibe-cli.md#status).
- **A Vibe turn that CAO did not send keeps the status before it.** Until CAO sends a
  message, `StatusMonitor._apply_detection_locked` does not let a `working` report
  replace a sticky `idle`, `completed`, `waiting_user_answer` or `error`
  (`_STICKY_READY_STATUSES`). A turn started in the tmux pane, after Vibe starts or to
  recover from `error`, reads the earlier status until its `blocked`, `error` or `done`
  ([vibe-cli.md](../vibe-cli.md#known-limitations)).
- **`mode=last` reads the Vibe session journal, not the pane.** `mode=full` returns
  the rolling buffer of raw pane output, and captures the pane, which holds only Vibe's
  visible rows, only when that buffer is empty (`terminal_service.get_output`).
  On tmux, `mode=screen` captures only the visible rows, as plain text, every time; on
  herdr CLI it is the 50-line approximation described under `mode=screen` above. The
  journal is under `logs/vibe/<terminal-id>/sessions/` in the CAO home. It stays when the terminal is deleted; `cleanup_old_data()` at `cao-server`
  start deletes `logs/vibe/<terminal-id>/` once the terminal record is gone and nothing
  in the directory changed for 14 days (`RETENTION_DAYS`, `services/cleanup_service.py`).
  After a hook retry, `mode=last` can hold two answers with an empty line between them
  (`VibeCliProvider.extract_last_message_from_script`); a message that Vibe discarded
  after a failure, an interrupt or a steer is never returned. When the journal has no answer,
  cannot be read, or holds a record or op that Vibe 3.2.0 does not write, `mode=last`
  fails with HTTP 500; it never falls back to the pane
  rows (`VibeCliProvider.allow_raw_transcript_fallback`).
- **A synchronous `handoff` from a Vibe supervisor cannot outlast 60 seconds.**
  Vibe 3.2 runs MCP tool calls inside `run_typescript`, whose budget is fixed at
  60 seconds (`max_elapsed_ms=60_000`). A longer `handoff`, worker start included,
  fails at the caller while the worker runs on. Use `assign` and `send_message`
  for longer work ([vibe-cli.md](../vibe-cli.md#known-limitations)).
- **Tool restrictions are prompt-only.** CAO starts Vibe with `--auto-approve`
  (`utils/enforcement.py`; [tool-restrictions.md](../tool-restrictions.md#provider-enforcement)).

## Other providers

No in-depth entries yet. Facts checked so far:

- `hermes`: CAO writes no MCP config for it. Configure the CAO MCP server in the Hermes
  profile yourself ([hermes.md](../hermes.md#mcp-configuration)).
- `opencode_cli`: inbox delivery is polled, logged as `trigger: opencode-poll`
  (`services/inbox_service.py:1016-1027`). During init, `get_status` turns
  IDLE or COMPLETED into UNKNOWN while the foreground is still the launch
  shell, or when that read fails. The shell is an in-progress start for at most
  3 polls (about 3 s) (`providers/opencode_cli.py:83`, `_check_startup`), and
  only when the pane has no ready frame and no error text. A failed foreground
  read counts as neither takeover nor a ready frame. A missing binary fails at
  once when English bash or zsh names opencode ("opencode: command not found"
  or "command not found: opencode"); another program's "command not found" does
  not. `get_status_from_screen` (the pyte viewport) does not apply this gate.
  Once CAO has seen OpenCode in front, a return to the shell fails immediately.
  On the herdr backend none of these shell checks run, during init or later. Error text in
  the pane still fails the launch at once; otherwise it ends with the init timeout.
- `codex`: a shell in front ends the start, but not on the herdr backend, where a slow
  shell hook looks the same. If Codex exits during its start there, the start ends with
  the init timeout, or the first message is refused if the screen looked ready.
- `cursor_cli`: the binary is called `agent` (see above).

Entries for `copilot_cli`, `antigravity_cli`, `grok_cli`
and `mcode`: to come. Start from each provider's doc page.
