# Composer fixtures (issue #78 recovery)

The Claude Code and Kiro CLI fixtures below are real `tmux capture-pane -p`
snapshots (150x50, escapes stripped, the same view
`get_history(strip_escapes=True, visible_only=True)` gives
`extract_current_composer`) of a TUI holding an UNSUBMITTED message: the text
was pasted with `tmux paste-buffer -p` (bracketed paste) and Enter was never
sent. This is what the pane looks like after the swallowed Enter in #78.

Captured 2026-10-21 on macOS, tmux 3.8:

| File | TUI | Composer content |
|------|-----|------------------|
| `claude_code_composer_single_line.txt` | Claude Code 2.1.302 (Bedrock) | one line, fits the row |
| `claude_code_composer_wrapped.txt` | Claude Code 2.1.302 | one long line, wrapped over two rows |
| `claude_code_composer_multi_line.txt` | Claude Code 2.1.302 | three pasted lines (not collapsed to a paste token) |
| `kiro_cli_tui_composer_single_line.txt` | kiro-cli 2.33.1, agent `kiro_default` | one line |
| `kiro_cli_tui_composer_wrapped.txt` | kiro-cli 2.33.1 | one long line, wrapped over two rows |
| `kiro_cli_tui_composer_multi_line.txt` | kiro-cli 2.33.1 | three pasted lines |

The pasted texts:

- `MSG1: refactor module A so the retry policy lives in one place`
- `MSG2: write tests for module B covering the retry policy, the backoff
  schedule, the jitter bounds, the max-attempts ceiling, the circuit breaker
  reset, and the metrics emitted on every attempt so the dashboard can show
  failures per minute`
- `Run the migration once.` / `Then report the row counts.` / `Do not retry on failure.`

Kiro's header row (`<agent> · <model> · ◔ N% · <auth>`) differs between these
captures and the 2.25 fixtures (`developer · auto · ◔ 11% · auth ok`), so the
composer reader anchors on the last separator and the `›` row, not the header.

## Kimi Code composer (issue #1494)

These excerpts were captured on macOS with tmux 3.8a at 110 columns.
The welcome banner and blank viewport padding are omitted. The footer
uses a sample directory.

- Kimi Code 2.3.3 shows the same message after a local HTTP stub answered
  (`233_done`) and after it was pasted again (`233_repeated`). A submitted
  message starts with `❯`. The editable prompt still uses `>`.

The other excerpts show Kimi Code 0.23.4.

- `transcript_only` shows MSG1 after submission to a local HTTP stub returning
  the fixed answer "Done.". In `transcript_and_draft`, MSG1 was pasted again
  with `tmux paste-buffer -p`, without pressing Enter.
- `wrapped` shows MSG2. `multiline` shows the migration example with two leading
  spaces on the second line and a blank line before the last one.
- `collapsed` shows a 29-line paste rendered as a token instead of its text.

## Antigravity CLI composer (issue #1494)

The `agy_composer_*.txt` excerpts were captured on macOS on 2026-11-27 with
`agy` 1.5.18 and `tmux capture-pane -p` at 100×35. Banner rows and blank viewport
padding were omitted. Drafts were inserted with `tmux paste-buffer -p`.

- `empty` and `draft` show the same fresh composer before and after a paste.
- `transcript_only` and `transcript_and_draft` show a completed PONG exchange
  with an empty composer and then with the same message pasted again.
- `multiline` and `wrapped_with_blank` show the indentation of continuation
  rows, a soft-wrapped line, and a blank line inside the composer.
- `agy_workspace_trust_dialog.txt` shows the folder picker before the composer
  is available, with the workspace path omitted.

When text is in the composer, the shortcuts hint disappears. The footer can
then be empty or show only the right-aligned model name.

`agy_composer_mode_hint.txt` is not one of these captures. It is copied from the
pane text published in issue #2203 (`agy` 1.6.6, Linux), with the 40-column rules
shown there. After a finished turn, `agy` left a grey mode hint in its empty
composer, above the shortcuts footer. Without colours, the hint looks like a draft.

## Qwen Code composer (issue #1494)

