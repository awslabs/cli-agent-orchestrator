# Composer fixtures (issue #78 recovery)

Real `tmux capture-pane -p` snapshots (150x50, escapes stripped, the same view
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

## OpenCode composer (issue #1747)

The `opencode_v1_composer_*.txt` and `opencode_v2_composer_*.txt` files were
captured on Linux on 2026-12-17 with `tmux capture-pane -p` at 150x50, using the
environment `opencode_cli.py` launches with (`OPENCODE_DISABLE_AUTOUPDATE`,
`OPENCODE_DISABLE_MOUSE`, `OPENCODE_DISABLE_TERMINAL_TITLE`,
`OPENCODE_CLIENT=cao`; for v2 also the `OPENCODE_CLI_CONFIG_CONTENT` UI config
and `mini --standalone`). Drafts were inserted with `tmux paste-buffer -p` and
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
  `None` and the inbox sends nothing rather than a second copy.
- v1's empty-box placeholder is `Ask anything… "<example>"` at 1.19.6 and
  `Ask anything... "<example>"` (three dots) in the 1.14.19
  `opencode_cli_idle_splash.txt`. Both read as an empty composer.
- v2 draws each composer row as `┃ <text>` (a bare `┃` when empty), one blank
  row above the footer that ends in `ctrl+p menu`. Earlier prompts appear in the
  transcript as `› <text>`. A fresh composer shows the placeholder
  `Ask anything, / for commands, @ for context…`, which reads as empty.
