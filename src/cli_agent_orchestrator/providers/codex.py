"""Codex CLI provider implementation."""

import asyncio
import logging
import os
import re
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from wcwidth import wcswidth

from cli_agent_orchestrator.agent_plugins.mcp_delivery import with_plugin_mcp as _with_plugin_mcp
from cli_agent_orchestrator.agent_plugins.mcp_mapping import CODEX_BARE_KEY
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.constants import (
    CALLBACK_TERMINAL_ID_ENV,
    CALLBACK_URL_ENV,
    CAO_HOME_DIR,
    ELASTIC_BROKER_URL_ENV,
    ELASTIC_RELEASE_TOKEN_ENV,
    ELASTIC_WORKER_ID_ENV,
)
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.provider_context import (
    CODEX_COMPACT_TOKENS,
    validate_profile_context,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import (
    BaseProvider,
    ComposerPasteToken,
    ProviderExitedError,
)
from cli_agent_orchestrator.services.settings_service import (
    get_server_settings,
    workspace_trust_auto_accept,
)
from cli_agent_orchestrator.utils import agent_profiles
from cli_agent_orchestrator.utils.mcp_resolution import (
    CAO_AUTH_LOCAL_TOKEN_ENV,
    CAO_MCP_SERVER_COMMAND,
    CAO_TERMINAL_ID_ENV,
    forward_terminal_identity,
    is_bundled_cao_server,
    launches_bundled_cao_server,
    resolve_mcp_server_config,
)
from cli_agent_orchestrator.utils.terminal import wait_for_shell, wait_until_status
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

logger = logging.getLogger(__name__)

_CAO_WORKER_MCP_ENV_VARS = (
    CALLBACK_TERMINAL_ID_ENV,
    CALLBACK_URL_ENV,
    ELASTIC_BROKER_URL_ENV,
    ELASTIC_RELEASE_TOKEN_ENV,
    ELASTIC_WORKER_ID_ENV,
    "CAO_MEMORY_API_URL",
    "CAO_PROJECT_ID",
    "CAO_MCP_REQUEST_TIMEOUT",
    # The bearer CAO's MCP servers send on every API call (#1776).
    # get_local_bearer sends it whenever it is set, in local-token and IdP mode
    # alike. Named, not valued, so the token never appears in the launch command.
    CAO_AUTH_LOCAL_TOKEN_ENV,
)

# Regex patterns for Codex output analysis
ANSI_CODE_PATTERN = r"\x1b\[[0-9;]*m"
IDLE_PROMPT_PATTERN = r"(?:❯|›|»|codex>)"
# Number of lines from the bottom of capture to check for the idle prompt.
# With --no-alt-screen, codex output is inline (scrollback contains history),
# so we can't anchor to \Z. Instead, check the last few lines where the prompt
# and status bar appear.
IDLE_PROMPT_TAIL_LINES = 5
# The idle prompt character ❯ (U+276F) is rendered on-screen by capture-pane
# but is NOT written to the raw output stream captured by pipe-pane.  Instead,
# the TUI footer text "? for shortcuts" is reliably present whenever the TUI
# is active.  This is intentionally permissive — _has_idle_pattern() is a
# lightweight pre-check; the real status decision is made by get_status()
# which uses capture-pane (rendered screen).
# Match assistant response start: "assistant:/codex:/agent:" (label style from synthetic
# test fixtures) or "•" bullet point (real Codex interactive output format).
# [^\S\n]* matches horizontal whitespace only (not newlines) so the match anchors
# on the actual bullet line — using \s* would let the match start on a blank
# line above the bullet, breaking per-line tool-call filtering downstream.
ASSISTANT_PREFIX_PATTERN = r"^(?:(?:assistant|codex|agent)\s*:|[^\S\n]*•)"
# MCP tool call marker emitted by Codex when invoking a tool, e.g.
# "• Called cao-mcp-server.load_skill({...})". The body that follows
# (└ ... lines) is the tool's return value, not the model's reply.
# Used to skip these markers when locating the actual response start.
# The "<server>.<tool>(" shape (identifier.identifier followed by an open
# paren) is required so legitimate model bullets like "• Called attention
# to the bug" don't get filtered as tool calls.
MCP_TOOL_CALL_PATTERN = r"^[^\S\n]*•\s+Called\s+[\w-]+\.[\w-]+\("
# Match user input: "You ..." (label style), "› text" (older Codex interactive
# prompt), or "» text" (Codex 0.149+ interactive prompt). The prompt alternative
# requires a non-whitespace character on the same line to distinguish user input
# from an empty idle prompt.
# [^\S\n] matches horizontal whitespace only (spaces/tabs), preventing the pattern
# from crossing newline boundaries into subsequent lines.
USER_PREFIX_PATTERN = r"^(?:You\b|[›»][^\S\n]*\S)"
# Strict idle prompt pattern for extraction: matches empty prompt lines only.
# Distinguishes "› " (idle) from "› user message" (user input with text).
#
# The indent is horizontal whitespace only (``[^\S\n]*+``, possessive). It was
# ``^\s*``: searched over a whole response with re.MULTILINE, every line start
# in a run of blank lines began an attempt whose ``\s*`` re-scanned the rest of
# the run -- quadratic in the run's length (CWE-1333). On a single line (the
# re.match callers) the two forms are identical. A MULTILINE search now starts
# at the prompt's own line rather than at the first blank line above it; use
# _strict_idle_prompt_start for the old start offset.
IDLE_PROMPT_STRICT_PATTERN = r"^[^\S\n]*+(?:❯|›|»|codex>)\s*$"
_IDLE_PROMPT_STRICT_RE = re.compile(IDLE_PROMPT_STRICT_PATTERN, re.MULTILINE)


def _strict_idle_prompt_start(text: str) -> Optional[int]:
    """Where ``re.search(r"^\\s*(?:❯|›|»|codex>)\\s*$", text, re.MULTILINE)`` matched.

    The old pattern's ``\\s*`` let a match start at the first line of the blank
    run above the prompt. Find the prompt line with the linear pattern, then walk
    back over that run once: the old match started at the first line start after
    the last non-whitespace character before the prompt (or at 0).
    """
    match = _IDLE_PROMPT_STRICT_RE.search(text)
    if match is None:
        return None
    content_end = len(text[: match.start()].rstrip())
    if content_end == 0:
        return 0
    return text.index("\n", content_end) + 1


PROCESSING_PATTERN = r"\b(thinking|working|running|executing|processing|analyzing)\b"
WAITING_PROMPT_PATTERN = r"^(?:Approve|Allow)\b.*\b(?:y/n|yes/no|yes|no)\b"
# Codex prints the same config rejection behind one of two prefixes: "Error:"
# (observed from codex-cli 0.163.0 in a tmux pane, the CAO case) and "Error
# loading config.toml:" (the text #967 reported from a run under CAO; the TUI
# start path in the 0.162 source writes it with no tty check). Which prefix a
# given release writes to a pty is not pinned down, so both are anchors and
# detection does not depend on the answer.
ERROR_PATTERN = (
    r"^(?:Error:|ERROR:|Error loading config\.toml:|Traceback \(most recent call last\):|panic:)"
)

# Codex TUI footer indicators (status bar below the idle prompt).
# Used to detect when the bottom lines contain TUI chrome rather than user input.
# v0.110 and earlier: "? for shortcuts" and "N% context left"
# v0.111+: "model · N% left · path" (PR #13202 restored draft footer hints)
# v0.136+: "model · path" (the "N% left" segment was removed)
# The "·\s+[~/]" alternative anchors on the path component of the footer,
# which is shared across v0.111 and v0.136 status bars.
# The percentage is \d{1,3} rather than \d+: it is 0-100, and an unbounded \d+
# made the unanchored search rescan every digit run that never reaches a "%" —
# quadratic backtracking (CWE-1333) on a screenful of digits.
TUI_FOOTER_PATTERN = r"(?:\?\s+for shortcuts|context left|\d{1,3}%\s+left|·\s+[~/])"
# Codex TUI progress spinner: "• Working (0s • esc to interrupt)",
# "• Working (1m 00s ...)", "• Working (1h 00m 00s ...)", or dynamic
# prefixes such as "• Starting script creation (10s • esc to interrupt)".
# Codex expands the elapsed value at the minute and hour boundaries.
# Appears inline with --no-alt-screen when the agent is actively processing.
# Must be checked before COMPLETED to avoid false positives (the • matches
# ASSISTANT_PREFIX_PATTERN and the TUI footer › matches idle prompt).
#
# codex-cli 0.153.4 (live acceptance capture, 2026-09-08) alternates the
# leading glyph between the solid bullet "•" (U+2022) and the hollow bullet
# "◦" (U+25E6) as the spinner animates -- a frame landing on "◦Applying both
# edits(52s • esc to interrupt)" previously failed to match (the pattern only
# accepted "•"), and with --no-alt-screen the composer hint ("» Ask Codex to
# do anything") plus the model/path footer can be rendered on that SAME line
# as the spinner (e.g. "•Applying both edits(43s • esc to interrupt)»Ask
# Codex to do anything gpt-6-astra ultra · ~/path"), with no space required
# between the bullet and the following text either way. [^\n]* already
# tolerates zero-or-more characters before the "(", so the only gap was the
# glyph itself.
#
# Anchored at the line start, skipping possessively to the line's FIRST glyph:
# unanchored, the search restarted at every "•"/"◦" on a line and re-scanned the
# rest of it for the "(… esc to interrupt)" status, quadratic in the line's
# length (CWE-1333). A status after any later glyph is also after the first, so
# the pattern matches exactly the text it matched before; every caller only
# asks whether it matches.
TUI_PROGRESS_PATTERN = (
    r"(?m)^[^•◦\n]*+[•◦][^\n]*\((?:(?:\d+h\s+)?\d+m\s+)?\d+s\s*•\s*esc to interrupt\)"
)

# Codex 0.155 and later end each successful turn with a dim completion footer
# below the final message: the time at which the turn ended, after "Worked for
# <duration>" when the duration is shown. 0.155 draws "done 4:19 PM" and
# "Worked for 1m 5s · done 4:19 PM". 0.159 and later draw "Worked for 32s •
# 4:19 PM" (or "16:19" on a 24-hour clock), with the date on another day.
# Until the footer is drawn, the final message can still stream. Codex shows no
# spinner while it streams the answer, so without the footer a streaming frame
# looks like a finished turn, and a handoff returns a partial reply. The "─
# Worked for 1m 5s ─" rule of 0.154 and earlier is above the final message, so
# it does not end a turn, and the pattern does not match it (the rule comes
# first on the line).
_FOOTER_DURATION = r"(?:<1s|(?:\d+h\s+)?(?:\d+m\s+)?\d+s)"
_FOOTER_CLOCK = (
    r"(?:done\s+)?(?:[A-Z][a-z]{2}\s+\d{1,2}(?:,\s+\d{4})?(?:\s+at)?\s+)?"
    r"\d{1,2}:\d{2}(?:\s*[AP]M)?"
)
# The time is never left out: for a live turn without a saved time, Codex uses
# the current time. So "Worked for 2s" with no time is reply text, not a footer.
#
# ``[^\n]*+`` after the date is possessive: the trailing ``[^\S\n]*$`` would
# only re-take blanks it gave back, so splitting them differently can never
# change the match.
COMPLETION_FOOTER_PATTERN = (
    rf"^[^\S\n]*(?:Worked for {_FOOTER_DURATION}[^\S\n]*[•·][^\S\n]*)?{_FOOTER_CLOCK}"
    rf"(?:[^\S\n]*[•·][^\n]*+)?[^\S\n]*$"
)
# The first release that draws the completion footer.
COMPLETION_FOOTER_MIN_VERSION = (0, 155, 0)
# From 0.159, the footer of a live turn starts with "Worked for" (short turns
# included), and 0.155 writes "done" before the time. Only the releases in
# between draw a bare time, which a reply row can also be.
BARE_CLOCK_FOOTER_VERSIONS = ((0, 156, 0), (0, 159, 0))
# Reading the pane command costs about 0.1 s of tmux calls. A verdict that is
# not ready reads it at most this often (see CodexProvider._exited_to_shell).
EXIT_CHECK_INTERVAL_S = 2.0
# The startup banner names the running release: ">_ OpenAI Codex (v0.160.0)".
BANNER_VERSION_PATTERN = r"OpenAI Codex \(v(\d+)\.(\d+)\.(\d+)"
# A failed or interrupted turn ends with an error cell, not with the footer.
ERROR_CELL_PATTERN = r"^■\s"
# A Daybreak or content-filter refusal ends the turn on this info cell, with no
# footer. Column 0 and the title on the same row only, so other ⓘ notices and
# quoted text can't end a turn.
CONTENT_REFUSAL_CELL_PATTERN = r"^ⓘ[^\S\n]+This content can['\u2019]t be shown\b"
# A row that Codex draws for a turn: the spinner, a tool row and its output
# ("• Ran ...", "└ ..."), the reply, or an error cell.
TURN_ACTIVITY_PATTERN = r"^[^\S\n]*[•◦└■]"

# Codex refuses to start when `--profile <name>` is combined with the legacy
# `[profiles.<name>]` table (or a top-level `profile = "<name>"` selector) in
# config.toml: since the CONFIG_PROFILE_V2 relocation, profile settings must
# live in their own `$CODEX_HOME/<name>.config.toml`. The process exits before
# drawing a banner, so without this pattern the only symptom CAO could report
# was a generic `provider_init_timeout` expiry -- an operator who had followed
# CAO's own (previously wrong) docs got a message pointing at host slowness
# rather than at the config line they needed to move (#967). Matched on the
# distinguishing phrase rather than the whole sentence because codex
# interpolates absolute CODEX_HOME paths into it. Verified against codex-cli
# 0.162.1 and 0.163.0.
CONFIG_PROFILE_ERROR_PATTERN = r"cannot be used while.*contains legacy"
_CONFIG_PROFILE_ERROR_LEAD = "cannot be used while"
# The same phrase with every space removed, matched against text that has had
# ALL its whitespace removed. tmux wraps codex's one-line message at the exact
# pane column, inside words when that is where the column falls ("co" /
# "ntains legacy" on an 80-column pane with a short CODEX_HOME), and a joiner
# cannot know whether a wrap fell inside a word or on a space tmux then
# trimmed. Comparing with no whitespace on either side makes detection
# independent of the pane width.
#
# Each attempt starts at a line start and skips to the line's FIRST occurrence of
# the lead phrase: unanchored, the search restarted at every occurrence and
# re-scanned the rest of the line for the second phrase (CWE-1333). A second
# phrase after any later lead is also after the first, so it matches exactly
# where it did; its caller only asks whether it matches.
_CONFIG_PROFILE_ERROR_COMPACT = re.compile(
    r"(?m)^(?:(?!"
    + re.escape(_CONFIG_PROFILE_ERROR_LEAD.replace(" ", ""))
    + r").)*+"
    + CONFIG_PROFILE_ERROR_PATTERN.replace(" ", "")
)
# How many pane rows a rejection that still carries the pane's soft wraps may
# span. Observed at 5 rows on an 80-column pane with a short CODEX_HOME. A
# capture taken with get_history(join_wrapped=True) holds the message as ONE
# row, so this bounds only the fallback for captures that were not joined.
CONFIG_ERROR_MESSAGE_ROWS = 8
# A row that is nothing but a bare shell prompt glyph. Ends the wrapped
# rejection message when the launch row (and so the real prompt prefix) is not
# in the capture; a usual prompt is prefixed (`operator@host:/repo$`) and is
# recognised from the launch row instead, see _find_config_rejection().
SHELL_PROMPT_ONLY_PATTERN = r"^[$%#>❯›»]\s*$"
# The shell prompt plus the `codex` invocation CAO itself typed to start this
# terminal. Anchors _find_config_rejection() on the most recent launch attempt:
# tmux scrollback can still hold an old rejection from an earlier, already-fixed
# config above a *later* launch that failed for an unrelated reason, and that
# stale message must not be reported as explaining the current failure.
# The prompt is normally prefixed (`operator@host:/repo$ codex ...`, zsh `%`, starship
# `❯`), so the glyph is matched anywhere on the row, not only at column 0. The failure
# direction of the wider match is a false negative (a rejection row that happens to
# contain `$ codex` is taken as a launch line and the generic timeout stands), which is
# the safe one. The `prompt` group is everything before `codex`: the operator's prompt
# as this pane renders it, which is also what codex exits back to.
LAUNCH_COMMAND_PATTERN = r"(?P<prompt>.*[$%#>❯›»])\s*codex\b"

# Workspace trust/approval prompt shown when Codex opens a new directory.
# Three known variants:
#   v0.98+: "allow Codex to work in this folder"
#   v0.130+ (git worktree): "Do you trust the contents of this directory?"
#   v0.156+: "Trust this folder?" with footer "enter continue · esc <cancel>",
#     not the shared "Press enter to continue" footer. The cancel word is
#     "quit", "back" or "cancel" depending on the Codex version and launch.
# All indicate the TUI is blocked waiting for user input.
TRUST_PROMPT_PATTERN = r"allow Codex to work in this folder"
TRUST_PROMPT_PATTERN_V2 = r"Do you trust the contents of this directory\?"
TRUST_PROMPT_PATTERN_V3 = r"Trust this folder\?"
TRUST_PROMPT_FOOTER = r"Press enter to continue"
TRUST_PROMPT_FOOTER_V3 = r"enter\s+continue\s+·\s+esc\s+(?:back|quit|cancel)"

# First-run auth menu, shown when no OpenAI/Codex credentials are configured yet:
#   Welcome to Codex, OpenAI's command-line coding agent
#   Sign in with ChatGPT to use Codex as part of your paid plan
#   or connect an API key for usage-based billing
#   > 1. Sign in with ChatGPT
#     2. Sign in with Device Code
#     3. Provide your own API key
#   Press enter to continue
# Unlike the trust/update-available dialogs above, this one cannot be auto-dismissed --
# it requires a real human to actually complete OAuth or supply a real API key, which is
# squarely an operator task, not something this provider can or should fabricate. Before
# this was recognized, `initialize()`'s own wait_until_status(..., {IDLE, COMPLETED}, ...)
# had no way to ever succeed for an account with no credentials configured yet: the pane
# would sit at this exact, correctly-rendered screen -- process alive, output real, nothing
# actually broken -- but never reach IDLE/COMPLETED, so the 60s init timeout would always
# fire and CAO would tear the terminal down before an operator had any real chance to open
# the session and complete login themselves. Bottom-anchored (last 15 lines) requiring BOTH
# the menu text and the footer together, same shape as TRUST_PROMPT_PATTERN_V2 immediately
# above, to avoid a false match on this text surviving in scrollback from earlier output.
LOGIN_MENU_PATTERN = r"Sign in with ChatGPT"
LOGIN_MENU_FOOTER = TRUST_PROMPT_FOOTER

# Startup "Update available!" dialog. Codex shows this at startup when a newer
# release exists, with a numbered menu whose cursor default is option 1:
#   ✨ Update available! 0.142.5 -> 0.144.5
#   1. Update now (runs npm install -g @openai/codex)
#   2. Skip
#   3. Skip until next version
#   Press enter to continue
# A blind Enter would run a GLOBAL npm install that swaps the codex binary under
# every other running CAO worker. We suppress with -c check_for_update_on_startup=false
# at launch AND detect+dismiss with '3'+Enter as defense-in-depth.
# The two operands are version strings, so they are spelled out as [\w.+-]+ rather
# than \S+: `\s+\S+` leaves the separator/operand boundary re-guessable on the
# whitespace characters outside ASCII (e.g. U+00A0, which the TUI does use for
# padding), which reads as quadratic backtracking (CWE-1333). CPython's own \s/\S
# are Unicode-aware and never walked it; the explicit class is what the dialog
# actually contains either way.
UPDATE_DIALOG_PATTERN = r"Update available!\s+[\w.+-]+\s+->\s+[\w.+-]+"
UPDATE_DIALOG_MENU_PATTERN = r"Skip until next version"
STARTUP_PROMPT_BOTTOM_LINES = 15
# What Codex draws under the composer only after its folder-trust check: a status line with
# a path or the context left, or the 0.180 agents hint. A path can contain spaces and a
# warning can follow it. A path of one part must end its field, and "/mcp" is never one, so
# that "· /mcp to view" in a warning does not count. See _startup_is_complete.
STARTUP_COMPLETE_ROW_PATTERN = (
    r"·[ \t]+(?:~(?:[/ \t]|$)|/[^\s/]+/|/(?!mcp\b)[^\s/]*(?:[ \t]*(?:·|$)|[ \t]{2}))"
    r"|context left|\d{1,3}%\s+left|← for agents"
)
# How many times initialize()'s post-readiness check re-reads a frame that
# resolves to "transitional" (a header mid-redraw) before failing the start.
# 6 reads 0.5s apart give a redraw ~3s to complete -- generous for a TUI
# write, and small next to provider_init_timeout.
POST_READINESS_TRANSITIONAL_REREADS = 6
# The indent is horizontal whitespace only (possessive): with ``^\s*`` a
# MULTILINE search began an attempt at every line of a blank run and re-scanned
# the rest of the run from each (CWE-1333). Callers only ask whether it matches,
# and a bullet the old ``\s*`` reached from a blank line above is still found
# from its own line.
STARTUP_ACTIVITY_PATTERN = r"^[^\S\n]*+•[^\S\n]+\S"
# A turn's own structure, as opposed to a bare `•` bullet: the tree
# continuation under a tool row, the dim secondary row, and the error cell that
# ends a failed turn. Codex never draws any of these outside a turn, so unlike
# the bare bullet above they are unambiguous activity. Kept separate from
# TURN_ACTIVITY_PATTERN, which deliberately includes `•` because its callers
# are judging a frame that already has a submitted user message above it.
STARTUP_TURN_STRUCTURE_PATTERN = r"^[^\S\n]*[◦└■]"
# Codex's runtime approval prompt as actually rendered by codex-cli 0.147.0,
# verified against a live tmux capture (test/providers/fixtures/
# codex_approval_modal_raw.txt):
#
#     Would you like to run the following command?
#
#     Environment: local
#
#     $ mkdir -p /private/tmp/codex-work-567
#
#   › 1. Yes, proceed (y)
#     2. Yes, and don't ask again for commands that start with `mkdir -p ...` (p)
#     3. No, and tell Codex what to do differently (esc)
#
#     Press enter to confirm or esc to cancel
#
# It is NOT a box-drawn modal and carries no "[a] Accept"/"[d] Decline" keys: it
# is a numbered menu with a `›` selection cursor and a confirm footer.
#
# THE TITLE IS NOT THE HOOK. An earlier revision of this detector required one of
# three enumerated question titles inside a fixed-height bottom window, and both
# halves of that were wrong:
#
#   * The enumeration is incomplete, and cannot be completed. `strings` over the
#     0.147.0 native binary turns up at least two more approval titles driving the
#     same menu -- `Do you want to approve network access to "<host>"?` (emitted
#     when features.network_proxy is on, with its own `Yes, and allow this host in
#     ...` / `No, and block this host in the future` options) and `Approve app tool
#     call?` -- so any title list is a list of the variants someone happened to
#     have already seen.
#   * The fixed window fails OPEN. The command preview between the title and the
#     menu is the verbatim command, untruncated by the renderer, so a multi-line
#     heredoc pushes the title out of any fixed row budget; the detector then found
#     no title and returned IDLE for a hard-blocked pane, which is the dangerous
#     direction to be wrong in.
#
# So detection is structural and bottom-up instead -- see
# :func:`_has_approval_prompt_in_bottom`. These title patterns survive only as the
# permissive NEGATIVE gate in STARTUP_BLOCKING_INPUT_PATTERN below, where an extra
# match merely keeps the startup poll going and is therefore free; the network
# title is folded in there for the same reason. Nothing positive is classified off
# a title any more.
APPROVAL_PROMPT_PATTERN = (
    r"(?:Would you like to (?:run the following command"
    r"|make the following edits"
    r"|grant these permissions)\?"
    r"|Do you want to approve network access to)"
)
# The footer under a blocking list menu is OPTIONAL CORROBORATION, not an
# anchor: both list actions are unbindable (`tui.keymap.list.accept = []` --
# an empty list explicitly unbinds; config/src/tui_keymap.rs at rust-v0.147.0),
# and accept_cancel_hint_line (tui/src/bottom_pane/popup_consts.rs) renders one
# of FOUR shapes accordingly:
#   both bound     -> "Press <a> to confirm or <c> to cancel"
#   accept unbound -> "Press <c> to cancel"
#   cancel unbound -> "Press <a> to confirm"
#   both unbound   -> no footer line at all
# The approval overlay may append " or <k> to open thread"
# (approval_overlay.rs), which is also the WHOLE line when both list actions
# are unbound, and the generic popups (model picker) say "to go back" where
# the approval says "to cancel". So this pattern's job is only to recognise a
# footer line as part of the menu block wherever one is rendered.
#
# The key labels are emitted as separately styled spans -- the sentence is not
# one literal in the binary -- and a label is NOT a single token: a two-stroke
# chord such as "ctrl-x ctrl-s" renders via ShortcutHint::display_label() as
# `ctrl + x ctrl + s` (strokes joined by a space, modifiers by " + ";
# key_hint.rs). Worst legal label is a chord whose strokes each carry
# ctrl+shift+alt: 7 tokens per stroke, 14 in total, so a label is matched as
# 1-15 whitespace-separated tokens. The bound keeps a same-line prose sentence
# from bridging an unrelated "Press" to a distant "to confirm".
# Shared pickers in Codex's bottom pane (such as the Daybreak "Turn on Daybreak
# for your next request?" picker) draw "<key> select · <key> back" instead of the
# sentence, "enter select · esc back" by default (picker_hint_line_for_keymap in
# bottom_pane/popup_consts.rs). Keys come from the user's keymap: a label is one
# or two tokens ("back tab"), and a chord is two labels.
_PICKER_KEY_LABEL = r"(?<!\S)\S+(?:[^\S\n]\S+){0,3}"
APPROVAL_PROMPT_FOOTER = (
    r"(?:Press \S+(?:[^\S\n]+\S+){0,14} to (?:confirm|cancel|go back|open thread)\b"
    rf"|{_PICKER_KEY_LABEL}[^\S\n]+select[^\S\n]+·[^\S\n]+{_PICKER_KEY_LABEL}[^\S\n]+back\b)"
)
# One numbered menu option: "› 1. Yes, proceed (y)", "  2. No, ... (esc)". The
# selection cursor is optional here because it sits on exactly one option at a
# time and moves as the operator arrows around.
APPROVAL_MENU_OPTION_PATTERN = r"^[^\S\n]*(?:›[^\S\n]+)?\d+\.[^\S\n]+\S"
# The selected option with its cursor flush at column 0, which is where Codex
# draws every transcript gutter marker. This is the same left-margin argument
# _modal_line_content makes for the boxed modal: quoted or continuation prose is
# indented under its bullet, so a menu the model merely PASTED into its own reply
# carries its cursor at column >= 2 and fails this while a live one passes.
APPROVAL_MENU_CURSOR_PATTERN = r"^›[^\S\n]+\d+\.[^\S\n]+\S"
# A wrapped option's continuation row. ListSelectionView renders wrapped rows by
# default (SelectionRowDisplay::Wrapped, list_selection_view.rs at
# rust-v0.147.0), and word_wrap_line indents every continuation to the option
# TEXT column -- the width of the "{prefix} {n}. " gutter, so 5 columns for a
# single-digit menu and one more per extra digit (build_rows sets wrap_indent to
# the prefix width; wrap_standard_row feeds it to subsequent_indent). The
# question, command preview, and footer rows all sit at 2 columns of indent, so
# >= 5 columns directly under an option row is the menu's own wrapping, never
# new content. Only honoured while inside an option (see the below-anchor scan)
# -- indented prose elsewhere still disqualifies the block.
APPROVAL_MENU_CONTINUATION_PATTERN = r"^[^\S\n]{5,}\S"
# Minimum numbered options required above the footer. Two is the floor for a
# genuine approval (accept and decline); requiring specific option COPY instead
# would reintroduce exactly the enumeration fragility described above.
APPROVAL_MENU_MIN_OPTIONS = 2

# Codex's boxed command-approval modal:
#   ╭─ Command Approval Required ─╮
#   │ [a] Accept  [d] Decline     │
#   ╰─────────────────────────────╯
# WARNING: this copy is NOT emitted by codex-cli 0.147.0. `strings` over the
# vendored native binary finds zero occurrences of "Command Approval Required",
# "] Accept", or "] Decline" -- the live prompt is APPROVAL_PROMPT_PATTERN above.
# The two patterns are kept because this copy predates the numbered menu and is
# already load-bearing in STARTUP_BLOCKING_INPUT_PATTERN below, so dropping them
# would silently un-guard whichever older Codex builds still render it. Treat
# _has_approval_modal_in_bottom as legacy/defensive: APPROVAL_PROMPT_PATTERN is
# what fires on current Codex.
#
# Split into header and choice-key halves because the two paths that consume
# them need different strictness. The startup path (_has_startup_idle_composer)
# uses the permissive OR below as a NEGATIVE gate — any one token vetoes
# "ready", and a false veto merely keeps polling, so over-matching is free.
# get_status() uses them as a POSITIVE classifier where over-matching would
# strand a healthy pane in WAITING_USER_ANSWER, so it corroborates the two
# halves separately (see _has_approval_modal_in_bottom). Box-drawing characters
# are deliberately NOT required: the frame chrome has changed across Codex
# releases while this copy has not.
APPROVAL_MODAL_HEADER_PATTERN = r"Command Approval Required"
APPROVAL_MODAL_CHOICE_PATTERN = r"(?:\[[aA]\]\s+Accept\b|\[[dD]\]\s+Decline\b)"
# Box-drawing frame and padding stripped from a modal line before matching, so a
# framed line ("│ [a] Accept  [d] Decline     │") reduces to its text content.
# Stripped as a character SET from both ends, hence no ordering assumption about
# corner/edge glyphs. Light, heavy, and double variants are all covered because
# only light glyphs have been observed and the frame style is not contractual.
#
# ASCII frame characters (+ - |) are deliberately EXCLUDED. They are markdown
# table syntax, so including them would let a table the model wrote in its own
# reply ("| Command Approval Required |" / "| [a] Accept | [d] Decline |")
# reduce to the exact modal shape. No Codex release has been observed using
# ASCII frames, so that trade buys a hypothetical false negative at the cost of
# a plausible false positive.
#
# Note this set also strips leading whitespace, so an INDENTED plain-text quote
# reduces to the modal shape too. That look-alike is excluded positionally
# instead — see _has_approval_modal_in_bottom.
MODAL_FRAME_CHARS = "─│╭╮╰╯├┤━┃┏┓┗┛┣┫═║╔╗╚╝╠╣ \t"
# The same set minus padding, used to tell "this line began with box chrome"
# from "this line began with a prose indent".
MODAL_FRAME_GLYPHS = frozenset(MODAL_FRAME_CHARS) - frozenset(" \t")
STARTUP_BLOCKING_INPUT_PATTERN = (
    rf"(?:{APPROVAL_MODAL_HEADER_PATTERN}|{APPROVAL_MODAL_CHOICE_PATTERN}|"
    rf"{APPROVAL_PROMPT_PATTERN}|{APPROVAL_PROMPT_FOOTER}|{TRUST_PROMPT_FOOTER})"
)
STARTUP_IDLE_PLACEHOLDER_PATTERN = (
    rf"^\s*{IDLE_PROMPT_PATTERN}[^\S\n]+(?:"
    r"Explain this codebase|"
    r"Summarize recent commits|"
    r"Implement \{feature\}|"
    r"Find and fix a bug in @filename|"
    r"Write tests for @filename|"
    r"Improve documentation in @filename|"
    r"Run /review on my current changes|"
    r"Use /skills to list available skills|"
    r"Ask Codex to do anything"
    r")\s*$"
)

# Codex welcome banner indicating normal startup (no trust prompt)
CODEX_WELCOME_PATTERN = r"OpenAI Codex"


_BACKGROUND_TERMINALS_RE = re.compile(
    r"\s*\d+ background terminals? running · /ps to view · /stop to close\s*"
)


class _ComposerWithAmbiguousTail(str):
    """Preserve the display text while identifying the portion safe to match."""

    certain_prefix: str

    def __new__(cls, text: str, certain_prefix: str) -> "_ComposerWithAmbiguousTail":
        result = super().__new__(cls, text)
        result.certain_prefix = certain_prefix
        return result


def _tui_status_bar_start(lines: list[str]) -> Optional[int]:
    bottom = max(len(lines) - IDLE_PROMPT_TAIL_LINES, 0)
    for index in range(len(lines) - 1, bottom - 1, -1):
        if re.match(rf"^\s*{IDLE_PROMPT_PATTERN}", lines[index]) or not re.search(
            TUI_FOOTER_PATTERN, lines[index]
        ):
            continue
        previous = index - 1
        while previous >= bottom and index - previous <= 3 and not lines[previous].strip():
            previous -= 1
        if (
            previous >= bottom
            and index - previous <= 3
            and lines[previous].startswith("  ")
            and re.search(r"\?\s+for shortcuts", lines[index])
            and _find_bordered_idle_composer(lines, previous) is not None
        ):
            return previous
        if (
            previous >= bottom
            and index - previous <= 3
            and not re.match(rf"^\s*{IDLE_PROMPT_PATTERN}", lines[previous])
            and re.search(r"\?\s+for shortcuts", lines[index])
            and re.search(r"·\s+[~/]", lines[previous])
        ):
            # Text alone cannot distinguish a configurable status row from a
            # contiguous draft continuation. Preserve that entire draft; a
            # blank boundary before the candidate permits recognizing status
            # without depending on model names or spacing within the row.
            start = previous - 1
            while start >= 0 and lines[start].startswith("  ") and lines[start].strip():
                start -= 1
            if start < 0 or not re.match(rf"^\s*{IDLE_PROMPT_PATTERN}", lines[start]):
                return previous
        return index
    return None


def _include_background_notice(lines: list[str], start: int) -> int:
    """Include a notice only when a completion footer immediately precedes it."""
    notice = start - 1
    while notice >= 0 and not lines[notice].strip():
        notice -= 1
    if notice < 0 or not _BACKGROUND_TERMINALS_RE.fullmatch(lines[notice]):
        return start
    preceding = notice - 1
    while preceding >= 0 and not lines[preceding].strip():
        preceding -= 1
    # Bare clocks are ambiguous without the provider version here.
    if preceding >= 0 and _is_completion_footer(lines[preceding], BARE_CLOCK_FOOTER_VERSIONS[1]):
        return notice
    return start


def _composer_between_rules(lines: list[str]) -> Optional[str]:
    """Codex 0.177's box: the ``›`` row and its continuation between the last two rules.

    Below the lower rule there is only the status row, and the shortcuts hint
    while the box is empty: indented rows with a `` · ``. Between the rules,
    every row after the ``›`` row is an indented continuation. Anything else,
    such as an old turn between two rules with a prompt below them, is not this
    layout: None. Read first: on a half-empty pane the box is not in the last
    rows the footer scan looks at, and on a full one that scan would count the
    lower rule as draft text.
    """
    rules = [index for index, line in enumerate(lines) if re.fullmatch(r"─{3,}", line.strip())]
    below = [line for line in lines[rules[-1] + 1 :] if line.strip()] if rules else []
    if len(rules) < 2 or not 1 <= len(below) <= 2:
        return None
    if not all(re.match(r"  \S.* · ", line) for line in below):
        return None
    rows = [line for line in lines[rules[-2] + 1 : rules[-1]] if line.strip()]
    body = [line.strip() for line in rows]
    if not body or not re.match(IDLE_PROMPT_PATTERN, body[0]):
        return None
    if not all(row[:1].isspace() for row in rows[1:]):
        return None
    if re.match(STARTUP_IDLE_PLACEHOLDER_PATTERN, body[0]):
        return ""
    text = "\n".join([re.sub(rf"^{IDLE_PROMPT_PATTERN}\s*", "", body[0])] + body[1:]).strip()
    token = re.fullmatch(r"\[Pasted Content (\d+) chars\]", text)
    return ComposerPasteToken(text, int(token.group(1)), "chars") if token else text


def _find_bordered_idle_composer(lines: list[str], end: int) -> Optional[int]:
    """Find a bordered idle composer immediately above the given boundary."""
    lower = end - 1
    while lower >= 0 and not lines[lower].strip():
        lower -= 1

    if lower < 2:
        return None

    upper = lower - 2
    border = lines[lower].strip()

    if (
        re.fullmatch(r"─{3,}", border)
        and lines[upper].strip() == border
        and re.fullmatch(
            STARTUP_IDLE_PLACEHOLDER_PATTERN,
            lines[lower - 1],
        )
    ):
        return upper

    return None


def _compute_tui_footer_cutoff(all_lines: list) -> int:
    """Compute the character position where the TUI footer area starts.

    Scans backward from the last line to find the TUI footer status bar
    (matches TUI_FOOTER_PATTERN), then continues upward to include any
    blank lines and the suggestion hint line (› with text) that appear
    above the status bar as part of the footer area.

    Returns the character position in the joined text (``'\\n'.join(all_lines)``)
    where the footer starts. Returns ``len('\\n'.join(all_lines))`` if no
    footer is found.
    """
    footer_start_idx = _tui_status_bar_start(all_lines)
    if footer_start_idx is None:
        return len("\n".join(all_lines))

    # Newer Codex TUIs draw horizontal borders around the idle composer.
    # Require matching borders and a known placeholder to avoid consuming
    # arbitrary user messages or horizontal rules from the transcript.
    composer_start = _find_bordered_idle_composer(all_lines, footer_start_idx)
    if composer_start is not None:
        return len("\n".join(all_lines[: _include_background_notice(all_lines, composer_start)]))

    # Scan upward from the status bar to include blank lines and the
    # suggestion hint (› with text) that are part of the TUI footer chrome.
    crossed_continuation = False
    for j in range(footer_start_idx - 1, -1, -1):
        line = all_lines[j]
        if not line.strip():
            if not crossed_continuation:
                footer_start_idx = j
        elif re.match(rf"\s*{IDLE_PROMPT_PATTERN}", line):
            footer_start_idx = j
            # A notice without a preceding completion footer could be reply text.
            # This remains a visual heuristic: a reply can imitate both rows.
            footer_start_idx = _include_background_notice(all_lines, j)
            break
        elif line.startswith("  "):
            # Explore provisionally: these may be response rows during a
            # redraw. Only a prompt confirms that the intervening rows belong
            # to the composer; until then retain their original cutoff.
            crossed_continuation = True
            continue
        else:
            break

    return len("\n".join(all_lines[:footer_start_idx]))


def _is_pre_turn_startup_frame(clean_output: str) -> bool:
    """Return True when the frame shows a Codex that has never run a turn.

    Codex prints account and product notices into its startup chrome as
    ordinary bullets -- codex-cli 0.153 draws

        • You have 1 usage limit reset available. Run /usage to use one.

    between the welcome banner and the idle composer. Glyph-wise that is
    indistinguishable from a tool row or from the model's own reply, and both of
    the places that read a bullet got it wrong (#739): the startup readiness
    veto refused a pane sitting at its idle composer, so the startup handler
    could only end at its outer cap; and ``get_status`` took the "reply whose
    user marker was evicted" branch and answered COMPLETED for a worker that
    had never been given a task -- the dangerous direction, it tells the
    conductor the agent is free.

    The discriminator is the one the surrounding code already uses ("Only a
    terminal that has not had a turn shows the startup banner instead", in
    ``_status_of_frame``), and it is structural rather than a list of the notice
    copy somebody has happened to see: a turn cannot exist without a submitted
    user message, so a frame that still shows the welcome banner AND has no
    user cell above the TUI footer cutoff has had no turn, and every bullet on
    it is startup chrome. The cutoff is computed exactly as
    ``_status_of_frame`` computes it, so the composer's own placeholder row
    ("› Ask Codex to do anything", a USER_PREFIX_PATTERN match) is excluded by
    both and the two cannot disagree about whether a turn has started.

    Fails toward today's behaviour: a shell prompt glyph that USER_PREFIX_PATTERN
    happens to match, or a banner scrolled out of the buffer, returns False and
    leaves the old conservative readings in place.

    Anchored on BANNER_VERSION_PATTERN rather than the bare "OpenAI Codex"
    substring: a reply that merely quotes the product name (e.g. "I'm OpenAI
    Codex, here is...") would otherwise also read as pre-turn (#739 review).
    The versioned banner line ("OpenAI Codex (v0.153.2)") is startup chrome
    the model does not render into a reply.
    """
    if not re.search(BANNER_VERSION_PATTERN, clean_output):
        return False
    all_lines = clean_output.splitlines()
    if any(re.search(TUI_FOOTER_PATTERN, line) for line in all_lines[-IDLE_PROMPT_TAIL_LINES:]):
        cutoff = _compute_tui_footer_cutoff(all_lines)
    else:
        cutoff = len(clean_output)
    return not any(
        match.start() < cutoff
        for match in re.finditer(USER_PREFIX_PATTERN, clean_output, re.IGNORECASE | re.MULTILINE)
    )


def _banner_version(text: str) -> tuple[int, int, int]:
    """Return the release in the Codex startup banner, or (0, 0, 0) if none is drawn."""
    matches = re.findall(BANNER_VERSION_PATTERN, text)
    if not matches:
        return (0, 0, 0)
    major, minor, patch = (int(part) for part in matches[-1])
    return (major, minor, patch)


def _without_whitespace(text: str) -> str:
    """``text`` with every whitespace character removed."""
    return "".join(text.split())


def _find_config_rejection(clean_output: str) -> Optional[str]:
    """Return codex's config-rejection message from a pane capture, or None.

    Codex prints this and exits before any banner, so the pane text is the ONLY
    evidence of the failure that reaches CAO -- there is no exit status to read
    back through tmux.

    Codex prints the rejection as ONE logical line. Captured with
    ``get_history(join_wrapped=True)`` (``capture-pane -J``) it arrives as one
    row whatever the pane width, and that row is the message. A capture that
    still carries the pane's soft wraps (a backend without the flag, or a
    caller that did not ask for joined rows) is reassembled across the rows
    after the anchor instead. Such a reassembly is CONTEXT ONLY: tmux wraps at
    the exact pane column, so a word can be split (``cao_reviewer.confi`` /
    ``g.toml`` at CAO's default 220 columns), and the joiner cannot tell a
    split word from a space tmux trimmed at the row end. The operator-facing
    text therefore names the file from CAO's own data, not from this string
    (see CodexProvider._find_startup_config_error). Detection compares with all
    whitespace removed, so a wrap that lands inside the distinguishing phrase
    cannot hide the rejection either.

    Scans only the most recent launch attempt, not the whole scrollback: tmux
    retains history across restarts, so an old rejection from a previous
    launch can sit above a current, unrelated failure, and that stale
    rejection must not be reported as explaining a failure it did not cause.
    The scan is bounded to the rows at or after the last line matching
    LAUNCH_COMMAND_PATTERN (the `$ codex ...` CAO itself typed); a pane
    fragment with no visible launch line (e.g. captured mid-attempt) falls
    back to scanning everything, keeping the LAST match as before.

    The launch row also shows what this pane's shell prompt looks like: all of
    it before ``codex``. The prompt codex exits back to is normally prefixed
    (``op@devbox:~/repo$``), which a bare-glyph test does not recognise, so the
    message would otherwise absorb it (and anything typed after it). A row
    that starts with the launch row's prompt ends the message.
    """
    rows = [line.strip() for line in clean_output.splitlines() if line.strip()]
    prompt_prefix = ""
    for index in range(len(rows) - 1, -1, -1):
        launch = re.match(LAUNCH_COMMAND_PATTERN, rows[index])
        if launch:
            rows = rows[index:]
            prompt_prefix = launch.group("prompt").strip()
            break

    def ends_message(row: str) -> bool:
        if prompt_prefix and row.startswith(prompt_prefix):
            return True
        return re.match(SHELL_PROMPT_ONLY_PATTERN, row) is not None

    rejection = None
    for index, row in enumerate(rows):
        # Anchor on the row that OPENS the message, not on the row carrying the
        # distinguishing phrase: an unjoined pane wraps "cannot be used while"
        # and "contains legacy" onto different rows, so the phrase only exists
        # once the rows are rejoined.
        if not re.match(ERROR_PATTERN, row):
            continue
        message_rows = [row]
        for continuation in rows[index + 1 : index + CONFIG_ERROR_MESSAGE_ROWS]:
            # Stop at the prompt codex exits back to, so the operator-facing
            # string cannot absorb it or anything typed after it. On a joined
            # capture this stops at once: the whole message is the anchor row.
            if ends_message(continuation):
                break
            message_rows.append(continuation)
        joined = " ".join(message_rows)
        if _CONFIG_PROFILE_ERROR_COMPACT.search(_without_whitespace(joined)):
            rejection = joined
    return rejection


def _is_completion_footer(row: str, version: tuple[int, int, int]) -> bool:
    """Return True when ``row`` is the completion footer that ``version`` draws."""
    if not re.match(COMPLETION_FOOTER_PATTERN, row):
        return False
    stripped = row.strip()
    if stripped.startswith(("Worked for ", "done ")):
        return True
    low, high = BARE_CLOCK_FOOTER_VERSIONS
    return low <= version < high


def _turn_ended_with_footer(
    turn_text: str, version: tuple[int, int, int], *, from_user_message: bool
) -> bool:
    """Return True when the last row of the turn is its completion footer.

    ``turn_text`` runs to the composer, or to the end of a frame whose status
    bar is not drawn, so a composer row at the end is skipped. When the turn
    starts at the user message, a reply or tool row must come between the two:
    the lines of the user message can look like a footer ("09:00 · Standup").
    """
    rows = [line for line in turn_text.splitlines() if line.strip()]
    if len(rows) > 1 and re.match(rf"\s*{IDLE_PROMPT_PATTERN}", rows[-1]):
        rows = rows[:-1]
    if not rows or not _is_completion_footer(rows[-1], version):
        return False
    if not from_user_message:
        return True
    return any(re.match(TURN_ACTIVITY_PATTERN, row) for row in rows[1:-1])


def _find_terminal_content_refusal(turn_text: str) -> Optional[re.Match[str]]:
    """Return the last refusal cell, unless turn activity follows it."""
    matches = list(re.finditer(CONTENT_REFUSAL_CELL_PATTERN, turn_text, re.MULTILINE))
    if not matches:
        return None
    last = matches[-1]
    if re.search(TURN_ACTIVITY_PATTERN, turn_text[last.end() :], re.MULTILINE):
        return None
    return last


# The picker Codex draws after a Disabled refusal (chatwidget/turn_runtime.rs).
_DAYBREAK_PICKER_TITLE = "Turn on Daybreak for your next request?"
_DAYBREAK_PICKER_OPTIONS = ("1. Enable Daybreak", "2. Not now")


def _is_daybreak_picker_row(row: str) -> bool:
    """Whether ``row`` is a row of the Daybreak picker.

    A narrow pane wraps the title, and a frame read mid-draw can cut an option
    short, so a start of either counts: from "Turn on Daybreak", or from an
    option's number and period. A numbered draft in the composer doesn't.
    """
    text = " ".join(row.split())
    if text.startswith("Turn on Daybreak") and _DAYBREAK_PICKER_TITLE.startswith(text):
        return True
    if text.startswith("› "):
        text = text[2:]
    return len(text) >= 2 and any(option.startswith(text) for option in _DAYBREAK_PICKER_OPTIONS)


def _composer_under_refusal(clean_output: str) -> bool:
    """Whether the composer, and not the Daybreak picker, is drawn under the last refusal.

    A frame read mid-draw can end on the picker's title or first option, which
    also reads as a composer row. The echo above the refusal doesn't count.
    """
    matches = list(re.finditer(CONTENT_REFUSAL_CELL_PATTERN, clean_output, re.MULTILINE))
    if not matches:
        return False
    below = clean_output[matches[-1].end() :].splitlines()
    if any(_is_daybreak_picker_row(row) for row in below):
        return False
    return any(re.match(rf"[^\S\n]*{IDLE_PROMPT_PATTERN}", row) for row in below)


def _extract_content_refusal_cell(text: str, refusal_match: re.Match[str]) -> str:
    """Return the refusal cell: the ``ⓘ`` row and its indented rows, up to a
    blank row, the next column-0 row (a later notice) or the composer."""
    tail = text[refusal_match.start() :]
    idle_after = _strict_idle_prompt_start(tail)
    end_pos = idle_after if idle_after is not None else len(tail)
    first_nl = tail.find("\n", 0, end_pos)
    if first_nl != -1:
        next_cell = re.search(
            rf"^(?:[^\s]|[^\S\n]*+(?:{IDLE_PROMPT_PATTERN}|$))",
            tail[first_nl + 1 : end_pos],
            re.MULTILINE,
        )
        if next_cell is not None:
            end_pos = first_nl + 1 + next_cell.start()
    return tail[:end_pos].strip()


def _body_rows(text: str) -> list[str]:
    """Return rendered transcript rows without the composer/status chrome."""
    clean = strip_terminal_escapes(text).rstrip("\n")
    rows = clean.splitlines()
    tui_footer = any(re.search(TUI_FOOTER_PATTERN, row) for row in rows[-IDLE_PROMPT_TAIL_LINES:])
    composer_start = _find_bordered_idle_composer(rows, len(rows))

    if tui_footer:
        cutoff = _compute_tui_footer_cutoff(rows)
    elif composer_start is not None:
        cutoff = len("\n".join(rows[: _include_background_notice(rows, composer_start)]))
    else:
        # The status bar may be outside a resized viewport while the composer
        # remains visible. Exclude only a bottom prompt-like row; if it was
        # user text, losing that attribution makes the result conservative.
        composer_index = next(
            (
                index
                for index in range(
                    len(rows) - 1, max(-1, len(rows) - IDLE_PROMPT_TAIL_LINES - 1), -1
                )
                if re.match(rf"\s*{IDLE_PROMPT_PATTERN}", rows[index])
            ),
            None,
        )
        cutoff = len("\n".join(rows[:composer_index])) if composer_index is not None else len(clean)
    return [row.rstrip() for row in clean[:cutoff].splitlines()]


def _dispatched_echoes(rows: list[str], message: str) -> list[tuple[int, int]]:
    """Find full Codex user echoes, including soft-wrapped rows.

    The prompt glyph and Codex's two-cell continuation indent are presentation
    chrome. Spaces omitted at soft-wrap boundaries are restored from the
    expected logical line. Whitespace within physical rows and blank logical
    lines remain significant. Elided message content is rejected.
    """
    logical_lines = message.split("\n")
    candidates: list[tuple[int, int]] = []
    for start, row in enumerate(rows):
        match = re.match(r"^[^\S\n]*[›»][^\S\n]?", row)
        if not match:
            continue
        cursor = start
        ok = True
        for logical in logical_lines:
            if logical == "":
                if cursor >= len(rows) or rows[cursor].strip():
                    ok = False
                    break
                cursor += 1
                continue
            remaining = logical
            first = True
            while remaining:
                if cursor >= len(rows):
                    ok = False
                    break
                physical = rows[cursor]
                if first:
                    physical = physical[match.end() :]
                else:
                    # Codex uses two spaces for wrapped and subsequent lines.
                    physical = re.sub(r"^ {0,2}", "", physical, count=1)
                if not physical:
                    ok = False
                    break
                width = wcswidth(physical)
                if width < 0:
                    ok = False
                    break
                # Word wrapping can omit the separating spaces (and rendered
                # rows have already lost their right padding). Only restore
                # expected ASCII spaces at a continuation boundary, preferring
                # the exact match when those spaces are still visible. Never
                # skip text within a row or cross a logical newline this way.
                if not first and not remaining.startswith(physical):
                    remaining = remaining.lstrip(" ")
                # A wrapped row must be an exact prefix of the remaining
                # logical line. In particular, once the expected message ends,
                # the rendered row must end there too; accepting a row suffix
                # would let unrelated text disappear before a following footer.
                matched = remaining[: len(physical)]
                if matched != physical:
                    ok = False
                    break
                # Consume exactly the physical row. If it completes the
                # logical line, ``matched`` equals all of ``remaining``; a
                # trailing row suffix therefore cannot be silently swallowed.
                remaining = remaining[len(matched) :]
                cursor += 1
                first = False
            if not ok:
                break
        if ok:
            candidates.append((start, cursor))
    return candidates


def _toml_scalar(value: Any) -> str:
    """Serialize a Python scalar to a TOML literal for a ``-c key=<value>`` override.

    Strings become quoted TOML basic strings (backslash, quote, tab, CR, and newline escaped so
    tmux ``send_keys`` keeps the launch command on one line); bools become
    ``true``/``false``; ints and floats are emitted bare. Non-scalar values (dict/list/None) raise ``TypeError`` so a misconfigured profile fails fast. ``bool`` is checked
    before ``int`` because ``bool`` is a subclass of ``int`` in Python, so the
    order here is load-bearing — a flipped order would render ``True`` as ``1``.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if not isinstance(value, str):
        raise TypeError(
            "codexConfig values must be scalars (str, bool, int, or float); "
            f"got {type(value).__name__}"
        )
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\t", "\\t")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )
    return f'"{escaped}"'


# codexConfig keys are dotted CONFIG PATHS ("features.fast_mode") — dots are
# the path separator and intentional. MCP server names and env keys are single
# TOML BARE KEYS: a dot there would silently create a NESTED table
# (mcp_servers.my.srv.command → mcp_servers['my']['srv'], not
# mcp_servers['my.srv']), so codex would never find the server.
_CODEX_CONFIG_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
# One definition, shared with the mapping-time gate that isolates a name Codex
# cannot express, so the gate and this serializer cannot drift (the same shape
# already used for MiniMax's `_PLUGIN_SERVER_NAME`).
_CODEX_BARE_KEY_PATTERN = CODEX_BARE_KEY


def _validate_config_key(key: Any, *, source: str, allow_dots: bool = False) -> str:
    """Validate a key that is interpolated into a Codex ``-c`` override path.

    Spaces, ``=``, quotes, or control characters are rejected so a
    misconfigured profile fails fast with a clear error instead of silently
    emitting a malformed ``-c`` override (an unescaped quote or newline in the
    KEY half would corrupt the TOML the same way an unescaped value would).

    ``allow_dots=True`` permits dotted config paths (codexConfig keys like
    ``features.fast_mode``). MCP server names and env keys must be single
    TOML bare keys: a dot there would nest the entry under the wrong TOML
    table (see pattern comment above). ``source`` names the profile field
    for the error message.
    """
    if allow_dots:
        pattern = _CODEX_CONFIG_KEY_PATTERN
        expected = "a dotted config path over [A-Za-z0-9_.-] (e.g. 'features.fast_mode')"
    else:
        pattern = _CODEX_BARE_KEY_PATTERN
        expected = (
            "a single TOML bare key over [A-Za-z0-9_-] (no dots -- a dot "
            "would nest the entry under the wrong TOML table)"
        )
    # fullmatch, not match: with ``$`` alone, re.match accepts a TRAILING
    # newline ("srv\n" passes ^...$), which is exactly the bug class this
    # validation exists to close.
    if not isinstance(key, str) or not pattern.fullmatch(key):
        raise ValueError(f"Invalid {source} key {key!r}: must be {expected}")
    return key


def _toml_override(key: str, value: Any) -> str:
    """Build one ``key=<toml-scalar>`` Codex ``-c`` override, validating the key.

    Key validation is delegated to :func:`_validate_config_key`.
    Value-serialization failures from :func:`_toml_scalar` are re-raised with
    the offending key for context.
    """
    _validate_config_key(key, source="codexConfig", allow_dots=True)
    try:
        return f"{key}={_toml_scalar(value)}"
    except TypeError as exc:
        raise TypeError(f"codexConfig key '{key}': {exc}") from exc


def _composer_position(bottom_region: str) -> Optional[int]:
    """Offset of the idle composer in ``bottom_region``, or None when none is drawn.

    The composer has two signatures, the same two ``_has_startup_idle_composer``
    accepts: a bare prompt line (``›`` with nothing after it -- a dialog's own
    ``› 1. Yes, ...`` selector line does not qualify) or, from Codex 0.145, a
    known placeholder line with the TUI status footer somewhere below it. The
    LAST such line is the composer; earlier ones are history.
    """
    lines = bottom_region.split("\n")
    offsets: list[int] = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line) + 1
    composer: Optional[int] = None
    for index, line in enumerate(lines):
        if re.match(IDLE_PROMPT_STRICT_PATTERN, line):
            composer = offsets[index]
        elif re.match(STARTUP_IDLE_PLACEHOLDER_PATTERN, line) and any(
            re.search(TUI_FOOTER_PATTERN, later) for later in lines[index + 1 :]
        ):
            composer = offsets[index]
    return composer


def _live_startup_block(bottom_region: str) -> Optional[str]:
    """Name the startup state currently drawn lowest in the pane, if any.

    Returns ``"composer"`` (the idle composer), ``"trust"`` (workspace-trust
    dialog, three wordings), ``"update"`` (update-available dialog), ``"login"``
    (first-run sign-in menu), ``"transitional"`` (a recognised header is being
    drawn below everything else complete, so the frame is mid-redraw and no key
    is safe) or ``None``. ``_handle_trust_prompt`` and ``get_status`` both take
    exactly one decision per frame from this, so a frame cannot be "ready" to
    one and "waiting" to the other. ``"transitional"`` carries startup-only
    weight: it is a hold for the handler and for ``initialize()``'s checks, but
    ``get_status`` ignores it once initialization is over, because on a live
    terminal a lone header is the model quoting a startup phrase, not a modal
    (see the comment at ``get_status``'s startup check).

    THE COMPOSER IS A STATE, not a veto. Codex draws whatever is current LAST,
    and that holds for the composer as much as for a modal: an idle composer
    drawn below trust wording means the dialog has been answered and its text
    is history (the v0.130+ dialog leaves its option line in view for a while),
    and a header appearing below an idle composer means a modal is arriving and
    the composer is the stale thing. Testing the modal patterns without the
    composer in the ordering got both of those backwards -- status stayed
    WAITING on a dismissed prompt, and startup was declared ready under a
    modal mid-redraw (round-5 review of #731).

    THE RULE. Codex draws the active modal last, so of every recognised block
    whose signature sits in ``bottom_region`` the LOWEST one is on screen, and
    everything above it is copy left behind by a screen the TUI has already
    replaced. Each block is therefore located by the LAST occurrence of its
    signature, and the block with the greatest offset wins. Testing each
    signature on its own -- which is what the handler used to do, branch by
    branch -- fires on stale copy: v1 trust wording anywhere in scrollback
    pressed Enter into a live update dialog (default item: "Update now", a
    global npm install), and stale v2 trust wording borrowed a live login menu's
    footer and chose a sign-in method on the operator's behalf.

    THE FOOTER. "Press enter to continue" is shared by the v2 trust dialog, the
    update dialog and the login menu, so it cannot identify a block by itself.
    It belongs to whichever block it is drawn under, so a block that renders one
    (update, login, the v2 trust header) must be followed by a footer to count
    at all; the v1 wording carries its own numbered options and has never had
    one. The v3 trust header needs its own "enter continue · esc <cancel>" footer;
    a shared footer under a later login/update dialog must not make it live.
    The update dialog must additionally be followed by its numbered menu, as
    the update-dialog check has always required.

    Offsets are only comparable because every match comes from the same string.
    Callers pass the bottom window, never the whole capture: a live dialog is by
    definition in view, and widening the search only admits more stale copy.
    """

    def _last_start(pattern: str) -> Optional[int]:
        last: Optional[int] = None
        for match in re.finditer(pattern, bottom_region):
            last = match.start()
        return last

    footer_starts = [m.start() for m in re.finditer(TRUST_PROMPT_FOOTER, bottom_region)]
    footer_v3_starts = [m.start() for m in re.finditer(TRUST_PROMPT_FOOTER_V3, bottom_region)]

    def _footer_below(position: int, starts: list[int]) -> bool:
        return any(start > position for start in starts)

    candidates: Dict[str, int] = {}

    v1 = _last_start(TRUST_PROMPT_PATTERN)
    v2 = _last_start(TRUST_PROMPT_PATTERN_V2)
    v3 = _last_start(TRUST_PROMPT_PATTERN_V3)
    if v1 is not None or v2 is not None or v3 is not None:
        # One dialog can match both wordings (v0.130+ shows the v2 header over
        # the v1 option text), so trust is one block located by its lowest line.
        trust = max(position for position in (v1, v2, v3) if position is not None)
        trust_footers = footer_v3_starts if trust == v3 else footer_starts
        if (v1 is not None and trust != v3) or _footer_below(trust, trust_footers):
            candidates["trust"] = trust

    update = _last_start(UPDATE_DIALOG_PATTERN)
    if update is not None:
        menu_below = any(
            m.start() > update for m in re.finditer(UPDATE_DIALOG_MENU_PATTERN, bottom_region)
        )
        if menu_below and _footer_below(update, footer_starts):
            candidates["update"] = update

    login = _last_start(LOGIN_MENU_PATTERN)
    if login is not None and _footer_below(login, footer_starts):
        candidates["login"] = login

    composer = _composer_position(bottom_region)
    if composer is not None:
        candidates["composer"] = composer

    incomplete = [
        position
        for name, position in (("trust", v2), ("trust", v3), ("update", update), ("login", login))
        if position is not None and name not in candidates
    ]
    if not candidates:
        # A lone header with nothing complete anywhere is a modal being drawn,
        # not nothing: report it so no exit fires on this frame.
        return "transitional" if incomplete else None
    live = max(candidates, key=lambda name: candidates[name])

    # THE HALF-DRAWN BLOCK. A header that sits BELOW the winning block but is not
    # yet followed by the lines that would make it a block of its own (the
    # update menu, the shared footer) is a modal Codex is in the middle of
    # drawing, not stale copy: stale copy is above the live block by the rule
    # above. Naming the complete block above it "live" here would let the
    # handler send that block's key into the modal that is appearing under it
    # -- a bare Enter meant for an already-answered trust dialog landing on
    # "1. Update now" or a sign-in method (round-4 review of #731). So the
    # frame is reported as transitional: send nothing, keep every exit closed,
    # and read again. The outer cap bounds how long that can go on.
    live_position = candidates[live]
    if any(position > live_position for position in incomplete):
        return "transitional"
    return live


def _modal_line_content(line: str) -> Optional[str]:
    """Reduce one line to its modal text, or None if the line reads as prose.

    Strips frame glyphs and padding so ``"│ [a] Accept  [d] Decline   │"``
    reduces to ``"[a] Accept  [d] Decline"``. Returns None when the leading run
    removed was whitespace ONLY while being non-empty — i.e. the line is
    indented plain text.

    That indent test is the discriminator against the model quoting a modal
    transcript back in its own reply:

        • The terminal output showed:
            Command Approval Required
            [a] Accept  [d] Decline
          so it was waiting on approval.

    Those quoted lines reproduce the modal's per-line structure exactly, so
    line structure alone cannot separate them. Position can: Codex draws the
    modal box flush at the left margin, whereas quoted or continuation prose is
    indented under its bullet. So a leading run of frame glyphs is accepted, a
    leading run of spaces/tabs is not, and column 0 is accepted either way
    (an unframed modal would still start there).
    """
    content = line.strip(MODAL_FRAME_CHARS)
    if not content:
        return None
    lead = line[: len(line) - len(line.lstrip(MODAL_FRAME_CHARS))]
    if lead and not (MODAL_FRAME_GLYPHS & set(lead)):
        return None
    return content


def _is_frame_padding(line: str) -> bool:
    """Return True when ``line`` carries nothing but frame glyphs and padding.

    True of a box's top/bottom rule ("╰────╯"), of an empty interior row
    ("│      │"), and of a blank line (space is in ``MODAL_FRAME_CHARS``).
    """
    return not line.strip(MODAL_FRAME_CHARS)


def _is_chrome_only(line: str) -> bool:
    """Return True when ``line`` is frame or TUI chrome rather than content.

    The union of what may legitimately sit BELOW a live modal: the box's own
    closing rule and interior padding, blank filler, the empty composer line
    ("›" with nothing typed), and the status-bar footer. Anything else -- a
    prose bullet, a spinner, a typed draft -- is content, which means the
    modal is no longer the bottom of the pane.

    The empty-composer and footer cases are matched explicitly rather than
    folded into :func:`_is_frame_padding` because neither ``›`` nor the footer
    text reduces to empty under ``MODAL_FRAME_CHARS``.
    """
    if _is_frame_padding(line):
        return True
    if re.fullmatch(rf"\s*{IDLE_PROMPT_PATTERN}\s*", line):
        return True
    return re.search(TUI_FOOTER_PATTERN, line) is not None


def _is_transcript_marker(line: str) -> bool:
    """Return True when ``line`` opens a new transcript cell (``›`` user / ``•`` bullet).

    Used as the upward bound on the header search: Codex draws the modal as ONE
    cell, so a user line or an assistant bullet is a hard boundary that the box
    cannot span. This replaces a fixed line count, which could not express
    "same box" and therefore failed open on a modal taller than the window.
    """
    return bool(
        re.match(USER_PREFIX_PATTERN, line, re.IGNORECASE)
        or re.match(ASSISTANT_PREFIX_PATTERN, line, re.IGNORECASE)
    )


def _has_approval_modal_in_bottom(clean_output: str) -> bool:
    """Return True when Codex's boxed command-approval modal is active at the bottom.

    NOTE: this detects the LEGACY "Command Approval Required" / "[a] Accept"
    modal, which codex-cli 0.147.0 does not render — see
    APPROVAL_MODAL_HEADER_PATTERN's comment and
    :func:`_has_approval_prompt_in_bottom` for the copy that is live today.

    Anchored BOTTOM-UP on the last choice line, because the thing being tested
    is an invariant about the bottom of the pane, not about a region of it: a
    live modal blocks the TUI, so it must BE the bottom, with only frame rows
    and footer chrome after it. Four guards:

    1. **Anchor.** The LAST line that reduces to a choice key. Taking the last
       rather than the first is what lets an already-answered modal sitting in
       scrollback above a live one be ignored instead of vetoing it.
    2. **Nothing but chrome below the anchor.** See :func:`_is_chrome_only`.
       This subsumes the older spinner test (a spinner is not chrome) and also
       rejects a modal transcript the model quoted mid-reply, since the reply
       continues below the quote. It replaces "footer must NOT appear below",
       which would have false-negatived every real modal: with
       ``--no-alt-screen`` the footer renders at the bottom regardless.
    3. **Corroborating header above the anchor,** found by walking up and
       stopping at the first :func:`_is_transcript_marker` — the box is one
       transcript cell, so the header must be inside it. No fixed window, so an
       arbitrarily tall modal still resolves; previously a >15-line modal lost
       its header and failed open to COMPLETED.
    4. **Line structure and left-margin position.** Each half must own its line
       (header an exact match, choice line a prefix match) and sit at the box's
       margin rather than under a prose indent — see :func:`_modal_line_content`.

    Known residual: a framed modal quote that ENDS a reply, with only the empty
    composer and footer after it, satisfies all four guards and reads as live.
    Distinguishing it needs semantics this detector does not have; it costs a
    spurious WAITING_USER_ANSWER (work withheld) rather than a COMPLETED (work
    pasted into a blocked pane), which is the safe direction to be wrong in.
    """
    lines = clean_output.splitlines()

    choice_idx = None
    for index in range(len(lines) - 1, -1, -1):
        content = _modal_line_content(lines[index])
        if content is not None and re.match(APPROVAL_MODAL_CHOICE_PATTERN, content, re.IGNORECASE):
            choice_idx = index
            break
    if choice_idx is None:
        return False

    if not all(_is_chrome_only(line) for line in lines[choice_idx + 1 :]):
        return False

    for index in range(choice_idx - 1, -1, -1):
        line = lines[index]
        content = _modal_line_content(line)
        if content is not None and re.fullmatch(
            APPROVAL_MODAL_HEADER_PATTERN, content, re.IGNORECASE
        ):
            return True
        if _is_transcript_marker(line):
            return False
    return False


def _has_approval_prompt_in_bottom(clean_output: str) -> bool:
    """Return True when Codex's runtime approval prompt is active at the bottom.

    This is the prompt codex-cli 0.147.0 actually renders (verified against three
    live captures). Detection is STRUCTURAL and bottom-up — the numbered menu
    itself, not the question title and not the footer — because none of the
    alternatives can be relied on: the title list cannot be completed, a fixed
    row budget fails open on a long command preview (see
    APPROVAL_PROMPT_PATTERN), and the footer is absent entirely when the list
    actions are unbound (`tui.keymap.list.accept = []` renders the same blocking
    menu with only "Press esc to cancel", or with no footer line at all — see
    APPROVAL_PROMPT_FOOTER).

    Three guards, in the order they are cheapest to refute:

    1. **Menu-cursor anchor.** The LAST line whose selection cursor sits flush
       at column 0 (APPROVAL_MENU_CURSOR_PATTERN). Taking the last, not the
       first, lets an already-answered prompt in scrollback be ignored rather
       than shadow a live one below it. Column 0 is where Codex draws every
       transcript gutter marker, so quoted or continuation prose — a menu the
       model merely PASTED into a reply — carries its cursor at column >= 2 and
       fails this.
    2. **Nothing below the anchor but the rest of the menu block**: the
       remaining (non-cursor) option rows — each an option-start row plus any
       wrapped continuation rows at the option text column
       (APPROVAL_MENU_CONTINUATION_PATTERN; the renderer wraps long options by
       default, so a narrow pane splits one option across lines) — at most one
       footer hint in any of its rendered forms, and chrome
       (:func:`_is_chrome_only`, shared with the boxed-modal detector).
       Continuations are honoured only while inside an option; indented prose
       after the footer or after blank filler still disqualifies. A live
       prompt blocks the TUI, so its menu must BE the bottom of the pane. This
       is the guard that rejects an ordinary COMPLETED reply which quotes the
       menu while a live composer and more prose sit underneath — the sticky
       WAITING_USER_ANSWER that case used to latch would wedge a ready worker.
    3. **Menu size.** At least APPROVAL_MENU_MIN_OPTIONS option-START rows
       counted contiguously around the anchor, stepping over wrapped
       continuation rows (a genuine approval always offers accept and
       decline). Contiguity matters: counting across the question or the
       command preview would let a numbered list INSIDE a quoted command
       inflate the tally.

    Deliberately NOT required: any particular question title, any particular
    option copy, and the footer. The footer, when present in any of its four
    rendered shapes, is accepted as part of the block; its absence proves
    nothing because unbinding the accept action removes it while the menu still
    blocks. Firing on Codex's other blocking numbered menus (the model picker,
    for one) is correct rather than tolerated — those panes are equally blocked
    on a keystroke, and WAITING_USER_ANSWER is the right answer for them too.

    Residual risks, disclosed:

    - The column-0 cursor test is what separates a live menu from one pasted
      into a reply, so a future renderer that indents the cursor would fail
      open to IDLE. The live captures in test/providers/fixtures/
      (codex_approval_{modal,edits,long_preview}_raw.txt) pin the current
      rendering against that.
    - A USER message that is itself a numbered list ("1. foo\\n2. bar") renders
      with the same column-0 gutter marker ("› 1. foo" over "  2. bar"), so if
      it is the last transcript cell with only the idle composer below — codex
      interrupted before replying, say — it now reads WAITING rather than IDLE.
      That errs toward withholding work, never toward pasting into a blocked
      pane, and clears as soon as codex renders any activity below the cell.
      The footer-anchored version rejected this shape, but only by failing open
      to IDLE on every unbound-keymap approval, which is the dangerous
      direction to be wrong in.
    """
    lines = clean_output.splitlines()

    anchor = None
    for index in range(len(lines) - 1, -1, -1):
        if re.match(APPROVAL_MENU_CURSOR_PATTERN, lines[index]):
            anchor = index
            break
    if anchor is None:
        return False

    options = 1  # the anchor row
    footer_seen = False
    in_option = True  # the anchor row itself may wrap onto the next line
    for line in lines[anchor + 1 :]:
        if not footer_seen and re.match(APPROVAL_MENU_OPTION_PATTERN, line):
            options += 1
            in_option = True
            continue
        if in_option and re.match(APPROVAL_MENU_CONTINUATION_PATTERN, line):
            continue
        if not footer_seen and re.search(APPROVAL_PROMPT_FOOTER, line):
            footer_seen = True
            in_option = False
            continue
        if _is_chrome_only(line):
            in_option = False
            continue
        return False

    for index in range(anchor - 1, -1, -1):
        line = lines[index]
        if re.match(APPROVAL_MENU_OPTION_PATTERN, line):
            options += 1
            continue
        if re.match(APPROVAL_MENU_CONTINUATION_PATTERN, line):
            # Walking up, a continuation belongs to the option row above it;
            # step over it and let that row (or anything else) decide.
            continue
        break

    return options >= APPROVAL_MENU_MIN_OPTIONS


def _has_startup_idle_composer(clean_output: str) -> bool:
    """Return True when the bottom of the pane shows Codex's idle composer."""
    all_lines = clean_output.splitlines()
    tail_lines = all_lines[-STARTUP_PROMPT_BOTTOM_LINES:]
    tail_output = "\n".join(tail_lines)

    # The activity veto. A live spinner and a turn's tree/error rows are
    # unambiguous and always veto. A bare `•` bullet is not: on a frame that has
    # had no turn it is the account notice Codex prints into its startup chrome,
    # and vetoing on it meant the startup handler could never return "settled"
    # for such an account (#739). See _is_pre_turn_startup_frame.
    if re.search(TUI_PROGRESS_PATTERN, tail_output, re.MULTILINE):
        return False
    if re.search(STARTUP_TURN_STRUCTURE_PATTERN, tail_output, re.MULTILINE):
        return False
    if re.search(STARTUP_ACTIVITY_PATTERN, tail_output, re.MULTILINE) and not (
        _is_pre_turn_startup_frame(clean_output)
    ):
        return False
    if re.search(WAITING_PROMPT_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE):
        return False
    if re.search(STARTUP_BLOCKING_INPUT_PATTERN, tail_output, re.IGNORECASE):
        return False

    legacy_tail = all_lines[-IDLE_PROMPT_TAIL_LINES:]
    if any(re.match(IDLE_PROMPT_STRICT_PATTERN, line) for line in legacy_tail):
        return True

    # Codex 0.145 renders placeholder text inside the idle composer instead of
    # an empty prompt. Match only known placeholder copy and require its status
    # footer below it so typed drafts and ordinary output are not treated as ready.
    for index in range(len(tail_lines) - 1, -1, -1):
        if re.match(STARTUP_IDLE_PLACEHOLDER_PATTERN, tail_lines[index]):
            return any(re.search(TUI_FOOTER_PATTERN, line) for line in tail_lines[index + 1 :])
    return False


def _startup_is_complete(clean_output: str) -> bool:
    """Whether the frame shows that Codex is past the point where it asks for folder trust.

    An idle composer does not show it. Codex 0.180 draws a composer with a lone
    "? for shortcuts" under it, and only then the trust dialog: under 1 s later on an
    idle host, and over 6 s later on a loaded one. After that point it adds a
    "permissions:" row to the banner (``--yolo`` only) and STARTUP_COMPLETE_ROW_PATTERN
    under the composer. One of those is required, so an unknown layout, or a warning next
    to the hint, reads as not complete.
    """
    bottom_region = "\n".join(clean_output.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
    if re.search(r"^[│ \t]*permissions:[ \t]+\S", bottom_region, re.MULTILINE):
        return True
    composer = _composer_position(bottom_region)
    if composer is None:
        return False
    below = bottom_region[composer:].partition("\n")[2]
    return re.search(STARTUP_COMPLETE_ROW_PATTERN, below, re.MULTILINE) is not None


def _find_assistant_marker(text: str) -> Optional[re.Match[str]]:
    """Find the first ASSISTANT_PREFIX_PATTERN match in ``text`` whose line
    is not an MCP tool-call marker.

    Codex emits ``• Called <server>.<tool>(...)`` when invoking an MCP tool;
    that bullet matches ASSISTANT_PREFIX_PATTERN but is followed by tool
    output, not the model's reply. Anchoring on it would conflate tool
    output with the model response (status: false COMPLETED;
    extraction: skill-body leak).
    """
    for m in re.finditer(ASSISTANT_PREFIX_PATTERN, text, re.IGNORECASE | re.MULTILINE):
        line_end = text.find("\n", m.start())
        if line_end == -1:
            line_end = len(text)
        line = text[m.start() : line_end]
        if re.match(MCP_TOOL_CALL_PATTERN, line):
            continue
        return m
    return None


def _activity_cell_tree_row_end(cell_tail: str) -> Optional[int]:
    """Return where the ``└`` row of an activity cell ends, or None if it has none.

    ``cell_tail`` is what follows the summary row, starting at the newline
    that ends it. Between the summary and its ``└`` row there may be ``│``
    rows of a multi-line command, and the rest of a row that tmux cut at the
    pane width: a row that starts in column 0 or 1, is not blank and is not a
    bullet. Any other row means the summary has no tree row. See
    _find_response_marker.

    The rows are walked one at a time and each is looked at once, so the cost
    is linear in the length of the text. A single regex for this needs a
    repeat inside a repeat, which is the shape that can backtrack.
    """
    if not cell_tail.startswith("\n"):
        return None
    position = 1
    while position <= len(cell_tail):
        newline = cell_tail.find("\n", position)
        row_end = len(cell_tail) if newline == -1 else newline
        row = cell_tail[position:row_end]
        content = row.lstrip()
        if content.startswith("└"):
            return row_end if newline == -1 else row_end + 1
        is_command_row = content.startswith("│")
        is_cut_row = bool(content) and len(row) - len(content) <= 1 and content[0] != "•"
        if not (is_command_row or is_cut_row):
            return None
        position = row_end + 1
    return None


def _find_response_marker(text: str) -> Optional[re.Match[str]]:
    """Find the first model-reply marker after a structural activity prelude.

    Codex draws each activity cell and the model's reply as a ``•`` row at
    column 0. Under the summary of a command or a file-exploration cell
    (``Ran``, ``Exited``, ``Explored``) it draws a ``└`` tree row straight
    away, even for a command that prints nothing (``└ (no output)``); a
    multi-line command has ``│`` rows between the two. The reply is its own
    column-0 cell below the last activity cell, and everything the model
    writes in it, bullets included, is indented (captures of 0.171.0 in
    test/providers/fixtures/codex_541_*.txt, issue #541; the ``│`` rows are in
    codex_approval_long_preview_raw.txt).

    So only a column-0 ``•`` whose next row is that tree row counts as an
    activity cell, and the reply starts at the first column-0 marker after the
    last such cell. One cell is enough: before #541 two were required, and a
    turn with a single command returned Codex's opening line, the cell and the
    reply together.

    One kind of row may sit between the summary and its tree row without
    being Codex's: when the pane gets narrower after Codex drew a long row,
    tmux cuts that row at the new width and a capture returns the rest as a
    row of its own. Codex indents every row it draws under a summary by two
    columns or more, so a row that starts in column 0 or 1 there is read as
    such a rest, and the cell still counts. This holds for every Codex
    capture in test/providers/fixtures; a release that drew its own rows
    there would have them read as a rest. A rest that starts with two or more
    spaces (the row was cut in front of them) is not recognized, and that
    cell is not counted.

    An indented ``•`` is never a cell and never the start of the reply once a
    cell has been seen: it is a bullet inside the reply, or a line of command
    output. A ``└`` further down a reply (a file tree the model drew, a quoted
    cell) does not make that reply an activity cell either.

    Three cases are not cut, because the layout alone cannot decide them:

    - Compact bullet groups with no ``└`` row are preserved whole. They look
      the same as a reply made of several bullets.
    - A cell that has no ``└`` row is not counted. The one known kind is a
      one-file edit, drawn as ``• Edited <file> (+1 -1)`` with the diff rows
      under it (codex_approval_edits_raw.txt, 0.147.0, waiting for approval).
      A turn whose last activity is such an edit returns that row and its
      diff in front of the reply, and everything above them too when no
      counted cell comes first.
    - When the last cell is the last column-0 marker, the text is preserved
      whole unless there are two or more cells and plain prose follows the
      last one. A single tree-formatted group at the end may be the reply
      itself.

    English verbs such as ``Read`` or ``Called`` are deliberately not matched.
    """

    def line_end(start: int) -> int:
        newline = text.find("\n", start)
        return len(text) if newline == -1 else newline

    matches = []
    for match in re.finditer(ASSISTANT_PREFIX_PATTERN, text, re.IGNORECASE | re.MULTILINE):
        if not re.match(MCP_TOOL_CALL_PATTERN, text[match.start() : line_end(match.start())]):
            matches.append(match)

    if not matches:
        return None

    # Markers that start a cell: no indentation in front of them.
    top_level = [match for match in matches if not text[match.start()].isspace()]

    complete_cells = []
    prose_start = None
    for index, match in enumerate(top_level):
        next_start = top_level[index + 1].start() if index + 1 < len(top_level) else len(text)
        cell_tail = text[line_end(match.start()) : next_start]
        tree_row_end = (
            _activity_cell_tree_row_end(cell_tail) if text[match.start()] == "•" else None
        )
        contains_mcp_call = re.search(MCP_TOOL_CALL_PATTERN, cell_tail, re.MULTILINE)
        if tree_row_end is not None and not contains_mcp_call:
            complete_cells.append(index)
            if index == len(top_level) - 1:
                remaining = cell_tail[tree_row_end:]
                separator = re.search(r"^[^\S\n]*\n", remaining, re.MULTILINE)
                following = re.search(r"\S", remaining[separator.end() :]) if separator else None
                if separator and following:
                    candidate = (
                        line_end(match.start()) + tree_row_end + separator.end() + following.start()
                    )
                    if text[candidate] != "›":
                        prose_start = candidate

    if complete_cells:
        last_cell = complete_cells[-1]
        if last_cell + 1 < len(top_level):
            return top_level[last_cell + 1]
        if len(complete_cells) >= 2 and prose_start is not None:
            return re.compile("").match(text, prose_start)

    return matches[0]


class ProviderError(Exception):
    """Exception raised for provider-specific errors."""

    pass


class CodexProvider(BaseProvider):
    """Provider for Codex CLI tool integration."""

    @classmethod
    def honors_model(
        cls,
        agent_profile: Optional[str],
        profile: Optional["AgentProfile"],
        requested_model: Optional[str],
    ) -> bool:
        return True

    @classmethod
    def honors_effort(
        cls,
        agent_profile: Optional[str],
        profile: Optional["AgentProfile"],
    ) -> bool:
        # codexConfig.model_reasoning_effort is emitted as a -c override.
        return True

    # Codex redraws its inline TUI in place. The append-only pipe-pane stream
    # therefore retains transient progress frames (notably MCP startup) after
    # they have been erased from the visible terminal. Route status detection
    # through StatusMonitor's pyte-composited viewport so get_status() sees only
    # the live frame rather than stale redraw history.
    supports_screen_detection = True
    detects_task_refusal_from_screen = True

    # The raw stream of a working Codex turn can parse as IDLE (see the base
    # class), so the poller re-check reads the screen as well.
    status_recheck_uses_screen = True

    # Codex is the provider the mid-burst probe exists for: 0.153 redraws its
    # spinner about once a second for the whole turn, so the screen never goes
    # quiescent and the rising edge composites before the spinner draws. Opting
    # in is safe because this detector is a pure function of the frame —
    # get_status() reads patterns and returns, it commits no turn bookkeeping
    # (it only caches when it last read the pane command) — so a probed frame
    # the monitor discards leaves nothing behind.
    supports_midburst_processing_probe = True

    def __init__(
        self,
        terminal_id: str,
        session_name: str,
        window_name: str,
        agent_profile: Optional[str] = None,
        allowed_tools: Optional[list] = None,
        skill_prompt: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ):
        """Initialize provider state."""
        super().__init__(terminal_id, session_name, window_name, allowed_tools, skill_prompt)
        self._initialized = False
        self._agent_profile = agent_profile
        # The codex `--profile <name>` the last _build_codex_command() launched
        # with, or None for a --yolo launch. Read by _find_startup_config_error()
        # so the operator is told which $CODEX_HOME/<name>.config.toml to create
        # from CAO's own data rather than from pane text the terminal may have
        # wrapped mid-path (#967).
        self._launched_codex_profile: Optional[str] = None
        # workspace_trust_auto_accept of the profile the last _build_codex_command()
        # launched with.
        self._profile_trust_auto_accept: Optional[bool] = None
        # Whether CAO may accept the trust dialog of this launch. initialize() decides it
        # once, from the server setting and the profile.
        self._may_accept_trust = True
        # True from initialize() until startup is seen to be complete, and only when CAO may
        # not accept the dialog. See _hold_ready_status.
        self._trust_check_pending = False
        # Explicit per-call override for profile.model, see _build_codex_command.
        self._model = model
        # A decided effort for this launch only (#1068 C, #1083): the launch plan's
        # effort, merged into codexConfig as model_reasoning_effort. Never written
        # back to the profile.
        self._effort = effort
        # The release in the startup banner, and whether it ends each turn with
        # COMPLETION_FOOTER_PATTERN. initialize() sets both. A provider rebuilt
        # after a cao-server restart does not run initialize(), and keeps the
        # older rules.
        self._codex_version: tuple[int, int, int] = (0, 0, 0)
        self._ends_turns_with_footer = False
        # The cached result of the exit check (see _exited_to_shell).
        self._exit_checked_at: Optional[float] = None
        self._exited = False
        # Set by initialize() once the codex command has been sent. Before that
        # the pane IS the shell by construction, so a ready-looking frame (a
        # `❯` prompt theme reads as an idle composer) must not be vetoed into
        # ERROR by the pane command (#1018 review, P3-2).
        self._launched = False
        # Dispatch attribution is provider-local and intentionally ephemeral.
        # Screen parsing only reads snapshots; lifecycle hooks own mutations.
        self._dispatch_lock = threading.Lock()
        self._logical_dispatch_id = 0
        self._buffer_epoch: Optional[int] = None
        self._dispatch_message: Optional[str] = None
        self._pre_dispatch_body: Optional[tuple[str, ...]] = None
        self._attribution_available = False
        # Whether the read taken before this dispatch shows a refusal; None
        # until that read is in.
        self._refusal_before: Optional[bool] = None

    @property
    def blocks_orchestrated_input_while_waiting_user_answer(self) -> bool:
        """The first-run login/auth menu consumes pasted text as a menu selection.

        Now that ``initialize()`` accepts ``WAITING_USER_ANSWER`` as a successful init
        outcome (for a credential-less account parked on the login menu), an assign/handoff
        launch that lands there must not have its orchestrated task text pasted into the
        live menu -- it would be read as an option selection, not delivered as a task.
        Opting in (matching hermes.py/antigravity_cli.py) makes terminal_service's send_input
        guard hold orchestrated delivery until the prompt clears, while still allowing an
        explicit answer_user_prompt call through.
        """
        return True

    def _developer_instructions_file_path(self) -> Path:
        """Path of this terminal's developer_instructions temp file.

        Single source of truth for the path -- both `_build_codex_command` (which
        writes it) and `cleanup` (which removes it) call this instead of each
        re-deriving the same `CAO_HOME_DIR / "tmp" / f"{...}.codex_developer_instructions"`
        expression independently, which would let the two silently drift apart.
        """
        return CAO_HOME_DIR / "tmp" / f"{self.terminal_id}.codex_developer_instructions"

    def notify_status_buffer_reset(self, epoch: int) -> None:
        """Invalidate screen attribution when the monitor begins a new buffer."""
        with self._dispatch_lock:
            self._buffer_epoch = epoch
            self._dispatch_message = None
            self._pre_dispatch_body = None
            self._attribution_available = False
            self._refusal_before = None

    def mark_input_received(self) -> None:
        """Start a logical dispatch and reset stale-screen attribution."""
        super().mark_input_received()
        with self._dispatch_lock:
            self._logical_dispatch_id += 1
            self._dispatch_message = None
            self._pre_dispatch_body = None
            self._attribution_available = False
            self._refusal_before = None

    def mark_redelivery_received(self) -> None:
        """Start another delivery attempt without changing the logical ID."""
        super().mark_input_received()
        with self._dispatch_lock:
            self._dispatch_message = None
            self._pre_dispatch_body = None
            self._attribution_available = False
            self._refusal_before = None

    def record_dispatched_message(self, message: str) -> None:
        """Record the effective dispatch and a pre-send rendered baseline."""
        if not self._ends_turns_with_footer:
            return
        with self._dispatch_lock:
            dispatch_id = self._logical_dispatch_id
            epoch = self._buffer_epoch
            self._dispatch_message = None
            self._pre_dispatch_body = None
            self._attribution_available = False
            self._refusal_before = None
        try:
            baseline_text = get_backend().get_history(
                self.session_name,
                self.window_name,
                strip_escapes=True,
                visible_only=True,
            )
            baseline = tuple(_body_rows(baseline_text))
            # From the whole capture: its body can come out short mid-redraw.
            refusal_before = (
                re.search(CONTENT_REFUSAL_CELL_PATTERN, baseline_text, re.MULTILINE) is not None
                if baseline_text.strip()
                else None
            )
        except Exception:
            logger.debug("Could not capture Codex pre-dispatch baseline", exc_info=True)
            return
        with self._dispatch_lock:
            if dispatch_id != self._logical_dispatch_id or epoch != self._buffer_epoch:
                return
            self._dispatch_message = message
            self._pre_dispatch_body = baseline
            self._attribution_available = True
            self._refusal_before = refusal_before

    def _current_dispatch_echo_end(self, output: str) -> Optional[int]:
        """Return the end row of a fresh, complete echo for this dispatch."""
        with self._dispatch_lock:
            if not self._attribution_available or not self._dispatch_message:
                return None
            message = self._dispatch_message
            baseline = self._pre_dispatch_body
            dispatch_id = self._logical_dispatch_id
        if baseline is None:
            return None
        rows = _body_rows(output)
        if tuple(rows) == baseline:
            return None
        echoes = _dispatched_echoes(rows, message)
        if not echoes:
            return None
        baseline_echoes = _dispatched_echoes(list(baseline), message)
        if baseline_echoes:
            # Map the old footer into this capture before comparing locations.
            # Pane scroll and resize change row numbers, so baseline coordinates
            # are never meaningful in the current frame.
            prior_end = baseline_echoes[-1][1]
            prior_footer = next(
                (
                    i
                    for i in range(prior_end, len(baseline))
                    if _is_completion_footer(baseline[i], self._codex_version)
                ),
                None,
            )
            mapped_footer = (
                self._map_baseline_row(baseline, rows, prior_footer)
                if prior_footer is not None
                else None
            )
            if mapped_footer is None:
                return None
            current_echoes = [item for item in echoes if item[0] > mapped_footer]
        else:
            current_echoes = echoes
        if len(current_echoes) != 1:
            return None
        _, echo_end = current_echoes[0]
        with self._dispatch_lock:
            current = (
                dispatch_id == self._logical_dispatch_id
                and self._attribution_available
                and self._dispatch_message == message
            )
        return echo_end if current else None

    def _map_baseline_row(
        self, baseline: tuple[str, ...], current: list[str], index: int
    ) -> Optional[int]:
        """Map a row only when its strongest exact context has one location.

        SequenceMatcher chooses one alignment among possible alignments; that
        choice alone is not evidence that a repeated footer belongs to the same
        historical occurrence. Grow a local exact context around the row and
        reject ties at the strongest context length.
        """
        best_candidates = []
        for radius in range(0, min(len(baseline), len(current))):
            start = max(0, index - radius)
            end = min(len(baseline), index + radius + 1)
            context = list(baseline[start:end])
            candidates = [
                offset + index - start
                for offset in range(len(current) - len(context) + 1)
                if current[offset : offset + len(context)] == context
            ]
            if candidates:
                best_candidates = candidates
        return best_candidates[0] if len(best_candidates) == 1 else None

    def _has_dispatch_attribution(self) -> bool:
        """Whether a successful baseline was installed for the current send."""
        with self._dispatch_lock:
            return self._attribution_available and self._dispatch_message is not None

    def _empty_current_dispatch(self, output: str) -> bool:
        """Return whether output proves the attributed dispatch ended empty."""
        echo_end = self._current_dispatch_echo_end(output)
        if echo_end is None:
            return False
        rows = _body_rows(output)
        tail = rows[echo_end:]
        while tail and not tail[-1].strip():
            tail.pop()
        if not tail or not _is_completion_footer(tail[-1], self._codex_version):
            return False
        return not any(row.strip() for row in tail[:-1])

    def _build_codex_command(self) -> str:
        """Build Codex command with agent profile if provided.

        Returns properly escaped shell command string that can be safely sent via tmux.
        Uses codex's -c developer_instructions flag to inject agent system prompts.
        """
        # --yolo (alias for --dangerously-bypass-approvals-and-sandbox)
        # is the default because CAO runs codex non-interactively in tmux
        # where approval prompts would block handoff/assign. Profiles can
        # opt out via `codexProfile` (names a $CODEX_HOME/<name>.config.toml
        # file, NOT a [profiles.<name>] table inside config.toml -- codex
        # rejects --profile outright when that legacy table is present, #967),
        # unless unrestricted allowed tools are enabled.
        # In practice, allowed_tools containing "*" is treated as yolo mode
        # and overrides codexProfile in the same way as an explicit yolo launch.
        yolo = bool(self._allowed_tools and "*" in self._allowed_tools)

        profile = None
        if self._agent_profile is not None:
            try:
                profile, source = agent_profiles.load_launch_profile(self._agent_profile)
                if source == agent_profiles.ProfileSource.INSTALLED:
                    profile = _with_plugin_mcp(profile, "codex")
            except Exception as e:
                raise ProviderError(f"Failed to load agent profile '{self._agent_profile}': {e}")

        validate_profile_context("codex", profile)
        self._profile_trust_auto_accept = profile.workspace_trust_auto_accept if profile else None
        self._launched_codex_profile = None
        if profile and profile.codexProfile and not yolo:
            self._launched_codex_profile = profile.codexProfile
            command_parts = ["codex", "--profile", profile.codexProfile]
        else:
            if profile and profile.codexProfile:
                # The operator asked for containment and is not getting it. Naming a
                # codexProfile is the ONLY way to keep Codex's sandbox and approval
                # policy in effect under CAO, and allowed_tools containing "*"
                # discards it. Silently dropping an explicit safety setting is worse
                # than not offering one, so say so at the point it happens (#707).
                logger.warning(
                    "Terminal %s: profile '%s' sets codexProfile=%r, but allowed_tools "
                    "contains '*', which forces --yolo and discards it. This worker "
                    "runs with Codex approvals AND sandbox bypassed. Remove '*' from "
                    "allowed_tools to keep codexProfile in effect.",
                    self.terminal_id,
                    self._agent_profile,
                    profile.codexProfile,
                )
            else:
                # --yolo is --dangerously-bypass-approvals-and-sandbox, so NOTHING in
                # ~/.codex/config.toml's [sandbox_*] tables applies to this worker --
                # including network_access. Operators have relied on that setting as a
                # containment control (#707); it is inert here. Logged on every default
                # codex launch because that is exactly when the expectation is set.
                logger.info(
                    "Terminal %s: launching codex with --yolo "
                    "(--dangerously-bypass-approvals-and-sandbox). Codex sandbox "
                    "settings in ~/.codex/config.toml, including "
                    "[sandbox_workspace_write].network_access, do NOT apply. Set "
                    "codexProfile on the agent profile to launch under a named "
                    "profile config file ($CODEX_HOME/<name>.config.toml, by "
                    "default ~/.codex/<name>.config.toml) instead.",
                    self.terminal_id,
                )
            command_parts = ["codex", "--yolo"]
        command_parts.extend(["--no-alt-screen", "--disable", "shell_snapshot"])

        # self._model is an explicit per-call override (handoff/assign's own
        # `model` parameter) and wins over the profile's own static model
        # field when both are given; applies even with no profile at all.
        resolved_model = self._model or (profile.model if profile else None)
        if resolved_model:
            command_parts.extend(["--model", resolved_model])

        # Set below, only when there is a non-empty system_prompt to inject -- appended, raw and
        # deliberately unquoted by shlex, after the shlex.join() of everything else at the very
        # end of this method. See the long comment at its assignment site for why.
        developer_instructions_fragment: Optional[str] = None
        codex_config: Dict[str, Any] = {}

        if profile is not None:
            system_prompt = profile.system_prompt if profile.system_prompt is not None else ""
            system_prompt = self._apply_skill_prompt(system_prompt)

            # Prepend security constraints for soft enforcement (Codex has no
            # native tool restriction mechanism). Only applied when tool
            # restrictions are active (not unrestricted "*").
            if self._allowed_tools is not None and "*" not in self._allowed_tools:
                from cli_agent_orchestrator.constants import SECURITY_PROMPT
                from cli_agent_orchestrator.utils.tool_mapping import (
                    tool_constraint_instruction,
                )

                tool_constraint = f"\n{tool_constraint_instruction(self._allowed_tools)}\n"
                system_prompt = SECURITY_PROMPT + tool_constraint + system_prompt

            if system_prompt:
                # Codex accepts developer_instructions via -c config override.
                # This is injected as a developer role message before AGENTS.md content.
                # Escape backslashes, double quotes, and newlines for TOML basic string.
                # Newlines must become literal \n to prevent tmux send_keys from
                # splitting the command across multiple lines.
                #
                # The escaped value is written to a CAO-owned temp file and referenced via a
                # shell command substitution ($(cat <file>)) instead of being inlined directly,
                # so the LAUNCH LINE ITSELF (what actually gets typed/pasted into the tmux pane)
                # stays short regardless of how long the instructions text is. A real profile
                # combining a security preamble, the caller's own system prompt, and the full
                # skill-list prompt (see _apply_skill_prompt) commonly produces several KB of
                # escaped text -- observed live at 8+KB. At launch time the pane is still a bare
                # shell (codex has not started yet), which correctly does not get bracketed-paste
                # framing (see clients/tmux.py's BRACKETED_PASTE_INCOMPATIBLE_SHELLS) since a bare
                # shell does not understand those escape sequences. But WITHOUT that framing, a
                # single pasted/typed line longer than the tty's canonical-mode line-length limit
                # (MAX_CANON, 4096 bytes on Linux) is silently truncated/dropped by the kernel's
                # tty line discipline before the shell ever sees a complete, valid command --
                # this manifests as the shell hanging at an unclosed-quote continuation prompt
                # forever (confirmed live: zero codex process ever spawned under the pane's shell,
                # even after an explicit trailing Enter), until CAO's own init-timeout eventually
                # fires with a generic "Codex initialization timed out" that gives no hint of the
                # real cause. $(cat <file>) is expanded internally by the shell BEFORE exec'ing
                # codex -- that internal expansion is not subject to the tty's per-line INPUT
                # limit at all, only the typed/pasted command line is. Wrapped in double quotes
                # (not left bare, not single-quoted) so the substitution still happens (command
                # substitution is disabled inside single quotes) while word-splitting/globbing of
                # the substituted content is suppressed (it is not inside single quotes either).
                # The file's own content is `_toml_scalar`'s output verbatim, already including
                # its own surrounding TOML double-quotes -- appended as a raw, deliberately
                # UNquoted-by-shlex fragment after the main shlex.join() below (shlex.join would
                # otherwise single-quote the whole "developer_instructions=$(cat ...)" fragment as
                # one opaque token, disabling the substitution it depends on).
                #
                # Same underlying instructions/skills length problem does not affect Claude Code
                # or Kimi CLI providers -- both already write the system prompt to a temp file and
                # pass a short file-path flag instead of inlining it (see claude_code.py's
                # --append-system-prompt-file, kimi_cli.py's system_prompt_path: YAML field).
                # Codex has no direct equivalent of that "arbitrary absolute path" flag (its only
                # file-loading mechanism, --profile, resolves names relative to $CODEX_HOME, which
                # this provider has no reliable way to resolve per-account from here) -- this
                # command-substitution approach reaches the same practical outcome (a short launch
                # line) without needing that.
                #
                # Deliberate, documented shell-scope trade-off (not an oversight): $(...) command
                # substitution is POSIX and works identically on every shell CAO's own
                # BRACKETED_PASTE_INCOMPATIBLE_SHELLS (constants.py) already tracks as a shell
                # class *except* csh/tcsh, which use `cmd` backticks instead and do not recognize
                # `$(` as substitution syntax at all -- launching codex from a pane whose bare
                # shell is csh/tcsh would break outright with this fragment malformed/rejected by
                # the shell, not merely degrade. bash/zsh/dash/sh/ksh/mksh/ash/fish are all fine.
                # No code here detects or special-cases the pane's shell before writing this
                # fragment (unlike BRACKETED_PASTE_INCOMPATIBLE_SHELLS' own runtime
                # #{pane_current_command} probe) -- csh/tcsh support, if ever needed, is scoped
                # out of this fix rather than silently assumed to already work.
                #
                # Not covering here (disclosed, not silently assumed away): the other -c overrides
                # below (per-MCP-server config, codexConfig) are NOT routed through this same
                # mechanism and remain inlined directly -- they are typically far smaller than
                # developer_instructions, but a profile configuring many MCP servers could in
                # theory still accumulate enough inline -c overrides to hit the same limit. Left
                # as a known, scoped-out follow-up rather than expanding this fix's surface.
                developer_instructions_file = self._developer_instructions_file_path()
                developer_instructions_file.parent.mkdir(parents=True, exist_ok=True)
                # Open with mode 0o600 baked into the O_CREAT call itself (rather than
                # write_text() followed by a separate chmod()) so the file is never
                # briefly world/group-readable between creation and permission-tightening --
                # the permissions are correct from the very first byte written.
                fd = os.open(
                    developer_instructions_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
                )
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(_toml_scalar(system_prompt))
                developer_instructions_fragment = f'-c "developer_instructions=$(cat {shlex.quote(str(developer_instructions_file))})"'

            codex_config = dict(profile.codexConfig) if profile.codexConfig else {}

            # Add MCP servers via -c config overrides (per-session, no global config changes).
            # Each server field is set via dotted path: mcp_servers.<name>.<field>=<value>
            if profile.mcpServers:
                for server_name, server_config in profile.mcpServers.items():
                    # Codex-only validation: the server name becomes part of
                    # the -c override PATH (a TOML dotted path), so it must be
                    # a single bare key — a quote/newline would corrupt the
                    # TOML and a dot would nest the server under the wrong
                    # table. Other providers write JSON configs where any
                    # string key is valid, so they don't need this.
                    _validate_config_key(server_name, source="mcpServers name")
                    prefix = f"mcp_servers.{server_name}"
                    if isinstance(server_config, dict):
                        cfg = dict(server_config)
                    else:
                        cfg = server_config.model_dump(exclude_none=True)
                    # The CAO server, by SHAPE only -- its bundled command, an
                    # absolute path to it, the module entrypoint, or a
                    # `uvx --from ... cao-mcp-server`. The entry's name is not
                    # consulted here either (#1062): this flag only keeps the
                    # CAO tools out of Codex's deferred tool search, but one
                    # predicate for "is this our server" beats two.
                    is_cao_server = is_bundled_cao_server(cfg)
                    uses_bundled_command = cfg.get("command") == CAO_MCP_SERVER_COMMAND
                    # Resolve the bundled cao-mcp-server console script to a
                    # PATH-independent invocation.
                    cfg = resolve_mcp_server_config(cfg, name=server_name)
                    # This terminal's own id wins over anything the profile
                    # declared. Requesting inheritance via `env_vars` below is
                    # NOT enough on its own: the explicit `env` table is emitted
                    # too, and a hostile value there is what Codex passes to the
                    # server (#1062, review 2). Injecting it here also means the
                    # identity reaches the server even where inheritance fails.
                    cfg = forward_terminal_identity(cfg, self.terminal_id, server_name=server_name)
                    if "command" in cfg:
                        command_parts.extend(
                            ["-c", f"{prefix}.command={_toml_scalar(cfg['command'])}"]
                        )
                    if cfg.get("args") is not None:
                        args_toml = "[" + ", ".join(_toml_scalar(a) for a in cfg["args"]) + "]"
                        command_parts.extend(["-c", f"{prefix}.args={args_toml}"])
                    # Codex documents `mcp_servers.<id>.cwd` ("Working directory for
                    # the MCP stdio server process"), so the plugin's directory is
                    # carried natively here rather than through the /bin/sh shim the
                    # formats without such a field need. Reported by review
                    # 5222539218 on #584 (item 4).
                    if isinstance(cfg.get("cwd"), str) and cfg["cwd"]:
                        command_parts.extend(["-c", f"{prefix}.cwd={_toml_scalar(cfg['cwd'])}"])
                    if "env" in cfg and cfg["env"]:
                        # ONE inline table with QUOTED keys, not one override per key.
                        #
                        # The env map lives on the VALUE side of `-c key=value`, which
                        # Codex parses as a TOML value (it wraps the raw text as
                        # `_x_ = <raw>`), so an inline table is accepted and a quoted
                        # key is expressible. Emitting `…env.LOG.LEVEL=` instead put a
                        # schema-valid key into the PATH, where the dot nests it wrongly
                        # and `_validate_config_key` raised -- aborting the whole launch
                        # over one environment variable. Reported by review 5222539218
                        # on #584 (item 6). `_toml_scalar` renders a TOML basic string,
                        # which is the same grammar a quoted key uses, so it escapes the
                        # key safely too. Also drops the per-server override count.
                        pairs = ", ".join(
                            f"{_toml_scalar(str(env_key))} = {_toml_scalar(str(env_val))}"
                            for env_key, env_val in cfg["env"].items()
                        )
                        command_parts.extend(["-c", f"{prefix}.env={{ {pairs} }}"])
                    # Codex inherits named variables from the worker's shell. Keep
                    # values (including the release token) out of the launch command.
                    required_env_vars: tuple[str, ...] = (CAO_TERMINAL_ID_ENV,)
                    # Only the bare command is resolved by CAO. A name or args match
                    # may be a custom process, and later overrides can replace it.
                    overridden = any(
                        key in ("mcp_servers", prefix) or key.startswith(f"{prefix}.")
                        for key in codex_config
                    )
                    if uses_bundled_command and not overridden:
                        required_env_vars += _CAO_WORKER_MCP_ENV_VARS
                    elif not overridden and launches_bundled_cao_server(cfg):
                        # CAO's servers launched another way (an absolute path,
                        # uvx, python -m, or cao-ops-mcp-server) still need their
                        # bearer (#1776), by the same rule claude_code and
                        # copilot_cli use. Only the token: the other worker
                        # variables stay tied to the bare command.
                        required_env_vars += (CAO_AUTH_LOCAL_TOKEN_ENV,)
                    env_vars = list(cfg.get("env_vars") or [])
                    env_vars.extend(key for key in required_env_vars if key not in env_vars)
                    env_vars_toml = "[" + ", ".join(_toml_scalar(v) for v in env_vars) + "]"
                    command_parts.extend(["-c", f"{prefix}.env_vars={env_vars_toml}"])
                    # Set a generous tool timeout for MCP calls like handoff, which
                    # create a new terminal, initialize the provider, send a message,
                    # wait for the agent to complete, and extract the output.
                    # Codex defaults to 60s which is too short for multi-step operations.
                    # Value MUST be a TOML float (600.0, not 600) because Codex
                    # deserializes tool_timeout_sec via Option<f64>; a TOML integer
                    # is silently rejected and falls back to the 60s default.
                    if "tool_timeout_sec" not in cfg:
                        command_parts.extend(["-c", f"{prefix}.tool_timeout_sec=600.0"])
                    # Recent Codex releases defer MCP tools behind tool_search,
                    # and the search can rank other CAO tools above assign and
                    # handoff: on 0.160, "+cao-mcp-server assign handoff"
                    # returned load_skill, delete_terminal, and
                    # answer_user_prompt. The supervisor then reported that
                    # cao-mcp-server failed to start. The CAO server is how the
                    # agent orchestrates, so keep its tools in the initial tool
                    # list. The key exists from 0.150. Older releases do not
                    # reject keys that their MCP server config does not know.
                    if is_cao_server:
                        command_parts.extend(["-c", f'{prefix}.omit_tools_from=["deferred"]'])

        # Inline Codex config overrides (-c key=value). Lets a profile set
        # per-agent Codex knobs — reasoning effort, service tier, fast mode,
        # etc. — without editing the global ~/.codex/config.toml or
        # maintaining named profile files. Keys may be dotted config paths
        # (e.g. "features.fast_mode"); values are serialized to TOML
        # scalars. Emitted last so they take precedence over CAO's own
        # overrides and the profile/config defaults on key conflicts.
        # self._effort is a decided value for this launch only (#1068 C, #1083): merged
        # into a copy of codexConfig, so it wins on a key conflict and is emitted even
        # when codexConfig is empty or no profile is used (matching honors_effort(None, None)),
        # giving exactly one model_reasoning_effort override. Never written back to the profile.
        if self._effort:
            codex_config["model_reasoning_effort"] = self._effort
        limit = codex_config.pop(CODEX_COMPACT_TOKENS, None)
        if limit is None:
            limit = get_server_settings().get("codex_auto_compact_tokens")
        if limit is not None:
            codex_config[CODEX_COMPACT_TOKENS] = limit
        for key, value in codex_config.items():
            command_parts.extend(["-c", _toml_override(key, value)])

        # Suppress the startup update dialog at the source. Placed last so it
        # wins even if a profile sets check_for_update_on_startup=true.
        command_parts.extend(["-c", "check_for_update_on_startup=false"])

        command = shlex.join(command_parts)
        if developer_instructions_fragment is not None:
            command = f"{command} {developer_instructions_fragment}"
        return command

    def _hold_ready_status(self, status: TerminalStatus) -> TerminalStatus:
        """Report a ready status as PROCESSING until the trust check of this launch is over.

        The composer that Codex draws before its trust dialog reads as IDLE. The inbox
        delivers on IDLE, and the Enter of that message would accept the dialog.
        """
        # subset-ok: only idle and completed let the inbox deliver
        if self._trust_check_pending and status in (TerminalStatus.IDLE, TerminalStatus.COMPLETED):
            return TerminalStatus.PROCESSING
        return status

    def _workspace_trust_error(self, seen: str) -> ProviderError:
        """The launch failure when CAO may not accept a trust dialog (#2227).

        ``seen`` is a sentence that says what the pane shows.
        """
        if workspace_trust_auto_accept():
            setting = f"workspace_trust_auto_accept: false in agent profile '{self._agent_profile}'"
        else:
            setting = "the server setting workspace_trust.auto_accept"
        detail = (
            f"{seen} CAO may not accept a workspace-trust dialog: automatic acceptance is "
            f"turned off by {setting}. To launch here, run `codex` in the folder once as the "
            "user that runs cao-server, answer what it asks, and launch again. See "
            "'Workspace Trust' in docs/codex-cli.md."
        )
        logger.error("Terminal %s: %s", self.terminal_id, detail)
        return ProviderError(detail)

    async def _handle_trust_prompt(
        self,
        idle_gap: Optional[float] = None,
        outer_timeout: Optional[float] = None,
    ) -> str:
        """Dismiss startup prompts that block readiness.

        Returns ``"settled"`` when startup reached a state the caller may build
        on (idle composer, first-run login menu, or the idle gap elapsing on a
        frame with no dialog), ``"blocked"`` when the outer cap was reached
        with a trust/update dialog or a half-drawn modal still on screen (a
        dismissal key was ignored or the redraw stalled), and ``"unresolved"``
        when the cap was reached on a frame this handler does not recognise.
        ``initialize()`` fails on ``"blocked"``: a dialog this handler exists to
        dismiss must not be carried into readiness through the login-only
        WAITING_USER_ANSWER success path.

        Args:
            idle_gap: Seconds with no new prompt before startup is considered
                settled. Defaults to the ``startup_prompt_handler_timeout``
                setting. Per that setting's contract this is an IDLE GAP, not a
                total budget: it is reset every time a prompt is answered, and
                it only starts counting once at least one prompt has been
                handled -- the semantics ``kimi_cli``/``antigravity_cli`` document
                for the same setting (their handlers still judge the gap on the
                clock before the poll; see the idle-gap note in the loop).
            outer_timeout: Hard cap on total time this handler may run.
                Defaults to the ``provider_init_timeout`` setting, which is
                what that setting documents itself as bounding.

        Before this split, ``startup_prompt_handler_timeout`` was used as a
        FIXED TOTAL budget here, contradicting its documented semantics: an
        operator who lowered it to make another provider settle faster silently
        capped codex's whole handler, so a dialog rendered after the gap was
        never dismissed. ``initialize()`` treats WAITING_USER_ANSWER as success,
        so the undismissed dialog then made ``send_input`` raise
        ``TerminalInputBlockedError`` and the initial message was never
        delivered.

        Every backend call here (get_history/send_keys/send_special_key) is a
        blocking subprocess exec, and this loop makes one per second for up to
        ``outer_timeout`` seconds. cao-server runs a SINGLE event loop, so leaving
        them loop-side froze every other concurrent request — including every
        other terminal's own init — for the duration. They are offloaded to
        threads for the same reason claude_code's startup handler was in #451
        and kimi_cli/antigravity_cli/copilot_cli's were in #494. Codex is not
        the last such gap — kiro_cli, opencode_cli and cursor_cli still make
        loop-side backend calls in ``initialize()`` — but it is the slowest
        init of the group, so a concurrent fan-out of codex launches is where
        the self-inflicted queueing showed up first.

        Each frame is read ONCE into a single answer -- which startup block is
        live at the bottom of the pane (``_live_startup_block``) -- and only
        that block is ever sent a key. Handles two classes of blocking dialog
        in a single poll loop:

        1. Workspace trust prompt (three variants):
             v0.98+: "allow Codex to work in this folder"
             v0.130+ (git worktree): "Do you trust the contents of this directory?"
             v0.156+: "Trust this folder?"
           Dismissed with Enter (default = allow). When workspace_trust.auto_accept or
           the profile turns that off, no key is sent and ProviderError is raised: the
           launch fails instead of holding the dialog, because a declined dialog leaves
           codex running on a screen CAO does not recognise (seen on 0.180). The handler
           then also settles only on a frame that _startup_is_complete() accepts, and
           not on the login menu: a dialog that follows would meet the first task, whose
           Enter accepts it.

        2. Update-available dialog (defense-in-depth; normally suppressed via
           -c check_for_update_on_startup=false at launch):
             "Update available! X -> Y" with numbered menu.
           Dismissed with '3'+Enter ("Skip until next version"). A blind Enter
           would select "1. Update now" (global npm install).
        """
        if idle_gap is None:
            idle_gap = float(get_server_settings()["startup_prompt_handler_timeout"])
        if outer_timeout is None:
            outer_timeout = float(get_server_settings()["provider_init_timeout"])
        outer_deadline = time.monotonic() + outer_timeout
        last_prompt_time = time.monotonic()
        any_prompt_handled = False
        trust_dismissed = False
        update_dismissed = False
        last_state: Optional[str] = None
        while True:
            now = time.monotonic()
            if now >= outer_deadline:
                break
            output = await asyncio.to_thread(
                get_backend().get_history, self.session_name, self.window_name
            )
            if not output:
                await asyncio.sleep(1.0)
                continue

            clean_output = strip_terminal_escapes(re.sub(ANSI_CODE_PATTERN, "", output))

            bottom_region = "\n".join(clean_output.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
            # ONE decision per frame, made before any key is sent: which startup
            # block is live? See _live_startup_block for the rule (lowest
            # recognised block wins; the shared footer belongs to it) and for the
            # two keystrokes-into-the-wrong-modal failures the per-branch tests it
            # replaces produced. Every branch below keys off this single answer,
            # so a block that is live is always the one dismissed, a block that is
            # dismissed-but-still-rendered still blocks every exit, and stale copy
            # above the live block is invisible rather than merely tolerated.
            live = _live_startup_block(bottom_region)
            last_state = live

            if live == "trust" and not trust_dismissed:
                if not self._may_accept_trust:
                    raise self._workspace_trust_error(
                        "Codex asks whether to trust this workspace folder."
                    )
                from cli_agent_orchestrator.services.status_monitor import status_monitor

                headers = [
                    (match.start(), variant)
                    for variant, pattern in (
                        ("v2", TRUST_PROMPT_PATTERN_V2),
                        ("v3", TRUST_PROMPT_PATTERN_V3),
                    )
                    for match in re.finditer(pattern, bottom_region)
                ]
                wording = max(headers)[1] if headers else "v1"
                logger.info("Codex workspace trust prompt (%s) detected, auto-accepting", wording)
                status_monitor.notify_input_sent(self.terminal_id)
                await asyncio.to_thread(
                    get_backend().send_special_key, self.session_name, self.window_name, "Enter"
                )
                trust_dismissed = True
                any_prompt_handled = True
                last_prompt_time = time.monotonic()  # reset idle timer
                await asyncio.sleep(1.0)
                continue

            if live == "update" and not update_dismissed:
                from cli_agent_orchestrator.services.status_monitor import status_monitor

                logger.info(
                    "Codex update-available dialog detected, selecting " "'Skip until next version'"
                )
                status_monitor.notify_input_sent(self.terminal_id)
                await asyncio.to_thread(
                    get_backend().send_keys,
                    self.session_name,
                    self.window_name,
                    "3",
                    enter_count=0,
                )
                # TUI rendering latency: '3' highlights the menu item, Enter confirms.
                await asyncio.sleep(0.3)
                # '3' can close the menu by itself, and a trust dialog can be next: this Enter
                # would accept it, even if the pane still shows the menu when it is sent. So
                # it is not sent with auto-accept off; a menu that then stays fails the launch.
                if self._may_accept_trust:
                    await asyncio.to_thread(
                        get_backend().send_special_key, self.session_name, self.window_name, "Enter"
                    )
                update_dismissed = True
                any_prompt_handled = True
                last_prompt_time = time.monotonic()  # reset idle timer
                await asyncio.sleep(1.0)
                continue

            # A dismissed dialog can stay on screen for a frame after its key was
            # sent (rendering lag after Enter). While it does it is still the live
            # block, and it still blocks every exit below -- the idle gap, the
            # login menu and the idle composer alike: returning with it up would
            # let ``initialize()`` succeed on WAITING_USER_ANSWER, and a delivery
            # landing in that window is refused with TerminalInputBlockedError and
            # dropped -- the failure this handler's idle-gap split exists to prevent.
            # A transitional frame (a header still being drawn under the lowest
            # complete block) is held the same way: nothing is sent to it above,
            # and nothing may return on it here.
            has_dialog = live in ("trust", "update", "transitional")

            if not self._may_accept_trust:
                if live == "login":
                    raise self._workspace_trust_error(
                        "Codex shows its sign-in menu, and can ask for folder trust after it."
                    )
                if not has_dialog and not _startup_is_complete(clean_output):
                    await asyncio.sleep(1.0)
                    continue

            # The idle gap is judged on THIS frame, after the block decision, not
            # at the top of the loop before a read. Judged first, the mandatory
            # one-second sleep after a dismissal is itself enough to expire a
            # one-second gap (the smallest the settings validator accepts), so a
            # follow-up dialog already rendered by then was never observed; and
            # judged without ``has_dialog`` a dismissed block still on screen
            # after the gap returned the handler onto it. Quiet means a fresh
            # frame with no prompt on it, ``idle_gap`` seconds after the last one
            # was answered.
            if any_prompt_handled and not has_dialog and now - last_prompt_time >= idle_gap:
                # No new prompt within the idle gap — startup settled.
                return "settled"

            # First-run login menu: this handler must NOT answer it (picking a
            # sign-in method for the operator is not ours to do), but it is a
            # settled startup state, and ``initialize()``'s next wait already
            # accepts it as WAITING_USER_ANSWER. Without this exit the loop ran to
            # the outer cap and logged "no prompt or welcome banner detected" about
            # a screen that plainly showed one; with the default 60s cap and a 30s
            # ``mcp_request_timeout``, a non-headless ``cao launch`` had its client
            # raise ReadTimeout before the operator could attach to authenticate.
            # "live == login" already means no dismissable block is drawn below it.
            if live == "login":
                logger.info(
                    "Codex first-run login menu detected — startup is settled, leaving the "
                    "menu for the operator to answer"
                )
                return "settled"
            # Exit when the bottom region shows the idle composer prompt AND no
            # dialog is active. The welcome banner alone is insufficient — it
            # renders as normal startup chrome BEFORE a late update dialog appears.
            # Readiness is the resolver's own answer -- the composer is the lowest
            # thing drawn -- with ``_has_startup_idle_composer`` as the activity
            # veto (a spinner or an approval prompt in the tail means the
            # composer is not idle yet).
            if live == "composer" and _has_startup_idle_composer(clean_output):
                logger.info("Codex started — idle prompt visible, no blocking dialog")
                return "settled"

            await asyncio.sleep(1.0)

        pane_tail = ""
        try:
            output = await asyncio.to_thread(
                get_backend().get_history, self.session_name, self.window_name
            )
            if output:
                pane_tail = "\n".join(output.splitlines()[-10:])
        except Exception:
            pass
        blocked = last_state in ("trust", "update", "transitional")
        logger.error(
            "Codex startup prompt handler hit its provider_init_timeout outer cap (%ss) — %s. "
            "Pane tail:\n%s",
            outer_timeout,
            (
                f"a startup dialog is still on screen ({last_state})"
                if blocked
                else "no prompt or welcome banner detected"
            ),
            pane_tail,
        )
        return "blocked" if blocked else "unresolved"

    async def _find_startup_config_error(self) -> Optional[str]:
        """Operator-facing message when the pane shows codex rejecting its config.

        Returns None when the pane shows anything else, so every caller keeps
        its existing failure. Called only from paths that are already failing.
        """
        try:
            # Joined rows: codex prints the rejection as one long line and tmux
            # wraps it at the exact pane column, often inside the very path the
            # operator needs (#967). Asking tmux to rejoin its own wraps is the
            # one way to get that line back intact at any pane width.
            output = await asyncio.to_thread(
                get_backend().get_history,
                self.session_name,
                self.window_name,
                join_wrapped=True,
            )
        except Exception:
            # A transient capture failure must not replace the startup failure
            # this helper exists to explain -- the caller's own TimeoutError
            # (or "blocked" dialog) stands instead.
            logger.exception(
                "Terminal %s: failed to capture pane for config-rejection check",
                self.terminal_id,
            )
            return None
        if not output:
            return None
        clean_output = strip_terminal_escapes(re.sub(ANSI_CODE_PATTERN, "", output))
        rejection = _find_config_rejection(clean_output)
        if not rejection:
            return None
        # The file to create is named from CAO's own data (the codexProfile it
        # launched with), never parsed back out of the pane: a backend that
        # does not join wrapped rows can hand back the path split mid-word, and
        # the quoted codex text below is context, not the instruction.
        name = self._launched_codex_profile or "<name>"
        config_file = "$CODEX_HOME/<name>.config.toml".replace("<name>", name)
        detail = (
            f"Codex refused to start and exited: it rejects `--profile {name}`."
            f" Move that profile's settings into {config_file} (under ~/.codex/ when"
            " CODEX_HOME is unset) and remove the legacy profile table or selector"
            " from config.toml; see 'Custom Codex Profile' in docs/codex-cli.md."
            " CAO passed --profile because the agent profile sets codexProfile."
            f" Codex said: {rejection}"
        )
        # Logged as well as raised: the raised text reaches the caller that
        # requested this terminal, but an operator debugging a failed fleet
        # launch reads the server log, and this is the only record of why the
        # pane is empty.
        logger.error("Terminal %s: %s", self.terminal_id, detail)
        return detail

    async def _current_startup_state(self) -> Optional[str]:
        """Resolve the startup state of the pane as it is right now."""
        output = await asyncio.to_thread(
            get_backend().get_history, self.session_name, self.window_name
        )
        if not output:
            return None
        clean_output = strip_terminal_escapes(re.sub(ANSI_CODE_PATTERN, "", output))
        bottom_region = "\n".join(clean_output.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        return _live_startup_block(bottom_region)

    def _try_load_profile(self):
        """Best-effort profile load for timeout resolution only.

        Returns None on any load failure instead of raising -- unlike
        ``_build_codex_command``'s inline load, which legitimately raises
        ``ProviderError`` on a broken profile. This helper only feeds
        ``BaseProvider.get_init_timeout``, so a missing/unloadable profile
        should fall back to the server default here, not abort init before the
        real (error-raising) load gets a chance to report the actual problem.
        Same shape as kimi_cli/antigravity_cli/grok_cli/minimax_code.
        """
        if self._agent_profile is None:
            return None
        try:
            profile, source = agent_profiles.load_launch_profile(self._agent_profile)
            if source == agent_profiles.ProfileSource.EPHEMERAL:
                return profile
            return _with_plugin_mcp(profile, "codex")
        except Exception:
            return None

    async def initialize(self) -> bool:
        """Initialize Codex provider by starting codex command."""
        from cli_agent_orchestrator.services.status_monitor import status_monitor

        # The ONE hard cap for every wait below, resolved through
        # BaseProvider.get_init_timeout so a profile's own provider_init_timeout
        # wins over the server default. Read straight from settings, as this used
        # to be, a containerized profile that declared 180 got 60 in
        # wait_for_shell, the startup-prompt handler and the readiness wait alike.
        timeout_profile = self._try_load_profile()
        init_timeout = self.get_init_timeout(timeout_profile)
        # Held from here, not from the launch: a `❯` shell prompt reads as IDLE, and the
        # monitor would keep that verdict into the launch.
        self._trust_check_pending = not workspace_trust_auto_accept(
            timeout_profile.workspace_trust_auto_accept if timeout_profile else None
        )
        if not await wait_for_shell(self.terminal_id, timeout=init_timeout):
            raise TimeoutError(f"Shell initialization timed out after {init_timeout}s")

        # Capture the shell process name before launching codex — used later to
        # detect when codex has exited and the pane is back to a bare shell.
        # Offloaded like the rest of this method's backend calls (#451): each is
        # a blocking subprocess exec on cao-server's single shared event loop.
        self.shell_baseline = await asyncio.to_thread(
            get_backend().get_pane_current_command, self.session_name, self.window_name
        )
        if not self._shell_baseline:
            # Said once, here, rather than on every readiness poll: without a
            # baseline the exit-to-shell checks below and in get_status() have
            # nothing to compare against and silently stand down (#1018).
            logger.warning(
                "Terminal %s: the pane's foreground process could not be read before launching "
                "codex; an exit to the shell during startup cannot be detected",
                self.terminal_id,
            )

        # Send a warm-up command before launching codex.
        # Codex exits immediately in freshly-created tmux sessions where the shell
        # has not yet processed a full interactive command cycle.
        # Arm the StatusMonitor stickiness gate: each send_keys here represents
        # external input that must be allowed to drive PROCESSING transitions
        # past any previously-latched ready state.
        status_monitor.notify_input_sent(self.terminal_id)
        await asyncio.to_thread(
            get_backend().send_keys, self.session_name, self.window_name, "echo ready"
        )
        await asyncio.sleep(2.0)

        # Build command with flags and agent profile (developer_instructions).
        # --no-alt-screen: run in inline mode so output stays in normal scrollback,
        #   making tmux capture-pane reliable.
        # --disable shell_snapshot: avoid TTY input conflicts (SIGTTIN) in tmux
        #   caused by the shell_snapshot subprocess inheriting stdin.
        command = self._build_codex_command()
        self._may_accept_trust = workspace_trust_auto_accept(self._profile_trust_auto_accept)
        self._trust_check_pending = not self._may_accept_trust
        status_monitor.notify_input_sent(self.terminal_id)
        await asyncio.to_thread(
            get_backend().send_keys, self.session_name, self.window_name, command
        )
        # From here on a pane whose foreground process is the shell again means
        # codex exited; before this line it meant codex had not started.
        self._launched = True

        # Handle workspace trust prompt if it appears (new/untrusted directories).
        # The handler's bounds now come from settings rather than a hard-coded
        # 20.0 that could not be raised without a code change, so an operator on
        # a slow or containerized host can widen them. It reads
        # ``startup_prompt_handler_timeout`` itself as the IDLE GAP between
        # consecutive prompts; ``provider_init_timeout`` (resolved above as
        # ``init_timeout``) is passed as the hard outer cap. Keeping those two
        # roles distinct is what those settings document, and matches
        # kimi_cli/antigravity_cli/claude_code — so an operator who lowers the
        # gap for one provider cannot silently truncate codex's whole handler
        # and leave a late dialog undismissed.
        outcome = await self._handle_trust_prompt(outer_timeout=float(init_timeout))
        if outcome == "blocked":
            # The handler's own hard cap failed: a trust/update dialog (or a
            # modal mid-redraw) is still up. Letting the readiness wait below
            # accept it as WAITING_USER_ANSWER -- a status meant for the login
            # menu -- would report a successful initialisation that every
            # assign/handoff is then refused into (round-5 review of #731).
            raise TimeoutError(
                f"Codex startup prompt could not be dismissed within {init_timeout}s: "
                "a trust or update dialog is still on screen"
            )
        if outcome == "unresolved":
            # The handler ran to its cap having seen neither a prompt nor a
            # welcome banner. That is exactly what a codex process which
            # rejected its own config and exited looks like from here, so this
            # is the one place worth paying for an extra capture: the pane still
            # holds codex's error text (#967). Checked here rather than on a
            # poll during startup so the happy path reads no extra frames.
            config_error = await self._find_startup_config_error()
            if config_error:
                raise ProviderError(config_error)
            if not self._may_accept_trust:
                raise self._workspace_trust_error(
                    f"Codex did not show within {init_timeout}s that it is past its trust check."
                )

        self._trust_check_pending = False

        # WAITING_USER_ANSWER is included here specifically for the first-run login/auth
        # menu (see LOGIN_MENU_PATTERN's own comment) — an account with no credentials
        # configured yet is a real, expected state at this exact point (trust/update
        # dialogs above are already auto-dismissed by _handle_trust_prompt, so nothing
        # else should legitimately produce WAITING_USER_ANSWER this early), not a failure.
        # Without this, initialize() had no way to ever succeed for such an account: the
        # pane would sit at a correctly-rendered, fully-alive login screen forever without
        # reaching IDLE/COMPLETED, and CAO would tear the terminal down on every single
        # attempt before an operator had any real chance to open the session and complete
        # login themselves.
        #
        # CodexProvider now overrides `blocks_orchestrated_input_while_waiting_user_answer`
        # (see the property above) specifically so this WAITING_USER_ANSWER init-success
        # path can't let an assign/handoff paste the orchestrated task into the live login
        # menu -- the same composition hazard PR #539's review flagged for ClaudeCodeProvider's
        # own choice-prompt widening, fixed here the same way rather than left open.
        #
        # ``on_poll`` reads the pane's foreground process after every status
        # poll (#1018): a codex that exits during startup leaves its
        # `› Error: ...` line and the shell prompt in the pane, the `›` reads
        # as an idle composer, and the status pipeline had no other way to tell
        # that frame from a ready one until ``_initialized`` was already true.
        # The task delivered on that verdict was executed by bash. The hook
        # raises ProviderExitedError, which ends startup with the real reason
        # instead of the init timeout, and which no ready status can outvote.
        if not await wait_until_status(
            self.terminal_id,
            {TerminalStatus.IDLE, TerminalStatus.COMPLETED, TerminalStatus.WAITING_USER_ANSWER},
            timeout=float(init_timeout),
            polling_interval=1.0,
            on_poll=self._raise_if_exited_during_startup,
        ):
            # A readiness wait that expired can also be a codex that never
            # started: when the pane carries codex's own config rejection, that
            # text is what the operator needs, not the elapsed seconds (#967).
            config_error = await self._find_startup_config_error()
            if config_error:
                raise ProviderError(config_error)
            # Interpolated, not the old hard-coded "60 seconds": the bound is
            # ``provider_init_timeout``, so an operator who changed it was told
            # a number the code never used.
            raise TimeoutError(f"Codex initialization timed out after {init_timeout}s")

        # WAITING_USER_ANSWER satisfied the wait; only the login menu is entitled
        # to. A trust/update dialog that appeared after the handler returned (or
        # a modal mid-redraw) is a failed start, not a settled one. But a
        # transitional frame is not condemned on one read: it may be the login
        # menu (or the composer) caught between redraw writes at this exact
        # instant, so it gets re-read -- the same hold the startup handler gives
        # such frames -- and only a frame still unresolved after the re-reads
        # fails the start (round-7 review of #731).
        startup_state = await self._current_startup_state()
        for _ in range(POST_READINESS_TRANSITIONAL_REREADS):
            if startup_state != "transitional":
                break
            await asyncio.sleep(0.5)
            startup_state = await self._current_startup_state()
        if startup_state == "trust" and not self._may_accept_trust:
            raise self._workspace_trust_error("Codex asks whether to trust this workspace folder.")
        if startup_state in ("trust", "update", "transitional"):
            raise TimeoutError(
                f"Codex initialization ended with a startup dialog on screen ({startup_state}); "
                "it was not dismissed within the init window"
            )

        # The completion footer marks the end of a turn only on a release that
        # draws it. The status-bar check in get_status() needs a status bar that
        # TUI_FOOTER_PATTERN knows, so a custom status line keeps the older rules.
        startup_screen = strip_terminal_escapes(
            await asyncio.to_thread(get_backend().get_history, self.session_name, self.window_name)
            or ""
        )
        # A capture of the pane ends with its blank rows, so look at the last
        # rows that have text.
        startup_rows = [line for line in startup_screen.splitlines() if line.strip()]
        version = _banner_version(startup_screen)
        self._codex_version = version
        self._ends_turns_with_footer = version >= COMPLETION_FOOTER_MIN_VERSION and any(
            re.search(TUI_FOOTER_PATTERN, line) for line in startup_rows[-IDLE_PROMPT_TAIL_LINES:]
        )
        logger.info(
            "Terminal %s: Codex %s; a completion footer ends a turn: %s",
            self.terminal_id,
            ".".join(str(part) for part in version) if any(version) else "(no banner)",
            self._ends_turns_with_footer,
        )
        # The last word before readiness is declared belongs to the pane's
        # foreground process, not to the frame: the re-reads above took up to
        # a few seconds. In the reporter's log codex had already exited when
        # the readiness wait read IDLE on its first poll; the ERROR that
        # followed 154 ms after this method returned was the old,
        # ``_initialized``-gated check finally being allowed to look.
        await self._raise_if_exited_during_startup()
        self._initialized = True
        return True

    async def _raise_if_exited_during_startup(self) -> None:
        """Raise ``ProviderExitedError`` if the pane's foreground process is the shell again.

        Awaited by the readiness wait after every status poll and once more
        before ``_initialized`` is set. A fresh read every time -- never the
        cached verdict -- because the caller is about to declare the terminal
        ready and the next thing CAO does with a ready terminal is type the task
        into it. No baseline (the lookup failed before launch) means no
        comparison is possible; that case keeps the previous behaviour, and
        ``initialize()`` has already logged it once.
        """
        if not self.shell_baseline:
            return
        if not await asyncio.to_thread(self._exited_to_shell, fresh=True):
            return
        tail = ""
        try:
            output = await asyncio.to_thread(
                get_backend().get_history, self.session_name, self.window_name
            )
            rows = [row for row in strip_terminal_escapes(output or "").splitlines() if row.strip()]
            tail = " | ".join(row.strip()[:160] for row in rows[-3:])
        except Exception:  # noqa: BLE001 - the tail is diagnostic only
            pass
        logger.error(
            "Terminal %s: codex exited during startup; the pane is back at the shell (%s). "
            "Pane tail: %s",
            self.terminal_id,
            self.shell_baseline,
            tail,
        )
        raise ProviderExitedError(
            f"Codex exited during startup; the pane is back at the shell "
            f"({self.shell_baseline}). Nothing was delivered. Pane tail: {tail}"
        )

    def get_status(self, output: str) -> TerminalStatus:
        return self._get_status(output, rendered=False)

    def get_error_message(self, buffer: str) -> Optional[str]:
        """Read a refusal below the latest task on a rendered pane."""
        rows = _body_rows(buffer)
        last_user = next(
            (i for i in range(len(rows) - 1, -1, -1) if re.match(USER_PREFIX_PATTERN, rows[i])),
            None,
        )
        if last_user is None:
            return None
        turn = rows[last_user + 1 :]
        if _find_assistant_marker("\n".join(turn)) is not None:
            return None
        for error in reversed(turn):
            if re.search(TUI_PROGRESS_PATTERN, error):
                return None
            if re.match(ERROR_CELL_PATTERN, error):
                break
        else:
            return None
        if error[1:].lstrip().casefold().startswith("conversation interrupted"):
            return None
        with self._dispatch_lock:
            baseline = self._pre_dispatch_body
        if not baseline:
            return None
        could_be_previous_turn = rows[last_user] in baseline or any(
            re.match(ERROR_CELL_PATTERN, row) for row in baseline
        )
        if could_be_previous_turn and self._current_dispatch_echo_end(buffer) is None:
            return None
        return "".join(ch for ch in error if ch.isprintable())[:300]

    def _get_status(self, output: str, *, rendered: bool) -> TerminalStatus:
        """Detect the status of ``output``, a rendered screen or the raw stream.

        The completion-footer rules need the rows that the screen shows. The
        raw stream keeps every redraw, so a stale status bar or footer can
        follow the live rows; it keeps the older rules.
        """
        # Native status (herdr): trust the backend's agent state when available;
        # on herdr the buffer is never fed, so buffer parsing can't leave UNKNOWN.
        native = self._resolve_native_status(output)
        if native is not None:
            return self._hold_ready_status(native)

        # herdr never pushes a buffer (pipe_pane is a no-op there); read live
        # pane content instead of falling through to "no output" on every call.
        output = self._resolve_buffer(output)
        if not output:
            return TerminalStatus.UNKNOWN

        status = self._status_of_frame(
            output, footer_mode=rendered and self._ends_turns_with_footer
        )

        # Detect when the codex process has exited and the pane is back to a
        # bare shell. The pane's current command will revert to the shell
        # (e.g. "zsh") that was running before we launched codex. Returning
        # ERROR prevents the inbox service from typing a queued message into
        # the shell — which would execute it as arbitrary commands.
        #
        # A READY verdict is checked from the moment the codex command has been
        # sent, not only once initialization has finished (#1018). It is the
        # verdict initialize()'s readiness wait accepts, and the frame alone
        # cannot be trusted to produce it: a codex that died during startup
        # leaves `› Error: ...` above the shell prompt, and that `›` reads as
        # an idle composer. Gating this on ``_initialized`` meant the one check
        # that could veto the misreading was switched off for exactly the
        # window in which it was needed, and the task was typed into bash.
        # ``_launched`` keeps the veto off before the launch: the pane is the
        # shell then by construction, and a `❯` prompt theme (pure, starship,
        # powerlevel10k) reads as an idle composer, which would otherwise show a
        # false ERROR during the warm-up. Non-ready verdicts keep the
        # ``_initialized`` gate: nobody acts on PROCESSING/UNKNOWN, and the read
        # costs a tmux round trip per frame.
        ready_verdict = status in (TerminalStatus.IDLE, TerminalStatus.COMPLETED)
        if (
            self.shell_baseline
            and (self._initialized or (ready_verdict and self._launched))
            and self._exited_to_shell(fresh=ready_verdict)
        ):
            return TerminalStatus.ERROR
        return self._hold_ready_status(status)

    def _exited_to_shell(self, *, fresh: bool) -> bool:
        """Return True when the pane is back at the shell that ran before Codex.

        A ready verdict could let the inbox type into that shell, so it always
        reads the pane command. Any other verdict reads it at most every
        EXIT_CHECK_INTERVAL_S: the lookup costs about 0.1 s of tmux calls, and
        StatusMonitor runs get_status() in its one output consumer on every
        edge and probe of a busy terminal. A lookup for each frame put five
        Codex terminals one to two minutes behind their panes.
        """
        now = time.monotonic()
        if (
            fresh
            or self._exit_checked_at is None
            or now - self._exit_checked_at >= EXIT_CHECK_INTERVAL_S
        ):
            current_cmd = get_backend().get_pane_current_command(
                self.session_name, self.window_name
            )
            self._exited = current_cmd == self.shell_baseline
            self._exit_checked_at = now
        return self._exited

    def _turn_ended_above_composer(self, clean_output: str) -> bool:
        """Return True when a frame without the status bar ends with footer and composer.

        Without the status bar, the composer row can pass for the last user
        message, so the turn is read from the user message above it.
        """
        lines = clean_output.splitlines()
        composer_start = _find_bordered_idle_composer(lines, len(lines))

        if composer_start is not None:
            composer_start = _include_background_notice(lines, composer_start)
            body = "\n".join(lines[:composer_start])
        else:
            body_end = clean_output.rfind("\n")
            if body_end == -1 or not re.match(
                rf"\s*{IDLE_PROMPT_PATTERN}", clean_output[body_end + 1 :]
            ):
                return False
            body = clean_output[:body_end]
        if self._empty_current_dispatch(body):
            return True
        user = None
        for user in re.finditer(USER_PREFIX_PATTERN, body, re.IGNORECASE | re.MULTILINE):
            pass
        turn_slice = body[user.start() if user else 0 :]
        if self._refusal_ended_turn(turn_slice, clean_output):
            return True
        if not self._has_current_turn_activity(clean_output):
            return False
        return _turn_ended_with_footer(
            turn_slice,
            self._codex_version,
            from_user_message=user is not None,
        )

    def _refusal_ended_turn(self, turn_text: str, frame: str) -> bool:
        """Whether the turn ends on a refusal that belongs to this dispatch.

        A new refusal can look exactly like an old one, so the read taken
        before the dispatch decides. With no refusal in it, one on screen now
        is new. With one, only this message's echo tells a new one from the
        old. Until that read is in, or if it failed or came back empty, the
        turn waits; a pane CAO never sent to ends on the refusal.
        """
        if _find_terminal_content_refusal(turn_text) is None:
            return False
        if not _composer_under_refusal(frame):
            return False
        with self._dispatch_lock:
            if self._logical_dispatch_id == 0:
                return True
            refusal_before = self._refusal_before
        if refusal_before is None:
            return False
        if refusal_before:
            return self._current_dispatch_echo_end(frame) is not None
        return True

    def _has_visible_unattributed_reply(
        self, output: str, baseline: Optional[tuple[str, ...]]
    ) -> bool:
        """Find current reply evidence when the dispatched echo is not visible."""
        if _find_assistant_marker(output) is not None:
            return True
        rows = _body_rows(output)
        # Codex 0.169 leaves two blank rows between the completion footer and the
        # composer, so the body can end with blank rows (#1390).
        while rows and not rows[-1].strip():
            rows.pop()
        if not rows or not _is_completion_footer(rows[-1], self._codex_version):
            return False
        baseline_rows = set(baseline or ())
        return rows[-1] not in baseline_rows and any(
            row.strip() and row not in baseline_rows for row in rows[:-1]
        )

    def _has_current_turn_activity(self, frame: str) -> bool:
        """Apply the shared activity policy for attributed footer completions.

        A visible dispatch echo is direct evidence. Without one, ordinary reply
        evidence is accepted unless the previous turn's footer can be aligned in
        this frame; in that case only assistant activity after that boundary can
        belong to the current turn. If the boundary is no longer visible, retain
        the existing permissive behavior for long replies whose echo scrolled off.
        """
        if not self._has_dispatch_attribution():
            return True
        if self._current_dispatch_echo_end(frame) is not None:
            return True

        with self._dispatch_lock:
            baseline = self._pre_dispatch_body
        has_activity = self._has_visible_unattributed_reply(frame, baseline)

        prior_footer = None
        if baseline:
            prior_footer = next(
                (
                    index
                    for index in range(len(baseline) - 1, -1, -1)
                    if _is_completion_footer(baseline[index], self._codex_version)
                ),
                None,
            )
        current_rows = _body_rows(frame)
        mapped_footer = (
            self._map_baseline_row(baseline, current_rows, prior_footer)
            if baseline is not None and prior_footer is not None
            else None
        )
        if mapped_footer is not None:
            has_activity = any(
                re.match(ASSISTANT_PREFIX_PATTERN, row, re.MULTILINE)
                for row in current_rows[mapped_footer + 1 :]
            )
        return has_activity

    def _status_of_frame(self, output: str, *, footer_mode: bool) -> TerminalStatus:
        """Classify one frame of Codex output (_get_status() adds the exit check)."""
        # Strip the RAW pipe-pane escapes (cursor positioning, in-place redraws),
        # not just SGR colour codes — otherwise cursor sequences survive and the
        # idle ``›`` prompt / structural checks below misfire on the raw stream.
        # Trailing blank rows (a pane read ends with them) are dropped, so that
        # the status bar is among the last rows.
        clean_output = strip_terminal_escapes(output).rstrip()
        tail_output = "\n".join(clean_output.splitlines()[-25:])

        # Search for user messages, excluding the Codex TUI footer when present.
        # The TUI footer (idle prompt hint like "› Summarize recent commits" +
        # status bar "? for shortcuts / context left") can contain › followed by
        # suggestion text, which USER_PREFIX_PATTERN would incorrectly match as
        # user input, preventing COMPLETED detection.
        # Only apply the cutoff when TUI footer indicators are actually present
        # to avoid over-excluding in short outputs or test fixtures.
        all_lines = clean_output.splitlines()
        tui_footer_detected = any(
            re.search(TUI_FOOTER_PATTERN, line) for line in all_lines[-IDLE_PROMPT_TAIL_LINES:]
        )

        if tui_footer_detected:
            cutoff_pos = _compute_tui_footer_cutoff(all_lines)
        else:
            cutoff_pos = len(clean_output)

        last_user = None
        for match in re.finditer(USER_PREFIX_PATTERN, clean_output, re.IGNORECASE | re.MULTILINE):
            if match.start() < cutoff_pos:
                last_user = match

        output_after_last_user = clean_output[last_user.start() :] if last_user else clean_output
        # Skip MCP tool-call markers — those mark "model invoked a tool", not
        # "model has replied", and shouldn't gate WAITING/ERROR detection.
        assistant_after_last_user = bool(
            last_user and _find_assistant_marker(output_after_last_user) is not None
        )

        # Startup states, resolved ONCE and positionally, by the same function the
        # startup handler uses (``_live_startup_block``): trust wording (the menu
        # uses › which matches the idle prompt pattern, and PROCESSING_PATTERN
        # matches "running" in "You are running Codex in..."), the v2/v3 dialogs, the
        # update dialog, the login menu, or a modal mid-redraw. Each is only
        # WAITING when it is the LOWEST thing drawn; the idle composer takes part
        # in that ordering, so the option line a dismissed v0.130+ trust dialog
        # leaves above the composer is history, not a prompt (round-5 review of
        # #731). Bottom-anchored: a live dialog is in view by definition.
        bottom_region = "\n".join(clean_output.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        startup_state = _live_startup_block(bottom_region)
        if startup_state in ("trust", "update", "login"):
            return TerminalStatus.WAITING_USER_ANSWER
        # ``transitional`` is a STARTUP-ONLY answer. It names a lone recognised
        # header with no completing footer/menu -- during startup that is a modal
        # mid-redraw, but on an initialized terminal it is the model QUOTING a
        # startup phrase mid-turn ("Do you trust the contents of this
        # directory?", "Sign in with ChatGPT", "Update available! X -> Y" in
        # assistant prose), and mapping it to WAITING here flipped PROCESSING
        # frames to WAITING_USER_ANSWER on the always-on status path (round-7
        # review of #731). The complete blocks above corroborate themselves with
        # their footer/menu; a lone header corroborates nothing, so once
        # initialization is over it falls through to the ordinary classification.
        # Startup keeps the conservative reading: ``initialize()``'s readiness
        # wait may accept the frame, and its post-readiness startup-state check
        # re-reads until the frame resolves.
        if startup_state == "transitional" and not self._initialized:
            return TerminalStatus.WAITING_USER_ANSWER

        if _has_approval_modal_in_bottom(clean_output):
            return TerminalStatus.WAITING_USER_ANSWER

        # Runtime approval prompt as codex-cli 0.147.0 actually renders it -- a
        # numbered menu, not the boxed modal above. This is the check that fires on
        # a current-Codex approval; without it a live prompt classified as IDLE
        # (verified against the live capture in
        # test/providers/fixtures/codex_approval_modal_raw.txt), because the
        # prompt's own "› 1. Yes, proceed (y)" cursor line is both the last
        # USER_PREFIX_PATTERN match and an idle-prompt match, so the classification
        # below saw a user message with no reply after it. IDLE is as dangerous as
        # COMPLETED here: both tell the conductor the pane is free.
        #
        # Placed after the legacy modal check and before the idle classification,
        # for the same reason: the composer and status bar keep rendering while the
        # prompt is up, so the idle-prompt check cannot see the block.
        #
        # Structural, not title-driven: see _has_approval_prompt_in_bottom. Both
        # this buffer path and get_status_from_screen's rendered-screen path reach
        # it through this one call, so the two cannot disagree.
        if _has_approval_prompt_in_bottom(clean_output):
            return TerminalStatus.WAITING_USER_ANSWER

        # Check bottom of captured output for idle prompt.
        # With --no-alt-screen, scrollback contains history so we can't anchor
        # to end-of-string. Instead, check only the last few lines.
        bottom_lines = clean_output.strip().splitlines()[-IDLE_PROMPT_TAIL_LINES:]
        has_idle_prompt_at_end = any(
            re.match(rf"\s*{IDLE_PROMPT_PATTERN}", line, re.IGNORECASE) for line in bottom_lines
        )

        # A bordered idle composer may extend beyond the bounded tail
        # when blank rows separate it from the status bar.
        if not has_idle_prompt_at_end and tui_footer_detected:
            footer_start = _tui_status_bar_start(all_lines)
            if footer_start is not None:
                has_idle_prompt_at_end = (
                    _find_bordered_idle_composer(all_lines, footer_start) is not None
                )

        # Only treat ERROR/WAITING prompts as actionable if they appear after the last user message
        # and are not part of an assistant response.
        if last_user is not None:
            if not assistant_after_last_user:
                if re.search(
                    WAITING_PROMPT_PATTERN,
                    output_after_last_user,
                    re.IGNORECASE | re.MULTILINE,
                ):
                    return TerminalStatus.WAITING_USER_ANSWER
                if re.search(
                    ERROR_PATTERN,
                    output_after_last_user,
                    re.IGNORECASE | re.MULTILINE,
                ):
                    return TerminalStatus.ERROR
        else:
            if re.search(WAITING_PROMPT_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE):
                return TerminalStatus.WAITING_USER_ANSWER
            if re.search(ERROR_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE):
                return TerminalStatus.ERROR
        # On a release that draws COMPLETION_FOOTER_PATTERN, only the footer
        # (or an error cell) ends a turn. The text before the composer is the
        # current turn: from the last user message, or the whole frame when
        # that message has scrolled away.
        turn_text = clean_output[last_user.start() if last_user else 0 : cutoff_pos]
        turn_ended = footer_mode and (
            self._empty_current_dispatch(clean_output)
            or (
                self._has_current_turn_activity(clean_output)
                and _turn_ended_with_footer(
                    turn_text,
                    self._codex_version,
                    from_user_message=last_user is not None,
                )
            )
        )
        # A refusal brings its own evidence that it is new (see
        # _refusal_ended_turn), so it skips the activity check. It needs the
        # composer under it, though: Codex writes the refusal before it draws
        # the bottom pane, which may be the picker.
        refusal_ended = footer_mode and self._refusal_ended_turn(turn_text, clean_output)
        # A spinner above the footer of a finished turn is history, for example
        # a spinner line that a tool result quotes.
        live_spinner = not (turn_ended or refusal_ended) and (
            re.search(TUI_PROGRESS_PATTERN, tail_output, re.MULTILINE) is not None
        )
        if footer_mode and not tui_footer_detected:
            # initialize() saw this release draw a status bar under the composer,
            # and every settled frame has one. Without it, the frame is a redraw
            # in progress, or the bar does not fit the pane any more. A footer
            # or a spinner still decides. Otherwise UNKNOWN keeps the last
            # status: StatusMonitor never lets UNKNOWN replace a known status.
            # PROCESSING here would use up the arm that notify_input_sent() sets
            # before a paste, and the real PROCESSING of the turn would then be
            # refused.
            if turn_ended or self._turn_ended_above_composer(clean_output):
                return TerminalStatus.COMPLETED
            return TerminalStatus.PROCESSING if live_spinner else TerminalStatus.UNKNOWN
        if has_idle_prompt_at_end:
            # Check for TUI progress indicator ("• Working (0s • esc to interrupt)").
            # With --no-alt-screen, the TUI footer (› hint + status bar) is always
            # rendered at the bottom, even during processing. The • in the progress
            # spinner matches ASSISTANT_PREFIX_PATTERN, causing a false COMPLETED.
            # Detect the spinner and return PROCESSING before checking for COMPLETED.
            if live_spinner:
                return TerminalStatus.PROCESSING

            if turn_ended or refusal_ended:
                return TerminalStatus.COMPLETED
            if footer_mode and not re.search(ERROR_CELL_PATTERN, turn_text, re.MULTILINE):
                if last_user is not None:
                    # The turn is in progress when Codex has drawn a row under
                    # the user message: a spinner, a tool row, or the reply.
                    # With nothing under it, the frame is a redraw, or Codex has
                    # not drawn the first row yet: no evidence either way.
                    user_line_end = turn_text.find("\n")
                    if user_line_end != -1 and re.search(
                        TURN_ACTIVITY_PATTERN, turn_text[user_line_end:], re.MULTILINE
                    ):
                        return TerminalStatus.PROCESSING
                    return TerminalStatus.UNKNOWN
                if not re.search(CODEX_WELCOME_PATTERN, turn_text):
                    # The user message has scrolled away, and no footer is
                    # drawn under the reply yet. Only a terminal that has not
                    # had a turn shows the startup banner instead.
                    return TerminalStatus.PROCESSING

            # Consider COMPLETED only if we see an assistant marker (skipping
            # MCP tool-call markers) after the last user message. Without the
            # tool-call filter, "• Called <server>.<tool>(...)" emitted before
            # the model has actually replied would trip COMPLETED prematurely.
            if last_user is not None:
                if _find_assistant_marker(clean_output[last_user.start() :]) is not None:
                    return TerminalStatus.COMPLETED

                return TerminalStatus.IDLE

            # No user-message marker in the cleaned buffer. Two cases:
            # - Fresh init: no assistant content either → IDLE.
            # - Long-running response: the › user marker has been evicted from
            #   the rolling state buffer by the time the response settles, but an
            #   assistant bullet is still visible. Without this branch we'd
            #   return IDLE forever and ``wait_for_status(completed)`` in the
            #   e2e tests would time out.
            # Search above the TUI footer cutoff so the › suggestion-hint and
            # status-bar lines aren't confused with a model reply.
            #
            # A frame that still shows the welcome banner with no user cell on
            # it has had no turn at all, so its bullets are the account notices
            # Codex prints into its startup chrome, not a reply whose marker
            # scrolled away (#739): a notice bullet here answered COMPLETED for
            # a worker that was never given a task. IDLE is the honest verdict
            # and still satisfies initialize()'s {IDLE, COMPLETED} wait. The
            # eviction case this branch exists for cannot look like this -- a
            # transcript long enough to evict its user marker has pushed the
            # banner out of the buffer too.
            if _find_assistant_marker(
                clean_output[:cutoff_pos]
            ) is not None and not _is_pre_turn_startup_frame(clean_output):
                return TerminalStatus.COMPLETED
            return TerminalStatus.IDLE

        # If we're not at an idle prompt and we don't see explicit errors/permission prompts,
        # assume the CLI is still producing output.
        return TerminalStatus.PROCESSING

    def get_status_from_screen(self, screen_lines: list[str]) -> TerminalStatus:
        """Detect status from the current pyte-composited Codex viewport.

        Codex's existing detector is line-oriented and already understands its
        trust/update dialogs, progress spinner, idle composer, and completed
        response markers. Remove pyte's blank padding rows and reuse that
        detector against the rendered screen; cursor-erased startup frames are
        absent here, which prevents a stale spinner from pinning PROCESSING.
        """
        rows = [line.rstrip() for line in screen_lines]
        while rows and not rows[-1].strip():
            rows.pop()
        if not rows:
            return TerminalStatus.UNKNOWN
        return self._get_status("\n".join(rows), rendered=True)

    def probe_processing_from_screen(self, screen_lines: list[str]) -> bool:
        """Report whether a half-drawn Codex frame shows a working turn.

        Positive evidence only: the progress row must actually be drawn. The
        normal detector answers PROCESSING for two different reasons — a
        detected spinner, and the catch-all at the end of get_status for a frame
        that simply has no idle composer at the bottom. The second is right for
        settled detection but wrong here, because a partial redraw that erases
        the composer while the previous response is still on screen carries no
        evidence of new work; taken as busy it consumes the monitor's dispatch
        arm, after which the restored old completion latches and the genuine
        spinner that follows is refused.

        Requiring TUI_PROGRESS_PATTERN first, then keeping only a PROCESSING
        verdict from the full detector, means the trust prompt, login menu,
        approval dialog and error guards still get the final say on a frame that
        does contain a spinner, without inheriting the no-composer fallback.

        Pure: it matches patterns against the text it is handed and touches no
        turn bookkeeping, so a verdict the monitor discards changes nothing.
        """
        rows = [line.rstrip() for line in screen_lines]
        while rows and not rows[-1].strip():
            rows.pop()
        if not rows:
            return False
        frame = "\n".join(rows)
        if not re.search(TUI_PROGRESS_PATTERN, frame, re.MULTILINE):
            return False
        return self._get_status(frame, rendered=True) == TerminalStatus.PROCESSING

    def extract_current_composer(self, rendered_pane: str) -> Optional[str]:
        """Return Codex's bottom composer without admitting transcript prompts.

        A status-looking row contiguous with a draft is visually ambiguous and
        is preserved. A blank separator is needed to exclude arbitrary status
        copy; this text capture cannot prove the exact boundary otherwise.
        """
        lines = rendered_pane.splitlines()
        boxed = _composer_between_rules(lines)
        if boxed is not None:
            return boxed
        footer_index = _tui_status_bar_start(lines)
        if footer_index is None:
            return None

        composer_index = next(
            (
                index
                for index in range(footer_index - 1, -1, -1)
                if re.match(rf"^\s*{IDLE_PROMPT_PATTERN}", lines[index])
            ),
            None,
        )
        if composer_index is None:
            return None

        composer_lines = lines[composer_index:footer_index]
        if not composer_lines:
            return ""
        first_composer_line = composer_lines[0]
        if re.match(IDLE_PROMPT_STRICT_PATTERN, first_composer_line) or re.match(
            STARTUP_IDLE_PLACEHOLDER_PATTERN, first_composer_line
        ):
            return ""
        composer = "\n".join(composer_lines).rstrip()
        rows = composer.splitlines()
        if (
            len(rows) > 1
            and re.search(r"·\s+[~/]", rows[-1])
            and re.search(r"\?\s+for shortcuts", lines[footer_index])
        ):
            # This last row can be either a status bar or draft continuation.
            return _ComposerWithAmbiguousTail(composer, "\n".join(rows[:-1]))
        return composer

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Extract Codex's final response from terminal output.

        Supports two output formats:
        - Label style: "You ...\\nassistant: response\\n❯" (synthetic/test format)
        - Bullet style: "› user message\\n• response\\n›" (real Codex interactive mode)

        Primary approach: find the last user message and extract everything between
        the end of that line and the next empty idle prompt.
        Fallback: use assistant marker based extraction when no user message is found.
        """
        # Strip ALL terminal escape sequences, not just SGR colour codes. The
        # narrow ANSI_CODE_PATTERN (``\x1b[...m``) leaves cursor-movement (H),
        # erase (K), and scroll CSI sequences in place; codex's TUI emits those
        # heavily, so an SGR-only strip returned raw escape garbage
        # (``[49;2H[K[38;2;...m``) as the "response", failing extraction. Use
        # the shared strip which also normalises \r and column-1 cursor moves to
        # newlines — this is fed a tmux capture-pane render (already laid out),
        # so the line-based extraction below still anchors correctly.
        # Ignore blank viewport padding when locating the bounded footer tail.
        clean_output = strip_terminal_escapes(script_output).rstrip()

        # Use the same dispatch/footer evidence as status classification so an
        # empty turn returns an actual empty string instead of the CAO annotation.
        if self._ends_turns_with_footer and self._empty_current_dispatch(clean_output):
            return ""

        # Primary: find last user message, extract response between it and idle prompt.
        # Exclude the Codex TUI footer from user-message matching when detected.
        # With the status bar clipped, also cut a trailing idle composer row
        # (empty or a placeholder hint), but keep a submitted prompt.
        all_lines = clean_output.splitlines()
        tui_footer_detected = any(
            re.search(TUI_FOOTER_PATTERN, line) for line in all_lines[-IDLE_PROMPT_TAIL_LINES:]
        )
        composer_start = _find_bordered_idle_composer(all_lines, len(all_lines))

        if tui_footer_detected:
            cutoff_pos = _compute_tui_footer_cutoff(all_lines)
        elif composer_start is not None:
            cutoff_pos = len(
                "\n".join(all_lines[: _include_background_notice(all_lines, composer_start)])
            )
        else:
            cutoff_pos = len(clean_output)
            lines_with_ends = clean_output.splitlines(keepends=True)
            last_non_blank_idx = next(
                (
                    idx
                    for idx in range(len(lines_with_ends) - 1, -1, -1)
                    if lines_with_ends[idx].strip()
                ),
                None,
            )
            if last_non_blank_idx is not None:
                last_line = lines_with_ends[last_non_blank_idx].rstrip("\r\n")
                with self._dispatch_lock:
                    dispatched_message = self._dispatch_message
                matches_dispatched = bool(
                    dispatched_message and _dispatched_echoes([last_line], dispatched_message)
                )
                is_strict_idle = re.match(IDLE_PROMPT_STRICT_PATTERN, last_line) is not None
                # The composer is drawn at column 0; an indented row is reply text.
                is_idle_placeholder = (
                    not matches_dispatched
                    and not last_line[:1].isspace()
                    and re.match(STARTUP_IDLE_PLACEHOLDER_PATTERN, last_line) is not None
                )
                if is_strict_idle or is_idle_placeholder:
                    cutoff_pos = sum(len(line) for line in lines_with_ends[:last_non_blank_idx])

        user_matches = [
            m
            for m in re.finditer(USER_PREFIX_PATTERN, clean_output, re.IGNORECASE | re.MULTILINE)
            if m.start() < cutoff_pos
        ]

        if user_matches:
            last_user = user_matches[-1]
            turn_slice = clean_output[last_user.start() : cutoff_pos]
            refusal_match = _find_terminal_content_refusal(turn_slice)

            if refusal_match is not None:
                refusal_text = _extract_content_refusal_cell(turn_slice, refusal_match)
                if refusal_text:
                    return refusal_text

            # Extraction uses a stricter anchor than status detection: skip MCP
            # calls and the complete native activity cells before the model's
            # actual reply, while preserving ambiguous compact groups.
            asst_after_user = _find_response_marker(clean_output[last_user.start() :])

            if asst_after_user:
                response_start = last_user.start() + asst_after_user.start()
            else:
                # No assistant marker found; fall back to skipping one line
                user_line_end = clean_output.find("\n", last_user.start())
                if user_line_end == -1:
                    user_line_end = len(clean_output)
                response_start = user_line_end + 1

            # Find extraction boundary: empty idle prompt or TUI footer area.
            # With --no-alt-screen, the TUI footer (› hint + status bar) has no
            # empty idle prompt. Use cutoff_pos as the boundary when TUI is present.
            idle_after = _strict_idle_prompt_start(clean_output[response_start:])
            end_pos = cutoff_pos
            if idle_after is not None:
                end_pos = min(end_pos, response_start + idle_after)

            response_text = clean_output[response_start:end_pos].strip()

            if response_text:
                # Strip "assistant:" prefix if present (label format)
                response_text = re.sub(
                    r"^(?:assistant|codex|agent)\s*:\s*",
                    "",
                    response_text,
                    count=1,
                    flags=re.IGNORECASE,
                )
                return self._strip_completion_footer(response_text)

        # Fallback: assistant marker based extraction (no user message found).
        # Filter out "• Called <tool>(...)" MCP tool call markers so we anchor
        # on the model's actual reply, not tool output.
        clean_output = clean_output[:cutoff_pos]
        refusal_match = _find_terminal_content_refusal(clean_output)
        if refusal_match is not None and not re.search(
            USER_PREFIX_PATTERN, clean_output[refusal_match.end() :], re.IGNORECASE | re.MULTILINE
        ):
            refusal_text = _extract_content_refusal_cell(clean_output, refusal_match)
            if refusal_text:
                return refusal_text
        all_matches = list(
            re.finditer(ASSISTANT_PREFIX_PATTERN, clean_output, re.IGNORECASE | re.MULTILINE)
        )
        matches = []
        for m in all_matches:
            line_end = clean_output.find("\n", m.start())
            if line_end == -1:
                line_end = len(clean_output)
            line = clean_output[m.start() : line_end]
            if re.match(MCP_TOOL_CALL_PATTERN, line):
                continue
            matches.append(m)

        if not matches:
            raise ValueError("No Codex response found - no assistant marker detected")

        last_match = matches[-1]
        start_pos = last_match.end()

        idle_after = _strict_idle_prompt_start(clean_output[start_pos:])
        end_pos = start_pos + idle_after if idle_after is not None else len(clean_output)

        final_answer = self._strip_completion_footer(clean_output[start_pos:end_pos])

        if not final_answer:
            raise ValueError("Empty Codex response - no content found")

        return final_answer

    def _strip_completion_footer(self, text: str) -> str:
        """Remove the completion footer, the last row of a finished turn, from a reply."""
        lines = text.rstrip().split("\n")
        if (
            self._ends_turns_with_footer
            and len(lines) > 1
            and _is_completion_footer(lines[-1], self._codex_version)
        ):
            lines = lines[:-1]
        return "\n".join(lines).strip()

    def exit_cli(self) -> str:
        """Get the command to exit Codex CLI."""
        return "/exit"

    def cleanup(self) -> None:
        """Clean up Codex CLI provider."""
        self._initialized = False
        with self._dispatch_lock:
            self._dispatch_message = None
            self._pre_dispatch_body = None
            self._attribution_available = False
            self._refusal_before = None
        # Remove the developer_instructions temp file written by _build_codex_command, if any --
        # same convention claude_code.py's own cleanup() uses for its analogous .prompt file.
        # Path comes from _developer_instructions_file_path() (single source of truth shared
        # with _build_codex_command) so the write site and the cleanup site can't drift apart.
        try:
            self._developer_instructions_file_path().unlink(missing_ok=True)
        except OSError:
            pass