The six Ask-permissions fixtures came from Qwen Code 0.28.0 on Linux x86-64,
Node.js 24.24.0, and a 115×35 PTY rendered by pyte 0.8.2 on 2026-12-18.
The Linux capture sandbox blocked the local Unix socket needed by tmux.
These are rendered PTY viewports, not `tmux capture-pane` snapshots. Each
fixture contains the end of the viewport; earlier banner rows and blank
padding were omitted.

Qwen ran with `--safe-mode`, a throwaway home and working directory, a
dummy credential, and an unreachable loopback endpoint. IPv4/IPv6 socket
creation was blocked. A deliberate offline connection error put the first
prompt in the transcript without contacting a model. The retained drafts
were inserted with bracketed paste without Enter.

- empty / draft: the same bordered prompt before and after the offline paste.
- transcript_only / transcript_and_draft: the same synthetic text in history,
  then both in history and in the current composer.
- multiline: two literal lines with an empty visual row between them.
- slash_picker: Qwen's actual command suggestions replace the ready footer.

The three `launch_*` fixtures came from Qwen Code 0.28.0 on 2026-12-19
with Node.js 24.24.0 and an 82×35 Linux PTY, rendered by pyte 0.8.2. The
Qwen provider built its usual launch command, including `--approval-mode
yolo`, with a synthetic model and a fresh journal. There was no CAO agent
profile, real credential, or network access. These captures have the `*`
prompt and YOLO mode footer. The empty and ordinary draft views fit one
input row. For `launch_wrapped`, one logical line was pasted without Enter;
Qwen displayed it across three rows. The fixture preserves those visual
row breaks. The tests assert the extracted rows and verify that the inbox's
normalized trailing probe still matches the original, unwrapped message.

Older empty-prompt variants are additionally covered by the existing
Qwen 0.19.8 and 0.28.0 status fixtures.

## Oh My Pi composer (issue #1494)

The `omp_composer_*.txt` excerpts come from interactive OMP sessions on
macOS with tmux 3.6a, a temporary home, Unicode symbols and a local HTTP
stub that answered "Done." The captures use `tmux capture-pane -p -S 0`.
We omitted banner rows and viewport padding and replaced the random
directory suffix with `sample` to preserve column widths.

- On OMP 18.20.2, `band_empty` and `box_empty` show MSG1 above an empty
  prompt. For `band_draft` and `box_draft`, we pasted MSG1 again with
  `tmux paste-buffer -p` and withheld Enter. The band was 110 columns
  wide and the box 92. Both `band_hint` and `box_hint` show a shortcut
  aligned to the right of a fresh prompt.
- Both `multiline` captures include an indented line and a blank line.
  `band_wrapped` shows MSG2. At 60 columns, `box_wrapped` shows a wide
  character, `picker` shows the suggestions for `/mo` and `collapsed`
  shows a 35-line paste as an attachment.
- At 100 columns, `17_draft` (17.2.10) and `19_draft` (19.8.14) repeat
  MSG1 in the default box and band respectively. In `17_working`, the
  interrupt hint `⟦esc⟧` above the box is visible while the status row still
  shows `π`. The hint disappears after the reply in `17_empty`.

## Cursor CLI composer (issue #1494)

The `cursor_cli_composer_*.txt` files are `tmux capture-pane -p` snapshots of
Cursor CLI 2026.12.23-045d656, taken on macOS with tmux 3.8a on 2026-12-29. The
CLI ran as `cursor-agent --force --approve-mcps`. The pane was 110x40, except
for `narrow` (34x40). Rows above the last `Cursor Agent` banner and blank rows
at the end are omitted, folder paths are replaced, and one row of `slash_picker`
that named a local skill now reads `/sample-skill`.

Drafts were inserted with `tmux paste-buffer -p -r`, or typed with `send-keys`
for `draft`, `slash_picker` and `model_picker`. Enter was sent only to open the list in `model_picker`.

| File | Shows |
|------|-------|
| `empty` | a new session with the `Plan, search, build anything` placeholder |
| `draft`, `multiline`, `wrapped`, `narrow` | one line; four lines with an indented and a blank one; one line over three rows; a folder row that wraps |
| `transcript_only`, `transcript_and_draft` | a finished turn, then the same message pasted again |
| `collapsed`, `collapsed_with_text` | 35 pasted lines shown as `[Pasted text #1 +35 lines]`, then with text after them |
| `clipped` | 12 pasted lines, of which Cursor shows the last six |
| `blank_tail` | one line of text and eight newlines: a bare `→`, with the text hidden above |
| `working`, `working_with_draft` | a running turn, first with an empty box and then with a draft in it |
| `slash_picker`, `model_picker` | `/mod` typed; the `/model` list, with the box still visible |
| `trust_dialog` | `Workspace Trust Required`, before the box exists |

- A draft in the box hides `ctrl+c to stop` during a turn. Only the spinner row,
  which has a one-space indent, then shows that Cursor is working.
- Cursor counts lines, not newlines: 35 lines without a final newline read `+35`.
- No approval dialog was captured, because `--force` approves every tool call.
  The test for a dialog above the box edits a capture.

## Status-area fixtures (PR #975, P2-1)

Real `tmux capture-pane -p` snapshots (80x45) of Claude Code 2.1.308 (Bedrock)
captured 2026-10-23, confirming how the TUI renders the rows between the
conversation and the input box while a turn runs. This build has no TodoWrite,
so no native task list could be captured live; the task-row glyphs in
`STATUS_AREA_ROW_PATTERN` rest on the two public frames
(anthropics/claude-code#52688 at 2.1.119, anthropics/claude-code#10174).

| File | Shows |
|------|-------|
| `claude_code_974_queued_rows_mid_turn.txt` | mid-turn: a `⎿ $ sleep 60` tool row, one queued message (column-0 `❯ …` + `ctrl+x ctrl+s to send now`), the live `✶ Skedaddling…` spinner below them, a `⎿ Tip:` row, and the input box with the `❯ Press up to edit queued messages` placeholder |
| `claude_code_974_tool_row_queued_spinner.txt` | same turn later: a `● Waiting 60 seconds · 49s` tool row, two queued messages, the spinner on the `*` glyph frame |
| `claude_code_974_turn_ended_queued_in_transcript.txt` | the finished turn at 80 columns: delivered queued messages sit in the transcript as column-0 `❯ …` rows, the end-of-turn summary is the newest row above the now-empty box |

Observed: at 2.1.308 queued messages render at column 0 ABOVE the spinner (the
2.1.119 frame had an indented `❯ /effort` BELOW it), the queued-box placeholder
replaces the empty `❯ ` prompt, and the spinner row stayed short enough at 80
columns that wrapping was not observed.

All three are LOADED BY TESTS — `TestLiveCaptureFixtures` in
`test/providers/test_claude_code_unit.py` drives each frame through both
detector paths, with and without a recorded dispatch. They were added as
documentation only, and CI therefore never saw that the wrapped second row of
their `⎿ Tip:` line hid the live spinner (PR #975 review, P2-2). A capture in
the tree that no test loads cannot catch a regression, so keep them wired in.

Known gap, not caused by #974/#975: the RAW `get_status` path reads `completed`
on the two mid-turn frames, because `NEW_TUI_BOX_PATTERN` needs an empty `❯`
row and the `❯ Press up to edit queued messages` placeholder fills it, so the
raw walk never finds the input box. `TestLiveCaptureFixtures` asserts that
verdict as-is rather than skipping it, so the gap is recorded; accepting the
placeholder is a follow-up.

## Collapsed pastes (a new worker's first task)

Real `tmux capture-pane -p` snapshots at 220x50, taken on Linux on 2026-12-22 with
tmux 3.4. The text was pasted as CAO pastes below tmux 3.7: hand-wrapped
`ESC[200~ … ESC[201~` through `load-buffer` and `paste-buffer -r`. Enter was not
sent, and the capture was taken 2 s after the paste. The texts are made up, and every line is numbered. The
test folder's path is replaced by `<test-folder>` padded to the same length.

| File | TUI | Composer content |
|------|-----|------------------|
| `claude_code_composer_paste_token.txt` | Claude Code 2.1.356 (Bedrock) | 300 lines, 30,000 characters, shown as `[Pasted text #4 +299 lines]` |
| `kiro_cli_tui_composer_paste_token.txt` | kiro-cli 3.9.0, v2 engine | the same text, shown as `300 lines ▸   Press Tab to expand` |
| `kiro_cli_tui_composer_two_paste_tokens.txt` | kiro-cli 3.9.0, v2 engine | a 10-line paste that Ctrl+C did not clear, then the 300-line one: `10 lines ▸  300 lines ▸` |
| `codex_composer_paste_token.txt` | codex-cli 0.177.4 | the same text, shown as `[Pasted Content 30000 chars]` |
| `codex_composer_draft.txt` | codex-cli 0.177.4 | 10 lines, 612 characters, shown in full |
| `codex_composer_empty.txt` | codex-cli 0.177.4 | an empty box under the end of an earlier turn |
| `codex_composer_unreadable.txt` | none (made up, not captured) | two transcript rows and no input box, so the reader returns None |

Claude Code collapses a paste of 7 lines or more. Kiro collapses at 10 lines; the
older fixtures above show 3 and 5 lines in full. Codex shows 612 characters in full and
collapses 30,000. One Enter submitted the 30,000-character paste on all three.

## OpenCode composer (issue #1747)

The `opencode_v1_composer_*.txt` and `opencode_v2_composer_*.txt` files were
captured on Linux on 2026-12-17 with `tmux capture-pane -p` at 150x50. Of the
environment that `opencode_cli.py` launches with, the captures set
`OPENCODE_DISABLE_AUTOUPDATE`, `OPENCODE_DISABLE_MOUSE`,
`OPENCODE_DISABLE_TERMINAL_TITLE` and `OPENCODE_CLIENT=cao`; for v2 also the
`OPENCODE_CLI_CONFIG_CONTENT` UI config and `mini --standalone`. This is not
CAO's full launch, which also sets `OPENCODE_CONFIG`, `OPENCODE_CONFIG_DIR` and
`TERM` and usually passes `--agent`: the agent row here shows OpenCode's own
`Build` agent, not a CAO profile. Drafts were inserted with `tmux paste-buffer -p` and
Enter was never sent. The shell prompt rows above the TUI were removed and the
home directory was replaced with `/home/user`.

- v1 is OpenCode 1.19.6 (npm `opencode-ai`, the full-screen TUI). v2 is
  OpenCode 2.5.1 (npm `@opencode/cli`, `opencode mini --standalone`).
- `empty` and `draft` show a fresh composer before and after the paste.
  `transcript_only` and `transcript_and_draft` show a finished PONG turn with
  an empty composer, then with the same prompt pasted again. `multiline` holds
  three pasted lines and `wrapped` one long line.
- v1 draws the composer as a box: a left rail `┃`, a blank pad row, the text,
  another blank pad row, the agent and model row, and a bottom rail `╹▀▀▀`.
  After the first reply a "Getting started" panel shares those rows to the
  right, so the reader keeps only the columns inside the box.
- v1 collapses a multi-line or long paste into a `[Pasted ~N lines]` token
  (`multiline`, `wrapped`). The text is not on screen, so the reader returns
  a `ComposerPasteToken` with that line count. The inbox sends nothing, and a new
  worker's first task gets one bare Enter instead of a second copy.
- v1's empty-box placeholder is `Ask anything… "<example>"` at 1.19.6 and
  `Ask anything... "<example>"` (three dots) in the 1.14.19
  `opencode_cli_idle_splash.txt`. Both read as an empty composer.
- v2 draws each composer row as `┃ <text>` (a bare `┃` when empty), one blank
  row above the footer that ends in `ctrl+p menu`. Earlier prompts appear in the
  transcript as `› <text>`. A fresh composer shows the placeholder
  `Ask anything, / for commands, @ for context…`, which reads as empty.
- Both show the placeholder only until the first prompt: `transcript_only` has a
  blank box. An empty box with the placeholder and no prompt above it reads as
  `ComposerBeforeFirstPrompt`, the only empty box that the inbox pastes into again.
