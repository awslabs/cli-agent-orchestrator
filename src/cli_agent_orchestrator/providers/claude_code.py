"""Claude Code provider implementation."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import socket
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Optional, Tuple
from uuid import uuid4

from libtmux.exc import LibTmuxException

if TYPE_CHECKING:
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

from cli_agent_orchestrator.agent_plugins.mcp_delivery import with_plugin_mcp as _with_plugin_mcp
from cli_agent_orchestrator.backends.base import (
    InputNotSentError,
    TerminalBackendError,
    TerminalReplyTimeoutError,
)
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.constants import CAO_HOME_DIR
from cli_agent_orchestrator.models.provider_context import (
    CLAUDE_CACHE_TTL,
    CLAUDE_COMPACT_TOKENS,
    validate_profile_context,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import BaseProvider, ComposerPasteToken
from cli_agent_orchestrator.services.settings_service import get_server_settings
from cli_agent_orchestrator.telemetry import launch as telemetry_launch
from cli_agent_orchestrator.utils import agent_profiles
from cli_agent_orchestrator.utils.mcp_resolution import (
    forward_local_token_ref,
    forward_terminal_identity,
    resolve_mcp_server_config,
)
from cli_agent_orchestrator.utils.stop_hook import stop_hook_settings
from cli_agent_orchestrator.utils.terminal import wait_for_shell, wait_until_status
from cli_agent_orchestrator.utils.text import plain_screen_text, strip_terminal_escapes

logger = logging.getLogger(__name__)

# Serializes concurrent _ensure_skip_bypass_prompt_setting() read-modify-writes to
# ~/.claude/settings.json -- after the async conversion, N concurrent inits can run this
# in N threads (via asyncio.to_thread). An unlocked read-modify-write can race: one
# thread reads while another is mid-write, or two threads read the same pre-image and
# the later write drops the earlier one's key.
_SETTINGS_WRITE_LOCK = threading.Lock()

# The flag that makes Claude Code show its "Bypass Permissions mode" warning, and
# the only reason CAO ever writes ~/.claude/settings.json.
BYPASS_PERMISSIONS_FLAG = "--dangerously-skip-permissions"
_SOCKET_TIMEOUT = 2.0
_SOCKET_FALLBACK_ROOT = Path("/tmp")


class SocketPreWriteError(OSError):
    """The socket received no bytes, so delivery can fall back to the terminal."""


def _socket_directories(uid: Optional[int]) -> list[Path]:
    """List possible inbox locations without modifying the filesystem.

    :param uid: Owner of the runtime and fallback directories, if available.
    :returns: Candidate directories in launch order.
    """
    directories = [CAO_HOME_DIR / "tmp"]
    if uid is not None:
        name = f"cao-sock-{uid}"
        runtime = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
        if runtime.is_absolute():
            try:
                root = os.lstat(runtime)
            except OSError as exc:
                logger.debug("Runtime directory unavailable: %s", exc)
            else:
                mode = root.st_mode
                if stat.S_ISDIR(mode) and root.st_uid == uid and stat.S_IMODE(mode) == 0o700:
                    directories.append(runtime / name)
        directories.append(_SOCKET_FALLBACK_ROOT / name)
    return directories


def _prepare_socket(terminal_id: str) -> Path | None:
    """Reserve a private inbox path within the macOS socket length limit.

    :param terminal_id: Local terminal identifier.
    :returns: A free socket path, or None for PTY-only launches.
    """
    uid = os.getuid() if hasattr(os, "getuid") else None
    for directory in _socket_directories(uid):
        path = directory / f"{terminal_id}.sock"
        if path.parent != directory or len(os.fsencode(path)) > 96:
            continue
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode) or (uid is not None and info.st_uid != uid):
                logger.warning("Unsafe Claude Code socket directory: %s", directory)
                if directory == CAO_HOME_DIR / "tmp":
                    return None
                continue
            if stat.S_IMODE(info.st_mode) != 0o700:
                os.chmod(directory, 0o700)
            path.unlink(missing_ok=True)
            return path
        except OSError as exc:
            logger.warning("Claude Code socket unavailable: %s", exc)
    return None


class _SettingsUnusable(Exception):
    """``~/.claude/settings.json`` exists but CAO must not write it.

    Raised, never swallowed, by the code that handles that file: the caller
    leaves the file exactly as it is. The message never carries the file's
    content. ``claude_code_complains`` is True when Claude Code reads the same
    fault itself (a file it cannot parse), False when it does not (a read-only
    file is fine to read).
    """

    def __init__(self, message: str, claude_code_complains: bool = True):
        super().__init__(message)
        self.claude_code_complains = claude_code_complains


def _reject_non_json_constant(name: str) -> None:
    """``parse_constant`` hook: ``NaN``, ``Infinity`` and ``-Infinity`` are not JSON.

    Python's ``json.load`` accepts them, so without this hook CAO would treat a file
    Claude Code rejects as usable and write it back.
    """
    raise ValueError(f"{name} is not JSON")


def _parse_json_int(text: str) -> Any:
    """``parse_int`` hook: an integer past Python's digit limit is valid JSON.

    From Python 3.11 ``int()`` raises ``ValueError`` for more than 4300 digits, so
    ``json.load`` would call a valid file "not valid JSON". Claude Code reads such a
    number, so it is the same case as ``1e400``: return infinity, which loads fine and
    later fails the ``allow_nan=False`` write-back, leaving the file as it is.
    """
    try:
        return int(text)
    except ValueError:
        return float("inf")


# Sentinel so _build_claude_command can tell "caller passed no profile, load it"
# from "caller explicitly passed None" (native/missing profile). initialize()
# loads the profile once and passes it in; direct callers omit it and get a
# load. NOT a candidate for removal in favor of a plain `None` default: that
# would make _build_claude_command reload the profile from disk a SECOND time
# whenever initialize() already resolved it to None (no CAO profile found),
# reintroducing the double-disk-read this sentinel exists to prevent.
_UNSET: Any = object()


# Custom exception for provider errors
class ProviderError(Exception):
    """Exception raised for provider-specific errors."""

    pass


# Regex patterns for Claude Code output analysis
ANSI_CODE_PATTERN = r"\x1b\[[0-9;]*m"
RESPONSE_PATTERN = r"⏺(?:\x1b\[[0-9;]*m)*\s+"  # Handle any ANSI codes between marker and text
# Shared shape of the reasoning-effort footer's tail, e.g. "high · /effort" or
# "xhigh · /effort". "\w+" matches the effort level generically (any name, not
# just "high") rather than enumerating known levels. End-anchored so it only
# describes a line that IS ENTIRELY this shape; a genuine response that merely
# mentions "/effort" in prose (e.g. "Run /effort to change settings") does not
# end the line with "<word> · /effort" and is unaffected.
#
# _ANSI_OPT is spliced between every token: real capture-pane -e output (used
# by extraction, per this module's docstring guidance) re-renders the pane's
# SGR color state, so this exact chrome line arrives wrapped in color codes,
# e.g. "\x1b[38;5;246m● high · /effort\x1b[39m" — a trailing reset directly
# after "/effort" (GH #459 follow-up). Without this, the reset defeats the
# "[ \t]*$" end anchor and the exclusion silently stops firing on styled
# output, even though it passes on the plain-text unit fixtures.
#
# Every run here is possessive (``*+``/``++``): each is followed by a token it
# cannot consume (ESC after blanks, a word character after SGR codes, "·" after
# a word...), so giving characters back can never produce a match, and refusing
# to removes the backtracking. Before, a response marker followed by a long run
# of SGR codes re-ran this lookahead tail once per code the outer run gave back:
# quadratic in the run (CWE-1333).
_ANSI_OPT = r"(?:\x1b\[[0-9;]*m)*+"
_EFFORT_FOOTER_TAIL = (
    _ANSI_OPT
    + r"\w++"
    + _ANSI_OPT
    + r"[ \t]*+·[ \t]*+"
    + _ANSI_OPT
    + r"/effort"
    + _ANSI_OPT
    + r"[ \t]*+$"
)
# Response marker at the START of a line, for message EXTRACTION only (not
# status detection). Matches the legacy "⏺" (U+23FA) and the newest TUI's
# "●" (U+25CF) response glyphs. Anchored to line start (MULTILINE) so a
# mid-line "●" — e.g. the footer effort indicator "… esc to interrupt ● high
# · /effort" — is NOT mistaken for a response marker.
#
# On Claude Code v2.1.212+ the same footer can instead render on its OWN line
# at column 0 — "● high · /effort" — where the line-start anchor no longer
# protects against it (GH #459: this false-matched as a response marker, so
# get_status() reported COMPLETED while the worker was still processing,
# causing handoff to paste a premature "/exit"). The negative lookahead below
# guards that exact shape. It sits right after the glyph (+ optional ANSI),
# BEFORE the trailing "\s+" — placing it AFTER "\s+" instead lets that greedy
# "\s+" backtrack by one space to dodge the lookahead whenever the footer has
# more than one space after the glyph, silently reopening the false match.
#
# Kept separate from RESPONSE_PATTERN so get_status's legacy ⏺-COMPLETED check
# is unaffected (adding "●" there could fire COMPLETED mid-stream while a
# response is still rendering).
EXTRACTION_RESPONSE_PATTERN = re.compile(
    r"^[ \t]*+" + _ANSI_OPT + r"[⏺●]" + _ANSI_OPT + r"(?![ \t]*+" + _EFFORT_FOOTER_TAIL + r")\s+",
    re.MULTILINE,
)
# Own-line effort-footer, e.g. "● high · /effort" (glyph + the tail shape
# above). Standalone (not a lookahead) so get_status()'s box-walk can skip past
# this exact chrome line while searching for a live spinner (GH #459). Shares
# _EFFORT_FOOTER_TAIL with EXTRACTION_RESPONSE_PATTERN instead of duplicating
# the shape.
EFFORT_FOOTER_LINE_PATTERN = re.compile(r"^[ \t]*[⏺●][ \t]*" + _EFFORT_FOOTER_TAIL, re.MULTILINE)
# Match Claude Code processing spinners:
# - Old format: "✽ Cooking… (esc to interrupt)" / "✶ Thinking… (esc to interrupt)"
# - New format: "✽ Cooking… (6s · ↓ 174 tokens · thinking)"
# - Minimal format: "✻ Orbiting…" (no parenthesized status)
# Common: spinner char + text + ellipsis, optionally followed by parenthesized status
# The leading class includes the ASCII asterisk "*" (U+002A): the newest
# Claude Code TUI cycles its spinner glyph through "· ✢ * ✶ ✻ ✽", so ~1 in 6
# captured frames shows a bare "*". Omitting it left a live "* Cultivating…"
# frame invisible to every processing detector (false IDLE/COMPLETED mid-turn).
#
# Anchored at the start of the line, with the spinner itself in group 1 (read
# it through _iter_spinner_matches). Unanchored, the search restarted at every
# glyph on a line and re-scanned the rest of the line for the ellipsis each
# time: quadratic in the line's length (CWE-1333). The first glyph on a line
# stands for all of them -- an ellipsis after any later glyph is also after the
# first -- so group 1 is exactly the match the unanchored form returned.
PROCESSING_PATTERN = r"(?m)^[^✶✢✽✻✳·*\n]*+([✶✢✽✻✳·*][^\n]*\u2026)"
# Structural PROCESSING indicator (reference pattern — get_status uses an
# inline last-separator-anchored version to avoid false positives from
# mid-conversation compaction events like "✢ Compacting conversation…"):
# a spinner line (spinner char + … ) immediately before the ────────
# separator, allowing 0–2 blank lines between them.
THINKING_BEFORE_SEPARATOR_PATTERN = re.compile(
    r"[^\n]*[✶✢✽✻✳·][^\n]*\u2026[^\n]*\n(?:[^\n]*\n){0,2}(?:\x1b\[[0-9;]*m)*\u2500{20,}",
    re.MULTILINE,
)
IDLE_PROMPT_PATTERN = r"[>❯][\s\xa0]"  # Handle both old ">" and new "❯" prompt styles
# Broadened beyond the original arrow-key-navigate footer to also catch the "Enter to confirm ·
# Esc to cancel" footer Ink's Select component renders for a plain numbered/lettered choice --
# confirmed live via a real, deterministic repro (CLAUDE_CODE_FORCE_FULLSCREEN_UPSELL=1, the CLI's
# own env var for forcing its "Try the new fullscreen renderer?" first-run upsell, found via
# `strings` on the installed binary) that this exact footer text is what a brand-new,
# never-before-seen CLI prompt used, distinct wording from the arrow-navigable case. This is
# deliberately generic CHROME text, not any one prompt's own wording -- the point is to classify a
# FUTURE, still-unrecognized choice-type prompt as WAITING_USER_ANSWER too, not just the specific
# prompts this file happens to already special-case by name below. The plan dialog can also
# carry a footer this pattern reads (2.1.351 draws "... · esc to cancel" under it), so the two do
# overlap: the AG-UI bridge checks the plan dialog FIRST (see _classify_local in
# services/agui/handoff_approval.py), and its approve walks to a verified row instead of
# pressing a bare Enter. TRUST_PROMPT_PATTERN/BYPASS_PROMPT_PATTERN are explicitly excluded
# below so the trust/bypass dialogs -- which this file DOES actively dismiss, in
# _handle_startup_prompts -- are never reported as WAITING_USER_ANSWER while still unaccepted.
#
# "Enter to confirm" is anchored to the "[ \t]*·" that follows it in both live-captured footers
# (e.g. "Enter to confirm · Esc to cancel") rather than matching the bare prose. A settled/completed
# turn whose response TEXT happens to contain "...press Enter to confirm your changes..." within
# the dialog_rows[-6:] window (get_status's last-6-lines anchor) is not followed by that chrome
# separator, so it no longer false-matches as WAITING_USER_ANSWER (see
# test_get_status_completed_response_mentioning_enter_to_confirm_is_not_waiting). Anchored to
# same-line whitespace only (round-3 review nit, gutosantos82) -- a bare "\s*" also matches
# newlines, so a completed turn whose bottom-chrome window happens to end "...Enter to confirm"
# with the next line starting "·" would still false-match; real footers always render the
# separator on the same line, so "[ \t]*" is strictly tighter with no loss of real-footer coverage.
# The "↑/↓ to navigate" arm has the same class of false-positive risk from agent prose (see the
# existing xfail test_agent_prose_with_nav_text_in_footer_false_waiting) but is left as-is here --
# out of scope for this fix, which only addresses the "Enter to confirm" case flagged in review.
#
# Claude Code tool-permission dialogs (e.g. Bash "Do you want to proceed?" and Write "Do you want
# to create <file>?") render a footer of hints joined by "·" instead of "↑/↓ to navigate" or
# "Enter to confirm ·". 2.1.310 drew "Esc to cancel · Tab to amend". 2.1.351 draws
# "tab to amend · ctrl+x r to report unwanted prompt · esc to cancel" (also seen without the
# middle hint): lower case, the other order, and an extra hint. So the permission arm is not a
# fixed string. It is a footer LINE: it starts at a line start, and "tab to amend" and "esc to
# cancel" are each a whole "·"-separated segment of it, in either order and any letter case, with
# any other hints between. Prose that mentions them is not a footer: a sentence has words before
# the phrase ("you can press Esc to cancel"), or after it ("..., all on one line."), and each
# phrase has to stand alone between separators. The two literal arms of 2.1.310 ("Enter to confirm
# ·" and "Esc to cancel · Tab to amend", case-sensitive, anywhere on a line) are kept exactly as
# they were, so a stream that places the footer mid-row still matches; "enter to confirm ·" gains
# a line-start form in any case, because 2.1.351 draws "enter to confirm · esc to cancel" (the
# workspace trust dialog, which CAO answers itself, is excluded below by its own, unchanged,
# case-sensitive pattern).
#
# This stays ONE regular expression because ``services/agui/handoff_approval.py`` searches the
# same string to give an interrupt its reason. The scoped flags ``(?im:...)`` keep it independent
# of the flags a caller passes.
#
# Claude Code 2.1.330 multi-question AskUserQuestion pages without previews render the footer
# "Enter to select · Tab/Arrow keys to navigate · Esc to cancel" (#896, captured live through
# herdr: test/providers/fixtures/claude_code_896_herdr_two_question_page1.txt), which none of the
# arms above match. The new arm does not match a bare "... to navigate" phrase: it requires the
# select hint, the chrome separator and the navigate hint in that order on ONE line
# ("Enter to select · <keys> to navigate"), the same same-line "[ \t]*·" anchoring as the
# "Enter to confirm" and "Tab to amend" arms. That adjacency is the stable part of the footer
# ("Esc to cancel" is not adjacent once "n to add notes" or "Tab to switch questions" sit between
# them), and prose has to quote the whole footer to trip it, not just mention arrow keys.
# "Tab/Arrow keys" is the captured wording. "Arrow keys", "Arrows" and "↑↓" are not captured
# here: they are the other navigate hints herdr's own Claude Code detection manifest
# (2026.10.11.1, rule live_blocked_form) pairs with "enter to select" for the same footer, and
# they ride on the same anchor.
#
# The first four arms are the pattern as it was before the reworded footers: the legacy
# footers, the footers CAO recognised before #1783 (the fourth is the AskUserQuestion
# "Enter to select ·" footer, #896). They are kept as ``LEGACY_WAITING_PATTERN`` so the AG-UI
# bridge can tell a dialog with a legacy footer (its approve is a bare Enter, as before, also on
# a raw screen where a legacy footer followed by blank rows used to be missed) from any other
# dialog (its approve needs a checked row, see ``cursor_option_text``).
LEGACY_WAITING_PATTERN = (
    r"↑/↓ to navigate"
    r"|Enter to confirm[ \t]*·"
    r"|Esc to cancel[ \t]*·[ \t]*Tab to amend"
    r"|Enter to select[ \t]*·[ \t]*(?:Tab/Arrow keys|[Aa]rrow keys|[Aa]rrows|↑↓) to navigate"
)
WAITING_USER_ANSWER_PATTERN = (
    LEGACY_WAITING_PATTERN
    + r"|(?im:^[ \t]*+enter to confirm[ \t]*·)"
    + r"|(?im:^[ \t]*+"
    + r"(?=(?:[ \t]*+(?!tab to amend[ \t]*+(?:·|$))"
    + r"[^\n·]*+·)*+[ \t]*+tab to amend[ \t]*+(?:·|$))"
    + r"(?=(?:[ \t]*+(?!esc to cancel[ \t]*+(?:·|$))"
    + r"[^\n·]*+·)*+[ \t]*+esc to cancel[ \t]*+(?:·|$))"
    + r"[^\n]{0,200}$)"
)
# Numbered choices with a cursor on one of them: the SHAPE of a choice dialog. The shape alone
# never decides a status (a numbered list typed into the composer looks the same without its
# rails). It decides one in two limited ways on the screen path: together with a last row in
# which "esc to cancel" or "tab to amend" is a whole segment, it reads a footer a narrow pane
# wrapped or cut as waiting (see _wrapped_or_cut_footer); and it is the test for warning that a
# dialog has a footer nobody has taught this file (see _warn_unrecognised_footer).
_CHOICE_CURSOR_ROW = re.compile(r"^[ \t]*[❯>][ \t]*\d+\.[ \t]+\S")
_CHOICE_ROW = re.compile(r"^[ \t]*(?:[❯>][ \t]*)?\d+\.[ \t]+\S")
_RAIL_ROW = re.compile(r"^[ \t]*[─╌━]{8,}")
# The two hints of a permission footer that stand alone as a whole "·"-separated segment. A
# trailing "…" (a footer cut by a narrow pane) is ignored.
_FOOTER_SEGMENTS = ("esc to cancel", "tab to amend")
_WARNED_FOOTERS_MAX = 32
_WARNED_FOOTER_CHARS = 120
PLAN_APPROVAL_PATTERN = r"Would you like to proceed\?"
# The last page of a multi-question AskUserQuestion (#896, Claude Code 2.1.330):
#
#   ←  ☒ Color  ☒ Size  ✔ Submit  →
#
#   Review your answers
#
#    ● Pick a color:
#      → Red
#    ● Pick a size:
#      → Small
#
#   ❯ 1. Submit answers
#     2. Cancel
#
# It has NO footer, so no arm of WAITING_USER_ANSWER_PATTERN can see it, and an Enter typed
# into it submits the answers. Matched by structure, not by phrase (see
# ``_review_answers_page_at_bottom``): the heading alone on a row, then the two choices as
# consecutive numbered rows.
REVIEW_ANSWERS_HEADING_PATTERN = re.compile(r"^[ \t]*Review your answers[ \t]*$")
REVIEW_ANSWERS_SUBMIT_PATTERN = re.compile(
    r"^[ \t]*(?:(?P<cursor>[❯>])[ \t]+)?1\.[ \t]+Submit answers[ \t]*$"
)
REVIEW_ANSWERS_CANCEL_PATTERN = re.compile(
    r"^[ \t]*(?:(?P<cursor>[❯>])[ \t]+)?2\.[ \t]+Cancel[ \t]*$"
)
# A row that starts with the prompt glyph: the input box, or an echoed user turn.
_PROMPT_ROW_PATTERN = re.compile(r"^[ \t]*[❯>](?:[\s\xa0]|$)")
# The tab row that heads every page of a multi-question AskUserQuestion, e.g.
# "←  ☒ Layout  ☒ Theme  ✔ Submit  →". The review page's heading is below it.
_ASK_TAB_ROW_PATTERN = re.compile(r"^[ \t]*←.*→[ \t]*$")
# How many NON-BLANK rows from the bottom the review page's two choices are looked for in:
# "1. Submit answers", "2. Cancel", the session-name rule a named session draws under them,
# and three rows for anything drawn under that. Counted in non-blank rows, not screen rows,
# because the page keeps the height of the tallest question page before it: the named-session
# capture (claude_code_896_herdr_review_page_named_session.txt) has 8 blank rows between
# "2. Cancel" and the rule. The heading above the choices has NO row budget: the page prints
# every question and answer in full, and a long one wraps, so its height is not bounded by
# the number of questions. The search for it stops at the dialog's own top instead (the tab
# row, or the rule above it), or at the first row of a read too short to show that top.
_REVIEW_ANSWERS_CHOICES_BOTTOM_ROWS = 6
# The rule a NAMED session draws as the last row under a dialog, e.g. "──────── my-session ─"
# (claude_code_896_herdr_named_session_*.txt). A plain rule has no text in it.
_SESSION_NAME_RULE_PATTERN = re.compile(r"^[ \t]*─{8,}[ \t]+\S(?:.*\S)?[ \t]+─+[ \t]*$")
# Workspace trust dialog. Claude Code 2.1.354 says "repository" instead of "folder" when it
# starts in a git worktree.
TRUST_PROMPT_PATTERN = r"Yes, I trust this (?:folder|repository)"
BYPASS_PROMPT_PATTERN = r"Yes, I accept"  # Bypass permissions confirmation dialog
# Claude Code's startup banner. A resumed session is ready on it; on a fresh launch it
# only starts the startup handler's idle-gap clock (see _handle_startup_prompts).
STARTUP_BANNER_PATTERN = r"Welcome to|Claude Code v\d+"
# The rest of that dialog's shape, as recorded from Claude Code 2.1.352
# (test/providers/fixtures/claude_code_1781_bypass_dialog.txt): the title row is a
# "WARNING: ... Bypass Permissions mode" line, and the two options are a list with a
# choice cursor on one of them. The words are matched exactly as drawn (no case folding):
# "bypass permissions on" in the status line of a running session is a different thing,
# and so is the body text under the title, which says "In Bypass Permissions mode, ...".
# Literal words only, so the ReDoS guard has nothing to object to; the row logic is in
# _bypass_dialog_on_screen.
BYPASS_DIALOG_WARNING_WORD = "WARNING:"
BYPASS_DIALOG_MODE_WORDS = "Bypass Permissions mode"
BYPASS_DIALOG_OPTION_WORDS = ("No, exit", "Yes, I accept")
BYPASS_DIALOG_CURSOR_GLYPHS = "❯>"
# Bedrock model-upgrade nudge, e.g.
#
#   Newer Opus model available
#   Currently pinned: Opus 4.6
#   Latest available: Opus 5 (au.anthropic.claude-opus-5)
#   Update settings to use Opus 5? Claude Code will restart to apply.
#   ❯ 1. Yes
#     2. No
#
# Shown once per tier when the pinned ANTHROPIC_*_MODEL is older than the CLI's
# own default AND the account can actually invoke that newer model, so it is
# specific to Bedrock deployments that pin their models — exactly what a
# containerized fleet does. The title is matched (not the option labels) because
# the tier name varies and up to three of these can queue up back to back.
MODEL_UPGRADE_PROMPT_PATTERN = r"Newer \S+ model available"
_DIALOG_BOTTOM_LINES = 15
# Non-blank rows the bypass dialog may have from its "Yes, I accept" option to the bottom of
# the screen: the option itself and its one footer row ("enter to confirm · esc to cancel"),
# with one row of slack for a footer that wraps.
_BYPASS_DIALOG_ROWS_BELOW_OPTION = 3
IDLE_PROMPT_PATTERN_LOG = r"[>❯][\s\xa0]"  # Same pattern for log files
# New Claude Code TUI completion summary, e.g. "✻ Sautéed for 1s" /
# "✶ Cultivated for 12s". Unlike the active spinner (PROCESSING_PATTERN, which
# always ends with the … ellipsis), the summary is past-tense + "for Ns" with NO
# ellipsis. The newest TUI shows this (above an empty ❯ box) after a finished
# turn INSTEAD of the old ⏺ response marker, so it is the COMPLETED signal there.
# The ``·`` glyph is intentionally excluded from the leading class so footer
# lines like "high · /effort" cannot false-match.
#
# Anchored where a segment starts (a line start, or just after an ellipsis --
# the two characters the body cannot cross) and skipping possessively to the
# segment's first glyph. Unanchored, the search restarted at every glyph and
# re-scanned the rest of the segment for "for Ns": quadratic (CWE-1333). A
# summary after any later glyph in the segment is also after the first, so the
# pattern matches exactly where it did; its one caller only asks whether it does.
COMPLETION_SUMMARY_PATTERN = (
    r"(?m)(?:^|(?<=…))[^✶✢✽✻✳\n…]*+[✶✢✽✻✳][^\n…]*\bfor\s+\d+(?:\.\d+)?\s*s\b"
)
# get_status completion detection tolerates the duration being CLIPPED off by
# the raw redraw ("✻ Crunched for " with no "Ns"): past-tense glyph + "for",
# no ellipsis (so a live "…ing…" spinner never matches). · and * stay excluded
# so footer lines ("high · /effort") cannot false-match. Looser than
# COMPLETION_SUMMARY_PATTERN (which extraction keeps strict to trim only real
# stat lines), and only ever turns IDLE/PROCESSING into COMPLETED — the safe
# direction — and only after the live-spinner PROCESSING checks have passed.
#
# Anchored where a segment starts -- a line start or just after an ellipsis,
# the two characters the body cannot cross -- with the summary in group 1 (read
# it through _iter_spinner_matches). Unanchored, the search restarted at every
# glyph in a segment and re-scanned the rest of the segment for "for": quadratic
# (CWE-1333). A segment's first glyph stands for all of them, so group 1 is
# exactly the match the unanchored form returned.
GET_STATUS_COMPLETION_PATTERN = r"(?m)(?:^|(?<=…))[^✶✢✽✻✳\n…]*+([✶✢✽✻✳][^\n…]*\bfor\b)"
# Background-task wait line, e.g. "✻ Waiting for 1 dynamic workflow to finish".
# The newest TUI renders this while a backgrounded task (Workflow tool, bash
# task) keeps running AFTER the turn's text response has printed and the input
# box is already idle — the terminal looks "finished" (response + empty ❯ box)
# except for this one line. It carries NO ellipsis, so every spinner-based
# PROCESSING check misses it, and it satisfies GET_STATUS_COMPLETION_PATTERN's
# lenient glyph+"for" match ("✻ Waiting *for* 1 …"), so without special
# handling the whole frame reads COMPLETED while work continues (GH #392:
# the Runs board showed "Done" with the TUI footer at "2/3 agents done").
#
# Match shape (review-hardened, PR #393):
# - Start-of-line anchor + a REQUIRED tail keyword (workflow/task/background/
#   "to finish"), so a markdown bullet in a settled response body
#   ("* Waiting for review") can never match — an over-match here pins the
#   terminal at PROCESSING via the ready-latch (denial-of-progress).
# - The glyph class DELIBERATELY keeps "·" and "*", unlike
#   GET_STATUS_COMPLETION_PATTERN: the TUI cycles the glyph through
#   "· ✢ * ✶ ✻ ✽", and a single missed frame here would false-COMPLETE and
#   latch (the exact #392 bug) — the tail keywords carry the disambiguation
#   the completion pattern gets from excluding those glyphs.
# - "\xa0" is allowed as the gap, matching IDLE_PROMPT_PATTERN's handling of
#   the TUI's non-breaking-space rendering.
BACKGROUND_WAIT_PATTERN = re.compile(
    r"(?m)^[ \t\xa0]*[✶✢✽✻✳·*][ \t\xa0]+Waiting for\b"
    r"(?=[^\n]*\b(?:workflows?|tasks?|to finish|background)\b)"
)
# Agent panel row below the input box (Claude Code 2.1.348):
#   "  ● main"
#   "  ◯ general-purpose  Sleeping for 150 seconds        1m 38s · ↓ 28.4k tokens"
# The panel lists the main agent plus one row per RUNNING background agent. A
# finished agent's row is removed, and the whole panel goes away once none run.
# ●/◯ is the selection marker, so either glyph can start an agent row; "main" is
# the main agent itself. An agent row is the agent type, two or more spaces,
# then its description, which keeps the own-line effort footer
# ("● high · /effort") out.
BACKGROUND_AGENT_PANEL_ROW_PATTERN = re.compile(r"^[ \t]*[◯●][ \t]+(?!main\b)\S+[ \t]{2,}\S")
# End-of-turn summary as the newest line above the input box (GH #865):
# "✻ Worked for 4s · done 12:26 PM", or "✻ Crunched for " when the redraw clips
# the duration. The newest TUI draws no spinner while response text streams, so
# after a dispatch this line is the only evidence a turn ended; a box with
# anything else above it is a turn still in flight. · and * are also markdown
# bullets, so they count only with a full "for Ns" duration.
NEW_TUI_BOX_SUMMARY_PATTERN = re.compile(
    r"^[ \t]*(?:[✶✢✽✻✳][ \t]+(?!Waiting\b)\w+[ \t]+for\b"
    r"|[·*][ \t]+\w+[ \t]+for[ \t]+\d+(?:\.\d+)?[ \t]*s\b)"
)
# Chrome the TUI paints between the newest conversation line and the box.
NEW_TUI_BOX_CHROME_PATTERN = re.compile(r"^[ \t]*(?:⎿|tmux (?:detected|focus-events)\b)")
# A chrome row's WRAPPED CONTINUATION (PR #975 review, P2-2). "  ⎿  Tip: …" and
# "  ⎿  $ sleep 60 (27s)" put their text at column 5; when the line is wider
# than the pane, the TUI indents the rest to that column and does NOT repeat ⎿.
# The continuation therefore does not match NEW_TUI_BOX_CHROME_PATTERN, and a
# walker that stops on it never sees the spinner above — a working agent read as
# completed, the #908 harm. Both live 2.1.308 captures wrap their tip row this
# way at 80 columns, and a person who attaches with a smaller terminal shrinks
# the pane CAO created at 220x50 (clients/tmux.py, the resize note).
#
# This pattern CANNOT decide on its own that an indented row is a wrap: a
# response's indented code block renders identically. Only what sits ABOVE the
# row tells them apart, so _newest_conversation_row carries such a row as a
# candidate and lets a ⎿ row above it clear the candidate; see its docstring.
# Threshold 5 is the ⎿ text column — response body prose sits at column 2, so
# a wrapped sentence never matches.
CHROME_CONTINUATION_ROW_PATTERN = re.compile(r"^[ \t]{5,}\S")
# Status-area rows the TUI can draw UNDER the live spinner (PR #975 review,
# P2-1): the task list's indented checkbox rows (only the FIRST task row starts
# with ⎿, which NEW_TUI_BOX_CHROME_PATTERN already skips) and an indented
# queued-message row ("  ❯ /effort"). These are not conversation — a walker
# that stops on one of them never sees the spinner above and reports a working
# agent as completed (the #908 harm). Glyph sources: ✔/◼/◻ and the indented ❯
# from the 2.1.119 frame in anthropics/claude-code#52688; ☒/☐ from the older
# task layout in anthropics/claude-code#10174; ✓/✓-variants kept for the glyph
# the docs show. A live 2.1.308 capture (test/providers/fixtures/
# claude_code_974_*.txt) confirms queued messages; its build has no TodoWrite,
# so the task-row glyphs rest on the two public frames (see COMPOSER_FIXTURES.md).
# Requires leading indent: a column-0 "❯ …" row is the user's prompt echo (and
# 2.1.308 draws queued messages at column 0 ABOVE the spinner, where no skip is
# needed), and skipping the echo would misread a just-dispatched frame, whose
# newest conversation row must stay the echo, as the previous turn's summary.
STATUS_AREA_ROW_PATTERN = re.compile(r"^[ \t]+(?:[✔✓◼◻☐☒]|❯)[ \t\xa0]")
# A gated frame unchanged for this long falls back to the legacy verdict, so an
# end state that paints no summary (an operator's slash command, an exhausted
# retry loop) costs one grace period rather than the step timeout. A streaming
# answer repaints sub-second and a retry countdown every second.
TURN_END_GRACE_S = 15.0
# Rows above the input box the grace clock keys on. Small enough that every
# view of the pane holds them (a 50-row capture-pane read with paragraph
# spacing has ~20 non-blank rows above the box); see _turn_still_in_flight.
TURN_END_GATE_ROWS = 8
# Distinct gated frames remembered per detector path, oldest evicted first. Two
# is what the composite/capture-pane pair needs; the rest is slack for a view
# that wobbles between a few stable renderings. A streaming answer churns
# through this in well under the grace period, so no stale frame can age.
TURN_END_GATE_FRAMES = 4
# The newest Claude Code TUI renders the ❯ input prompt BOXED between two
# horizontal separator lines (the older TUI used a single separator ABOVE ❯).
# Detecting this box GATES the new-TUI status logic so legacy output is
# unaffected. The ❯ line must be essentially empty (just the prompt) so a
# response/echo line like "❯ my task" does NOT match.
#
# The interior `(?:[ \t\xa0]*\n){0,2}` tolerates up to two WHITESPACE-ONLY
# lines between each separator and the ❯ line. This is required against the
# RAW pipe-pane stream: get_status runs strip_terminal_escapes first, which
# converts the newest TUI's in-place CUU/CHA redraw escapes into newlines, so
# the box arrives as "─…\n\n❯\xa0\n\n─…" (one blank line each side) rather than
# the immediately-adjacent form a tmux-rendered snapshot would show. Only blank
# lines are tolerated (not arbitrary content), so a "❯ my task" echo or a
# "⏺ response"/compaction line between separators still cannot match, and the
# {0,2} bound keeps the match local so it cannot span two distinct separators.
#
# The old unanchored form, r"─{8,}[^\n]*\n(?:[ \t\xa0]*\n){0,2}[ \t]*[>❯]...",
# restarted at every "─" of a rule row and, from each, tried every split of the
# row between ``─{8,}`` and ``[^\n]*``: cubic in the row's length for one long
# rule, and ~0.2 s per status poll on a realistic buffer of full-width rules
# (CWE-1333). Now the attempt starts at the line start and skips possessively
# to the FIRST run of 8+ "─" on the row (any later run would reach the same next
# line, so it cannot match where the first does not), with the box in group 1.
# Every run is possessive because each is followed by a character it cannot
# consume. .search() finds a box exactly when the old form did; for the box's
# span, use _iter_new_tui_boxes.
_NEW_TUI_BOX_BELOW_TOP = (
    r"(?:[ \t\xa0]*+\n){0,2}+[ \t]*+[>❯][ \t\xa0]*+\n(?:[ \t\xa0]*+\n){0,2}+[ \t]*+─{8,}+"
)
NEW_TUI_BOX_PATTERN = re.compile(
    r"^(?:[^─\n]++|─{1,7}+(?!─))*+(─{8,}+[^\n]*+\n" + _NEW_TUI_BOX_BELOW_TOP + ")",
    re.MULTILINE,
)
_NEW_TUI_BOX_RULE_RUN = re.compile("─{8}")
_NEW_TUI_BOX_BELOW_TOP_RE = re.compile(_NEW_TUI_BOX_BELOW_TOP)


def _iter_new_tui_boxes(text: str) -> Iterator[tuple[int, int]]:
    """``(start, end)`` of each new-TUI input box, as the old ``finditer`` reported them.

    A box starts at the first run of 8+ "─" at or after the scan position, and
    its top rule runs to the end of that line; the rows below are matched once,
    anchored. When they do not form a box, no later run on the same line can
    start one (it would reach the same next line), so the scan moves to the next
    line -- one pass over the text. After a box the scan resumes at its end,
    which may be mid-line, exactly where ``re.finditer`` resumed.
    """
    pos = 0
    while True:
        run = _NEW_TUI_BOX_RULE_RUN.search(text, pos)
        if run is None:
            return
        eol = text.find("\n", run.start())
        if eol == -1:
            return
        below = _NEW_TUI_BOX_BELOW_TOP_RE.match(text, eol + 1)
        if below is None:
            pos = eol + 1
            continue
        yield run.start(), below.end()
        pos = below.end()


class _SpinnerMatch:
    """Group 1 of a line-anchored spinner pattern, read as the old unanchored match.

    PROCESSING_PATTERN and GET_STATUS_COMPLETION_PATTERN start each attempt where
    a line (or segment) starts and capture the spinner in group 1, so a search no
    longer restarts at every glyph. Their callers compare positions with other
    markers, so this presents group 1 the way the unanchored patterns presented
    the whole match.
    """

    __slots__ = ("_match",)

    def __init__(self, match: "re.Match[str]") -> None:
        self._match = match

    def start(self) -> int:
        return self._match.start(1)

    def end(self) -> int:
        return self._match.end(1)

    def group(self, index: int = 0) -> str:
        if index:
            raise IndexError("a spinner match has only the whole-match group")
        return self._match.group(1)


def _iter_spinner_matches(pattern: str, text: str) -> Iterator[_SpinnerMatch]:
    for match in re.finditer(pattern, text):
        yield _SpinnerMatch(match)


# Live spinner in the new TUI: spinner glyph + a gerund ("…ing") + the … ellipsis,
# e.g. "✻ Cultivating…", "· Swirling…". Tighter than PROCESSING_PATTERN so the
# version status bar ("· latest:…") is not mistaken for a live spinner.
NEW_TUI_SPINNER_PATTERN = r"[✶✢✽✻✳·*][^\n]*ing…"
# Spinner on the line DIRECTLY ABOVE the new-TUI input box. Tighter than
# NEW_TUI_SPINNER_PATTERN: the FIRST word after the leading glyph must be a
# gerund (ends in "ing"); the … ellipsis may follow later on the line so the
# real multi-word compaction spinner "✢ Compacting conversation…" still matches.
# Requiring the gerund as the FIRST word rejects a response bullet
# ("* Remember to deploy…") or the version footer ("· latest: … update…")
# sitting directly above the box from being misread as a live spinner.
#
# "Gerund" has to allow the punctuation Claude Code's own default verb list
# carries: a hyphen inside the word ("Dilly-dallying") and the dropped-g
# contraction ("Beboppin'", with either ASCII ' or the typographic ’). A plain
# "\w*ing\b" rejects both — \w spans no "-" and no "'" — which is why #956
# dropped the first-word anchor from the reduced-motion pattern rather than
# widening it. Those verbs run straight into the ellipsis ("Dilly-dallying…"),
# whereas a hyphenated -ing compound in response prose is followed by more
# words ("* Long-running jobs now stop after 30 minutes…", "* Self-hosting is
# supported, see the docs…") — and "*" / "·" are markdown bullets as well as
# spinner frames. So the "-" / "'" forms are accepted only when the ellipsis
# follows at once (PR #975 review, P3-1); the plain form still carries the
# multi-word spinner ("✢ Compacting conversation…", "✻ Running the test suite…").
# No "\b" after the contraction: the next character is the "…", so there is no
# word boundary to assert there.
_SPINNER_VERB = r"(?:\w*ing\b|[\w'’-]*(?:ing|in['’])(?=…))"
NEW_TUI_BOX_SPINNER_PATTERN = re.compile(r"^[ \t]*[✶✢✽✻✳·*][ \t]+" + _SPINNER_VERB + r".*…")
# The same spinner shape, anywhere in the boxless tail after an interim summary
# (see get_status): the cleaned raw stream can leave the spinner mid-line, so
# no line-start anchor. Built from _SPINNER_VERB so the "-" / "'" default verbs
# ("✢ Dilly-dallying…") are a live spinner here too; a plain "\w*ing\b" let
# them read COMPLETED after "✻ Pondered for 8s" (PR #975 review, P3-4).
#
# Anchored at the line start and skipping possessively past every glyph that is
# NOT followed by a spinner verb: unanchored, the search restarted at every
# glyph and re-scanned the rest of the line (CWE-1333). The first glyph that is
# followed by a verb stands for every later one -- the verb cannot run past a
# glyph, so a later spinner's "…" is also after the first one's verb -- so it
# matches exactly where it did; its caller only asks whether it does.
AFTER_SUMMARY_SPINNER_PATTERN = re.compile(
    r"(?m)^(?:[^✶✢✽✻✳·*\n]++|[✶✢✽✻✳·*](?![ \t]+" + _SPINNER_VERB + r"))*+"
    r"[✶✢✽✻✳·*][ \t]+" + _SPINNER_VERB + r"[^\n]*…"
)
# Any glyph + ellipsis, for get_status()'s walk back from the last separator:
# deliberately loose (no verb, "·" included, "*" excluded) because it is applied
# only to the lines between the last two separators, where the newest TUI
# draws nothing but the live turn. Named so the busy-pattern guard sees it.
# Anchored at the line start, skipping possessively to the first glyph: an
# ellipsis after any later glyph is also after the first, so it matches exactly
# where the unanchored form did, without re-scanning the line from every glyph
# (CWE-1333). Its caller only asks whether it matches.
SEPARATOR_WALK_SPINNER_PATTERN = re.compile(r"(?m)^[^✶✢✽✻✳·\n]*+[✶✢✽✻✳·][^\n]*\u2026")
# Live spinner under Claude Code's prefersReducedMotion setting (GH #908): the
# animated glyph is replaced by a static "●", e.g. "● Leavening… (running
# UserPromptSubmit hook)" or "● Sublimating… (12s · ↓ 300 tokens)". "●" is also
# the response marker, so the glyph alone proves nothing, and the message before
# the ellipsis can be anything: a default verb ("Dilly-dallying", "Beboppin'"),
# a custom spinnerVerbs entry, or the in-progress task's activeForm ("Running
# the test suite"). Anchor on the status in the parentheses instead, which only
# the spinner prints: it opens with the hook suffix ("running … hook"), the
# elapsed time ("12s", "1m 3s"), the token count ("↓ 300 tokens"), "thinking" /
# "thought for Ns", or the older "esc to interrupt". A response like
# "● Analyzing… the diff is fine" and the tool-call line
# "● Calling cao-mcp-server… (ctrl+o to expand)" do not match.
#
# GH #974: a finished response can carry a duration or token parenthetical of
# its own — "● Done. The fix is in place… (3m 12s)", "● Approved the plan…
# (↓ 1.2k tokens)" — and "●" is the response marker, so this pattern matches
# that row too. It cannot be tightened: the message is not a property of the
# spinner row (a custom spinnerVerbs entry, the verb a hook interrupted, a task
# row in another language), and a first-word rule reopened #908 for all of
# those (PR #975 review). What separates the two is POSITION. The live spinner
# is always the newest CONVERSATION row above the input box — where blank rows,
# chrome rows, a chrome row's WRAPPED CONTINUATION (PR #975 review P2-2) and
# the STATUS AREA the TUI draws under the spinner (task-list rows, queued
# messages; PR #975 review P2-1) do not count as conversation — and a finished
# response has the end-of-turn summary under it. So both call
# sites apply this pattern only to the row _newest_conversation_row returns:
# get_status()'s input-box walk and get_status_from_screen(), which used to take
# ANY match in the bottom 25 rows (which let the settled line pin PROCESSING
# for good, so _wait_for_completion burned its budget as a timeout). The one
# frame position cannot separate is a settled "●" status row directly above
# the box with no summary painted; it reads PROCESSING, the #908 direction,
# until a live capture of such a turn says otherwise.
#
# Two changes keep the scan linear (CWE-1333); the pattern matches exactly the
# lines it did before, and every caller only asks whether it matches:
# - The text before the "…" is skipped possessively, stopping at the first "…"
#   that the status follows, instead of ``[^\n]*`` backtracking to every "…" on
#   the line (and ``[ \t]+`` sharing its spaces with it).
# - The hook gap stops where the next "… (running " starts. As ``[^)\n]*`` it ran
#   on to the end of the line from every such fragment, so a line of them was
#   quadratic. A hook word after a later fragment is still found, from that
#   fragment.
_REDUCED_MOTION_HOOK_GAP = r"(?:[^)\n…]|…(?![ \t]+\(running[ \t]))*"
_REDUCED_MOTION_STATUS = (
    r"(?:running[ \t]" + _REDUCED_MOTION_HOOK_GAP + r"\bhooks?\b"
    r"|\d+(?:\.\d+)?[smhd]\b"
    r"|(?:[↓↑][ \t]*)?[\d.,]+[kmb]?[ \t]+tokens\b"
    r"|thinking\b|thought[ \t]+for\b"
    r"|esc[ \t]+to[ \t]+interrupt\b)"
)
_REDUCED_MOTION_AFTER_ELLIPSIS = r"[ \t]+\(" + _REDUCED_MOTION_STATUS
REDUCED_MOTION_SPINNER_PATTERN = re.compile(
    r"^[ \t]*+●[ \t]++(?:[^\n…]++|…(?!"
    + _REDUCED_MOTION_AFTER_ELLIPSIS
    + r"))*+…"
    + _REDUCED_MOTION_AFTER_ELLIPSIS,
    re.MULTILINE,
)

# The plan dialog ("Would you like to proceed?") lists what to do with the plan. Recorded on
# 2.1.351:
#
#   ❯ 1. Yes, and use auto mode
#     2. Yes, manually approve edits
#     3. Tell Claude what to change
#
# Enter selects the row under the cursor, and the cursor starts on row 1. Only the option below
# approves the plan and leaves the permission mode as it is. It is found by its text, never by
# its position: another version may order, number or word the rows differently, and then nothing
# matches and no approving key may be sent.
PLAN_APPROVE_KEEP_MODE_OPTION = re.compile(r"yes,[ \t]+manually[ \t]+approve[ \t]+edits", re.I)
_PLAN_QUESTION_ROW = re.compile(r"^[ \t]*Would you like to proceed\?[ \t]*$")
# The two option rows only the plan dialog has (2.1.351). A numbered row with exactly one of
# these texts marks a plan dialog whatever its question says, so a reworded question
# ("Ready to code?") or a missing one does not turn a plan dialog into a permission dialog. The
# footer's ``~/.claude/plans/`` segment is NOT used: it is one capture, the path can be wrapped
# or cut by a narrow pane, and it is not needed, because a dialog that is not recognised as the
# plan dialog only ever gets an approve for a row whose text is exactly ``Yes``.
_PLAN_OPTION_ROW = re.compile(
    r"yes,[ \t]+(?:and[ \t]+use[ \t]+auto[ \t]+mode|manually[ \t]+approve[ \t]+edits)", re.I
)
# Rows are right-stripped before they are matched, so the row text runs to the end of the row.
_NUMBERED_CHOICE = re.compile(
    r"^[ \t]*(?:(?P<cursor>[❯>])[ \t]*)?(?P<number>\d+)\.[ \t]+(?P<text>\S.*)$"
)


@dataclass(frozen=True)
class PlanDialog:
    """A plan-approval dialog read from the rows of a screen.

    ``options`` are the texts of the numbered rows, in order, with the number and cursor
    removed. It is empty when the rows are not numbered 1..n, so nothing can be chosen from
    them. ``cursor`` is the index in ``options`` of the row that carries the cursor, or None
    unless exactly one row does. ``live`` is true when the dialog is the one on screen now: it
    has the choice-dialog shape and no idle prompt box below it, which a dismissed dialog left
    in the scrollback does not.
    """

    options: Tuple[str, ...]
    cursor: Optional[int]
    live: bool


# One option row of the workspace trust dialog: the cursor glyph if it carries one, an optional
# number (2.1.351 draws the rows unnumbered, older versions "1. Yes, I trust this folder"), and
# the option text. The text is the real option text, so a quoted ">" line elsewhere on screen is
# not an option row and does not count as a cursor row.
_TRUST_OPTION_ROW = re.compile(
    r"^[ \t]*(?:(?P<cursor>[❯>])[ \t]*)?(?:\d+\.[ \t]+)?"
    r"(?:(?P<yes>" + TRUST_PROMPT_PATTERN + r")|No\b)[^\n]*$"
)


def trust_cursor_on_trust_row(text: str) -> bool:
    """Whether the cursor is seen on the trust row of the workspace trust dialog in ``text``.

    True only when exactly one option row (``Yes, I trust this folder`` or a ``No...`` row)
    carries the cursor and it is the trust row. With no cursor row on screen, or the cursor on
    ``No, exit``, or on two rows, it is False: Enter selects the row under the cursor, and since
    2.1.250 that is ``No, exit`` by default, which quits Claude Code.
    """
    cursor_rows = []
    for row in text.split("\n"):
        match = _TRUST_OPTION_ROW.match(row.rstrip())
        if match and match.group("cursor"):
            cursor_rows.append(match)
    return len(cursor_rows) == 1 and cursor_rows[0].group("yes") is not None


def _is_footer_segment(text: str) -> bool:
    """Whether ``text`` is exactly one of the footer hints in ``_FOOTER_SEGMENTS``."""
    return text.strip().rstrip("…").strip().lower() in _FOOTER_SEGMENTS


def footer_waiting_on_screen(rows: List[str]) -> bool:
    """Whether the rows of a screen end in a dialog footer the screen path reads as waiting.

    This is the one detector behind both the screen status (``get_status_from_screen``) and the
    AG-UI reason (``classify_reason``), so the two give one answer: a footer a pattern matches,
    or a choice dialog whose footer a narrow pane wrapped or cut. The exclusions (trust, bypass,
    model upgrade) and the precedence over other states stay with the caller.
    """
    return ClaudeCodeProvider._footer_waiting(rows) or ClaudeCodeProvider._wrapped_or_cut_footer(
        rows
    )


def find_plan_dialog(text: str) -> Optional[PlanDialog]:
    """Read the last plan-approval dialog in ``text`` (screen rows), or None if there is none.

    A plan dialog is numbered option rows, at least one of which is a plan option
    (``Yes, and use auto mode`` or ``Yes, manually approve edits``), with no idle prompt box
    below them; or a row that is exactly ``Would you like to proceed?`` followed by at least one
    numbered row, with no idle prompt box below the question. The question has to be a row of
    its own, so the same words inside a tool's output or a sentence do not match, and it is
    not needed when a plan option row is there: the question can be reworded or missing.
    """
    rows = [r.rstrip() for r in text.split("\n") if r.strip()]
    questions = [i for i, r in enumerate(rows) if _PLAN_QUESTION_ROW.match(r)]
    marked = [
        i
        for i, r in enumerate(rows)
        if (m := _NUMBERED_CHOICE.match(r)) and _PLAN_OPTION_ROW.fullmatch(m.group("text"))
    ]
    if marked:
        # The first row of the run of numbered rows that holds the last plan option row.
        first = marked[-1]
        while first > 0 and _NUMBERED_CHOICE.match(rows[first - 1]):
            first -= 1
        below = [""] + rows[first:]
    elif questions:
        below = rows[questions[-1] :]
    else:
        return None
    if ClaudeCodeProvider._has_idle_prompt_box(below):
        return None
    choices = [m for m in (_NUMBERED_CHOICE.match(r) for r in below[1:]) if m]
    if not choices:
        return None
    if [int(m.group("number")) for m in choices] != list(range(1, len(choices) + 1)):
        return PlanDialog(options=(), cursor=None, live=False)
    marked_rows = [i for i, m in enumerate(choices) if m.group("cursor")]
    return PlanDialog(
        options=tuple(m.group("text") for m in choices),
        cursor=marked_rows[0] if len(marked_rows) == 1 else None,
        live=ClaudeCodeProvider._choice_dialog_shape(below) is not None,
    )


def footer_matches_legacy_pattern(text: str) -> bool:
    """Whether ``text`` ends in a legacy footer.

    True when the LAST row that ``WAITING_USER_ANSWER_PATTERN`` matches (the footer the status
    rule reads, see ``_footer_waiting``) also matches ``LEGACY_WAITING_PATTERN``, the pattern
    before the reworded footers (the legacy footers). False for a reworded footer, for a footer a
    narrow pane wrapped or cut (no row below the options matches), and when nothing matches. It
    decides only whether an approve is a bare Enter, as it was before #1783 (True), or
    needs a verified row (False). The test is on the footer, not on whether the code before
    #1783 read this particular screen: on the raw path it read a narrower window, so a
    legacy footer followed by blank rows used to be missed, and it gets the same bare Enter as
    the same dialog without the blank rows. Rows above the dialog's last option row, such as an
    old footer left in the scrollback, do not count.
    """
    rows = [r for r in text.split("\n") if r.strip()][-25:]
    cursor_rows = [i for i, r in enumerate(rows) if _CHOICE_CURSOR_ROW.match(r)]
    below = rows[cursor_rows[-1] + 1 :] if cursor_rows else rows
    matched = [r for r in below if re.search(WAITING_USER_ANSWER_PATTERN, r)]
    return bool(matched) and re.search(LEGACY_WAITING_PATTERN, matched[-1]) is not None


def cursor_option_text(text: str) -> Optional[str]:
    """The option text on the row that carries the cursor in the live choice dialog in ``text``.

    The dialog is the one at the bottom of the screen (its last 25 rows). The answer is None
    unless it has the choice-dialog shape (a cursor on one of at least two numbered rows, a
    hint line below, no idle prompt box) and exactly one numbered row carries the cursor. The
    text is the row's text with the number and the cursor removed, whole: ``Yes`` and
    ``Yes, and don't ask again`` are different answers.
    """
    rows = [r.rstrip() for r in text.split("\n") if r.strip()][-25:]
    if ClaudeCodeProvider._choice_dialog_shape(rows) is None:
        return None
    cursors = [m for m in (_NUMBERED_CHOICE.match(r) for r in rows) if m and m.group("cursor")]
    return cursors[0].group("text") if len(cursors) == 1 else None


class ClaudeCodeProvider(BaseProvider):
    """Provider for Claude Code CLI tool integration."""

    @property
    def has_messaging_socket(self) -> bool:
        """Check whether the launch requested a local inbox.

        :returns: True if a socket path was allocated.
        """
        return self._messaging_socket_path is not None

    def can_send_orchestrated_via_socket(self) -> bool:
        """Check inbox readiness without following symbolic links.

        :returns: True when the initialized CLI has bound a Unix socket.
        """
        path = self._messaging_socket_path
        if not self._initialized or path is None:
            return False
        try:
            return stat.S_ISSOCK(os.lstat(path).st_mode)
        except OSError:
            return False

    def connect_messaging_socket(self, resources: contextlib.ExitStack) -> socket.socket:
        """Connect before a dispatch changes the receiver's turn state.

        :param resources: Close the socket on every exit, including failed preparation.
        :returns: The connected inbox socket.
        :raises SocketPreWriteError: No inbox is ready or the connection failed.
        """
        if not self.can_send_orchestrated_via_socket():
            raise SocketPreWriteError("Claude Code inbox socket is not ready")
        try:
            sock = resources.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            sock.settimeout(_SOCKET_TIMEOUT)
            sock.connect(str(self._messaging_socket_path))
        except OSError as exc:
            raise SocketPreWriteError(str(exc)) from exc
        return sock

    def send_orchestrated_via_socket(
        self,
        payload: str,
        pre_write_hook: Callable[[], None] | None = None,
        *,
        connection: socket.socket | None = None,
    ) -> None:
        """Deliver one peer message without touching the composer.

        :param payload: The complete task including any initial memory.
        :param pre_write_hook: Sample output immediately before the first possible byte.
        :param connection: A socket already connected by the dispatching caller.
        :raises SocketPreWriteError: The socket was unavailable before the write.
        :raises InputNotSentError: The frame cannot be encoded as UTF-8.
        :raises OSError: Delivery is uncertain once sendall starts.
        """
        with contextlib.ExitStack() as resources:
            sock = connection or self.connect_messaging_socket(resources)
            frame = {
                "msgV": 1,
                "msg_id": str(uuid4()),
                "type": "user",
                "message": {"role": "user", "content": payload},
                "priority": "next",
            }
            try:
                data = (json.dumps(frame, ensure_ascii=False) + "\n").encode()
            except UnicodeEncodeError as exc:
                raise InputNotSentError("Claude Code inbox message is not valid UTF-8") from exc
            if pre_write_hook is not None:
                pre_write_hook()
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
            # After SHUT_WR, wait for Claude's EOF because it sends no receipt.
            # A timeout leaves delivery uncertain. Retrying could send the message twice.
            sock.recv(1024)

    @classmethod
    def honors_model(
        cls,
        agent_profile: Optional[str],
        profile: Optional["AgentProfile"],
        requested_model: Optional[str],
    ) -> bool:
        return not (profile and profile.native_agent)

    @classmethod
    def honors_effort(
        cls,
        agent_profile: Optional[str],
        profile: Optional["AgentProfile"],
    ) -> bool:
        # The --agent branch drops claudeConfig, and with it --effort.
        return not (profile and profile.native_agent)

    _TAIL_HASH_LINES = 30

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
        resume_session_id: Optional[str] = None,
        session_id: Optional[str] = None,
        ephemeral: bool = False,
        stop_hook_workplace: Optional[str] = None,
    ):
        """Initialize provider state."""
        super().__init__(terminal_id, session_name, window_name, allowed_tools, skill_prompt)
        self._initialized = False
        self._messaging_socket_path: Path | None = None
        # Footers already warned about (see _warn_unrecognised_footer); one warning each.
        self._warned_footers: set = set()
        self._agent_profile = agent_profile
        # An ephemeral helper's launch. Set by the provider manager from the
        # launch's ephemeral binding, never from the profile: the launch also
        # cuts tool_mapping.EPHEMERAL_ALWAYS_DISALLOWED.
        self._ephemeral = ephemeral is True
        # `cao launch --workplace` (#1648): the workplace whose Stop hook this launch gets.
        self._stop_hook_workplace = stop_hook_workplace
        # When set, the launched claude process resumes this Claude Code
        # session id (--resume <sid>) instead of starting a fresh
        # conversation. Used to re-open a supervisor conversation inside a
        # new CAO session (durable-orchestra recovery).
        self._resume_session_id = resume_session_id
        # Set by _handle_startup_prompts when it positively sees the REPL's ready
        # screen during this init (#1277). CAO sends no input after that point, so
        # a terminal that is PROCESSING at the readiness deadline after this was
        # seen is running a turn someone typed into the pane: see initialize().
        self._startup_ready_seen = False
        # When this init began (UTC), so only CAO calls made during it count as
        # evidence of real work (#1277). Set at the top of initialize().
        self._init_started_at: Optional[datetime] = None
        # The pane's foreground process before ``claude`` was typed (the shell),
        # read in initialize(). The busy-start check below uses it to tell a live
        # agent from a pane that is back at its shell. It is not ``shell_baseline``
        # yet: that turns on the input guard, so initialize() sets it only after
        # it has seen that a running Claude shows another name (see
        # _share_launch_shell_with_input_guard).
        self._launch_shell: Optional[str] = None
        # Issue #1082 (provisional): a CAO-generated id for a FRESH launch
        # (never set together with ``resume_session_id`` -- the caller only
        # generates one when there is nothing to resume), passed as
        # ``--session-id`` so a later usage adapter can join this terminal to
        # the provider's own session log by id instead of working directory
        # and start time.
        self._session_id = session_id
        # Explicit per-call override for profile.model (see launch()'s own
        # --model resolution below) -- e.g. a handoff/assign caller pinning a
        # specific model for one worker without needing a dedicated profile.
        self._model = model
        # A decided effort for this launch only (#1068 C, #1083): the launch plan's
        # effort, applied in place of claudeConfig.effort. Never written to the profile.
        self._effort = effort
        # Native-status dispatch tracking (_task_dispatched + flush-wait timers)
        # lives on BaseProvider and is consumed by _resolve_native_status().
        self._input_generation: int = 0
        # Turn-end gate: per detector path, the gated frames seen recently and when
        # each was first seen (bounded by TURN_END_GATE_FRAMES).
        self._turn_gate_frames: Dict[str, Dict[str, float]] = {}
        self._turn_gate_clock: Callable[[], float] = time.monotonic
        self._snapshot_tail_hash: Optional[str] = None
        self._snapshot_last_response: Optional[str] = None
        self._snapshot_response_count: int = 0

    def restore_messaging_socket(self) -> None:
        """Reattach after a server restart only to an owned socket in a private directory."""
        uid = os.getuid() if hasattr(os, "getuid") else None
        for directory in _socket_directories(uid):
            path = directory / f"{self.terminal_id}.sock"
            if path.parent != directory or len(os.fsencode(path)) > 96:
                continue
            try:
                info = os.lstat(directory)
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or (uid is not None and info.st_uid != uid)
                    or stat.S_IMODE(info.st_mode) & 0o077
                ):
                    continue
                sock = os.lstat(path)
            except OSError as exc:
                logger.debug("Claude Code socket unavailable at %s: %s", path, exc)
                continue
            if stat.S_ISSOCK(sock.st_mode) and (uid is None or sock.st_uid == uid):
                self._messaging_socket_path = path
                return

    @staticmethod
    def _tail_hash(output: str, n: int = 30) -> str:
        """Hash the ANSI-stripped last *n* lines of *output*."""
        clean = re.sub(ANSI_CODE_PATTERN, "", output)
        tail = "\n".join(clean.split("\n")[-n:])
        return hashlib.md5(tail.encode()).hexdigest()

    @staticmethod
    def _strip_effort_footer_lines(clean: str) -> str:
        """Drop own-line effort-footer lines ("● high · /effort") before marker
        counting/extraction — their glyph is not a response marker (GH #459)."""
        return "\n".join(
            line for line in clean.split("\n") if not EFFORT_FOOTER_LINE_PATTERN.match(line)
        )

    @staticmethod
    def _extract_last_response_text(output: str) -> Optional[str]:
        """Extract the text of the last response marker (⏺/●) in *output*, ANSI-stripped."""
        clean = ClaudeCodeProvider._strip_effort_footer_lines(re.sub(ANSI_CODE_PATTERN, "", output))
        matches = list(re.finditer(r"[⏺●]\s+", clean))
        if not matches:
            return None
        last = matches[-1]
        remaining = clean[last.end() :]
        lines = remaining.split("\n")
        response_lines = []
        for line in lines:
            stripped = line.strip()
            if re.match(r"^[>❯]\s", stripped):
                break
            if re.search(r"─{20,}", stripped):
                break
            response_lines.append(stripped)
        text = "\n".join(response_lines).strip()
        return text if text else None

    def _load_profile(self) -> Optional["AgentProfile"]:
        """Load this terminal's CAO agent profile from disk, if any.

        Returns None when no profile name was given or the named profile does
        not exist (the "pass --agent <name> to the native store" path). Raises
        ProviderError on a genuine load/parse failure so a broken profile is not
        silently ignored.

        ``self._agent_profile`` is a profile *name string*, not an object.
        """
        if self._agent_profile is None:
            return None
        try:
            profile, source = agent_profiles.load_launch_profile(self._agent_profile)
            if source == agent_profiles.ProfileSource.EPHEMERAL:
                return profile
            return _with_plugin_mcp(profile, "claude_code")
        except FileNotFoundError:
            return None
        except Exception as e:
            raise ProviderError(f"Failed to load agent profile '{self._agent_profile}': {e}")

    def _build_claude_command(
        self, profile: Optional["AgentProfile"] = _UNSET, *, enable_socket: bool = True
    ) -> str:
        """Build Claude Code command with agent profile if provided.

        Returns properly escaped shell command string that can be safely sent via tmux.
        Uses shlex.join() to handle multiline strings and special characters correctly.

        Three routing paths based on agent profile state:
        1. Profile with native_agent field -> pass --agent <native_agent> directly
           (thin wrapper: Claude Code handles all config)
        2. No CAO profile found -> pass --agent <name> directly to Claude Code's
           native agent store (~/.claude/agents/)
        3. Full CAO profile -> decompose into CLI flags (model, prompt, MCP, etc.)

        :param profile: Pre-loaded profile, read from disk only when omitted.
        :param enable_socket: Reserve an inbox path for a local launch.
        :returns: The shell-escaped launch command.
        :raises ProviderError: The MCP configuration cannot be encoded.
        """
        # --dangerously-skip-permissions: bypass the workspace trust dialog and
        # tool permission prompts. CAO already confirms workspace access during
        # `cao launch` (or `--yolo`), so re-prompting each spawned agent
        # (supervisor and worker) is redundant and blocks handoff/assign flows.
        yolo = bool(self._allowed_tools and "*" in self._allowed_tools)

        if profile is _UNSET:
            profile = self._load_profile()

        validate_profile_context("claude_code", profile)

        # Determine permission mode for the base command.
        # Priority: explicit permissionMode > yolo/root detection > default yolo.
        #
        # Root/sudo guard: Claude Code rejects --dangerously-skip-permissions when
        # running as root. We only omit it for yolo+root; non-root yolo still needs
        # the flag so Claude won't prompt for tool approval inside a headless tmux
        # pane and silently block handoff/assign flows.
        is_root = getattr(os, "geteuid", lambda: -1)() == 0

        if profile and profile.permissionMode:
            command_parts = ["claude", "--permission-mode", profile.permissionMode]
        elif yolo and is_root:
            # Root users cannot use --dangerously-skip-permissions; omit it entirely.
            command_parts = ["claude"]
        else:
            command_parts = ["claude", BYPASS_PERMISSIONS_FLAG]

        # Resume a prior Claude Code conversation. Applied for every profile
        # branch below -- resume is orthogonal to profile decomposition; the
        # session id was validated at the API boundary.
        if self._resume_session_id:
            command_parts.extend(["--resume", self._resume_session_id])
        elif self._session_id:
            # Issue #1082 (provisional): only on a FRESH launch -- mutually
            # exclusive with --resume, same as the two ids are mutually
            # exclusive on self.
            command_parts.extend(["--session-id", self._session_id])

        # For every profile branch, and for this process only: no settings file is written.
        launch_settings = {}
        if self._stop_hook_workplace:
            launch_settings = json.loads(stop_hook_settings(self._stop_hook_workplace))
        self._messaging_socket_path = None
        if enable_socket and getattr(profile, "container", None) is None:
            self._messaging_socket_path = _prepare_socket(self.terminal_id)
        if self._messaging_socket_path:
            command_parts.extend(["--messaging-socket-path", str(self._messaging_socket_path)])
            launch_settings["crossSessionInbound"] = "accept"

        # Route based on profile state
        native = getattr(profile, "native_agent", None) if profile else None
        if profile is not None and isinstance(native, str) and native:
            # Thin wrapper: CAO profile maps to a native Claude Code agent.
            # Let Claude Code handle all config (MCP servers, hooks, tools, model)
            # -- self._model (whether sourced from an explicit per-call override
            # or from this same profile's own model field, see
            # terminal_service.create_terminal's own precedence resolution) is
            # deliberately NOT applied here, same as it was never applied for
            # profile.model alone before this parameter existed. Not warned on:
            # by the time this runs, self._model can no longer be distinguished
            # from "this profile's own model field, nothing to do with a caller
            # override at all" -- warning here would misattribute ordinary
            # profile config as an ignored explicit request.
            # CAO_TERMINAL_ID propagates via tmux pane env inheritance.
            command_parts.extend(["--agent", native])
        elif self._agent_profile is not None and profile is None:
            # No CAO profile exists — pass agent name directly to Claude Code's
            # native agent store (~/.claude/agents/). Same thin-orchestrator
            # pattern as the Kiro CLI provider.
            command_parts.extend(["--agent", self._agent_profile])
            if self._model:
                command_parts.extend(["--model", self._model])
            if self._effort:
                command_parts.extend(["--effort", str(self._effort)])
        elif profile is not None:
            # Full CAO profile with config decomposition. self._model is an
            # explicit per-call override (handoff/assign's own `model`
            # parameter) and wins over the profile's own static model field
            # when both are given -- a caller pinning a one-off model for a
            # single worker shouldn't need a dedicated agent profile just to
            # do it.
            resolved_model = self._model or profile.model
            if resolved_model:
                command_parts.extend(["--model", resolved_model])

            # Apply Claude Code-only per-agent knobs from claudeConfig:
            #   effort         -> --effort <level>
            #   fallback_model -> --fallback-model <model>
            # Claude analog of codexConfig: per-agent reasoning effort without
            # depending on the machine-global effortLevel in
            # ~/.claude/settings.json.
            claude_config = getattr(profile, "claudeConfig", None)
            # self._effort is a decided value for this launch only (#1068 C, #1083) and
            # wins over the profile's static claudeConfig.effort, giving exactly one
            # --effort; it is never written back into the profile.
            profile_effort = (
                claude_config.get("effort") if isinstance(claude_config, dict) else None
            )
            effort = self._effort or profile_effort
            if effort:
                command_parts.extend(["--effort", str(effort)])
            if isinstance(claude_config, dict):
                fallback_model = claude_config.get("fallback_model")
                if fallback_model:
                    command_parts.extend(["--fallback-model", str(fallback_model)])

            # Build the MCP config text up front (the file is written further down), so a
            # profile number that is not valid JSON fails the launch before any file is
            # written.
            # Forward CAO_TERMINAL_ID so MCP servers (e.g. cao-mcp-server)
            # can identify the current terminal for handoff/assign operations
            # and authorize them (#1062). Claude Code does not automatically
            # forward parent shell env vars to MCP subprocesses, so we inject it
            # explicitly via the env field.
            # An ephemeral helper always gets the strict config, empty when its
            # profile names no server, so no user or project MCP server loads
            # in place of the ones CAO configured.
            mcp_text = None
            if profile.mcpServers or self._ephemeral:
                mcp_config = {}
                for server_name, server_config in (profile.mcpServers or {}).items():
                    if isinstance(server_config, dict):
                        mcp_config[server_name] = dict(server_config)
                    else:
                        mcp_config[server_name] = server_config.model_dump(exclude_none=True)

                    # Resolve the bundled cao-mcp-server console script to a
                    # PATH-independent invocation.
                    mcp_config[server_name] = resolve_mcp_server_config(
                        mcp_config[server_name], name=server_name
                    )

                    mcp_config[server_name] = forward_terminal_identity(
                        mcp_config[server_name], self.terminal_id, server_name=server_name
                    )
                    # Local-token mode (#1776): the bundled server's bearer, by
                    # reference, so the token is not written to the mcp.json.
                    mcp_config[server_name] = forward_local_token_ref(mcp_config[server_name])

                try:
                    mcp_text = json.dumps({"mcpServers": mcp_config}, allow_nan=False)
                except ValueError:
                    # YAML reads .inf and .nan as floats, and json.dumps would write them
                    # as the words Infinity and NaN, which Claude Code cannot parse.
                    raise ProviderError(
                        "The agent profile's mcpServers holds a number that is not valid "
                        "JSON (NaN or infinity); fix it in the profile."
                    ) from None

            # Add system prompt - escape newlines to prevent tmux chunking issues
            system_prompt = profile.system_prompt if profile.system_prompt is not None else ""
            system_prompt = self._apply_skill_prompt(system_prompt)
            if system_prompt:
                tmp_dir = CAO_HOME_DIR / "tmp"
                tmp_dir.mkdir(parents=True, exist_ok=True)
                prompt_file = tmp_dir / f"{self.terminal_id}.prompt"
                prompt_file.write_text(system_prompt, encoding="utf-8")
                try:
                    prompt_file.chmod(0o600)
                except OSError:
                    pass
                command_parts.extend(
                    ["--append-system-prompt-file", self._translate_path(str(prompt_file), profile)]
                )

            # Write the MCP config built above, if present.
            if mcp_text is not None:
                tmp_dir = CAO_HOME_DIR / "tmp"
                tmp_dir.mkdir(parents=True, exist_ok=True)
                mcp_file = tmp_dir / f"{self.terminal_id}.mcp.json"
                mcp_file.write_text(mcp_text, encoding="utf-8")
                try:
                    mcp_file.chmod(0o600)
                except OSError:
                    pass
                command_parts.extend(
                    [
                        "--mcp-config",
                        self._translate_path(str(mcp_file), profile),
                        "--strict-mcp-config",
                    ]
                )
        else:
            # No agent profile: still honor per-launch model and effort overrides,
            # matching honors_model(None, None, ...) and honors_effort(None, None).
            if self._model:
                command_parts.extend(["--model", self._model])
            if self._effort:
                command_parts.extend(["--effort", str(self._effort)])

        # Apply tool restrictions via --disallowedTools flags.
        # --dangerously-skip-permissions bypasses prompts but --disallowedTools
        # still prevents the agent from using the blocked tools entirely.
        # Treat a present-but-empty list as deny-all (same as Grok). A falsy
        # check used to skip the flags entirely for allowed_tools=[].
        # The list also carries Claude Code's own agent-messaging and
        # agent-spawning built-ins (tool_mapping.ALWAYS_DISALLOWED), which every
        # restricted grant loses, the developer default included. An ephemeral
        # helper also loses tool_mapping.EPHEMERAL_ALWAYS_DISALLOWED, whatever
        # its grant; an installed launch's list is unchanged.
        from cli_agent_orchestrator.utils.tool_mapping import get_launch_disallowed_tools

        disallowed = get_launch_disallowed_tools(
            "claude_code", self._allowed_tools, ephemeral=self._ephemeral
        )
        for tool in disallowed:
            command_parts.extend(["--disallowedTools", tool])

        settings = get_server_settings()
        claude_config = getattr(profile, "claudeConfig", None)
        config = claude_config if isinstance(claude_config, dict) else {}
        ttl = config.get(CLAUDE_CACHE_TTL) or settings.get("claude_prompt_cache_ttl")
        window = config.get(CLAUDE_COMPACT_TOKENS) or settings.get("claude_auto_compact_tokens")
        if window is not None:
            command_parts[1:1] = ["--autocompact", str(window)]
        if ttl is not None:
            command_parts.insert(0, f"CLAUDE_CODE_PROMPT_CACHE_TTL={ttl}")
        # Keep the inline settings last so telemetry can replace just this pair after the probe.
        if launch_settings:
            command_parts.extend(["--settings", json.dumps(launch_settings)])
        claude_cmd = shlex.join(command_parts)

        # When cao-server runs inside a Claude Code session, CLAUDE* env vars
        # leak into spawned tmux panes (via the tmux server's global env).
        # Claude Code detects these and refuses to start ("nested session").
        # Unset all matching vars except CLAUDE_CODE_USE_*,
        # CLAUDE_CODE_SKIP_*_AUTH (needed for provider authentication:
        # Bedrock, Vertex AI, Foundry), and CLAUDE_CODE_EFFORT_LEVEL (user pref).
        # A bare unset aborts zsh under set -e. Name CLAUDECODE explicitly
        # so unset always has an argument, even when the filter finds nothing.
        unset_cmd = (
            "unset CLAUDECODE $(env | sed -n 's/^\\(CLAUDE[A-Z_]*\\)=.*/\\1/p'"
            " | grep -v -E 'CLAUDE_CODE_USE_(BEDROCK|VERTEX|FOUNDRY)"
            "|CLAUDE_CODE_SKIP_(BEDROCK|VERTEX|FOUNDRY)_AUTH"
            "|CLAUDE_CODE_EFFORT_LEVEL'"
            ") 2>/dev/null"
        )
        return f"{unset_cmd}; {claude_cmd}"

    def _disable_socket_for_launch(self, profile: Optional["AgentProfile"]) -> str:
        """Drop the provisional socket and preserve all other launch settings.

        :param profile: The profile loaded for this launch.
        :returns: The launch command without socket access.
        :raises ProviderError: The MCP configuration cannot be encoded.
        """
        if self._messaging_socket_path is not None:
            self._messaging_socket_path.unlink(missing_ok=True)
            self._messaging_socket_path = None
        return self._build_claude_command(profile, enable_socket=False)

    async def _check_context_launch(
        self, command: str, timeout: float, profile: Optional["AgentProfile"] = None
    ) -> str:
        """Check required controls and optional socket support in the launch pane.

        :param command: Provisional launch command.
        :param timeout: Initialization budget in seconds.
        :param profile: Original profile for a socket-free launch.
        :returns: The command supported by the pane's CLI.
        :raises ProviderError: A requested context control cannot be confirmed.
        """
        _, _, launch = command.partition("; ")
        match = re.match(
            r"(?:CLAUDE_CODE_PROMPT_CACHE_TTL=(5m|1h) )?claude(?: --autocompact ([0-9]+))?",
            launch,
        )
        ttl, window = match.groups() if match else (None, None)
        check_socket = self._messaging_socket_path is not None
        if not ttl and not window and not check_socket:
            return command
        required = {}
        if ttl:
            required[CLAUDE_CACHE_TTL] = (2, 1, 242)
        if window:
            required[CLAUDE_COMPACT_TOKENS] = (2, 1, 221)

        overrides = {}
        if ttl:
            overrides["c"] = ("DISABLE_PROMPT_CACHING", CLAUDE_CACHE_TTL)
        if ttl == "1h":
            overrides["t"] = ("FORCE_PROMPT_CACHING_5M", CLAUDE_CACHE_TTL)
        if window:
            overrides["a"] = ("DISABLE_AUTO_COMPACT", CLAUDE_COMPACT_TOKENS)
            overrides["d"] = ("DISABLE_COMPACT", CLAUDE_COMPACT_TOKENS)

        model_switches = {}
        if ttl:
            model_switches = {
                "f": "DISABLE_PROMPT_CACHING_FABLE",
                "h": "DISABLE_PROMPT_CACHING_HAIKU",
                "o": "DISABLE_PROMPT_CACHING_OPUS",
                "s": "DISABLE_PROMPT_CACHING_SONNET",
            }
        switches = {flag: name for flag, (name, _) in overrides.items()} | model_switches
        flags = (
            "; ".join(f'enabled "${{{name}:-}}" {flag}' for flag, name in switches.items()) or ":"
        )

        nonce = uuid4().hex[:8]
        marker = f"CAO_CONTEXT_{nonce}"
        # Keep one POSIX script argument quoted the same way in fish and sh.
        # The echoed command splits the marker, and the result keeps flags short.
        script = (
            'enabled() { case "$1" in 1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn]) '
            'printf "%s" "$2";; esac; }; '
            "version=$1; "
            "version=${version%%[[:space:]]*}; "
            f'printf "\\n%s%s %s %s\\n" CAO_CONTEXT_ {nonce} "$version" "$({flags})"'
        )
        # Resolve claude in the pane shell so its aliases and functions are visible.
        probe = shlex.join(["sh", "-c", script, "sh"]) + ' "$(claude --version 2>/dev/null)"'
        unreadable = (
            f"Could not read the Claude Code version in the launch pane for {', '.join(required)}. "
            "Check that claude --version works there."
        )
        backend = get_backend()
        await asyncio.to_thread(backend.send_keys, self.session_name, self.window_name, probe)
        deadline = time.monotonic() + (timeout if required else min(timeout, _SOCKET_TIMEOUT))
        while (remaining := deadline - time.monotonic()) > 0:
            history = asyncio.to_thread(
                backend.get_history,
                self.session_name,
                self.window_name,
                tail_lines=10,
                strip_escapes=True,
                join_wrapped=True,
                input_pane=True,
            )
            if required:
                output = await history
            else:
                # A slow pane read must not extend the optional socket probe.
                try:
                    output = await asyncio.wait_for(history, remaining)
                except TimeoutError:
                    break
                except (
                    LibTmuxException,
                    OSError,
                    RuntimeError,
                    TerminalBackendError,
                    ValueError,
                ) as exc:
                    # tmux raises TmuxLookupError (RuntimeError) for a failed listing
                    # and ValueError for a missing pane. Either leaves the version unknown.
                    logger.warning(
                        "Could not read the Claude Code version for %s, using paste: %s",
                        self.terminal_id,
                        type(exc).__name__,
                    )
                    return await asyncio.to_thread(self._disable_socket_for_launch, profile)
            for line in output.splitlines():
                prefix, _, result = line.partition(" ")
                if prefix != marker:
                    continue
                version_text, _, active = result.partition(" ")
                version = re.match(r"(\d+)\.(\d+)\.(\d+)\b", version_text)
                if not version:
                    if required:
                        raise ProviderError(unreadable)
                    logger.warning(
                        "Unreadable Claude Code version for %s, using paste", self.terminal_id
                    )
                    return await asyncio.to_thread(self._disable_socket_for_launch, profile)
                cli_version = tuple(map(int, version.groups()))
                for flag, (name, setting) in overrides.items():
                    if flag in active:
                        raise ProviderError(f"{setting} is overridden by {name} in the launch pane")
                for setting, minimum in required.items():
                    if cli_version < minimum:
                        floor = ".".join(map(str, minimum))
                        raise ProviderError(f"{setting} requires Claude Code {floor} or later")
                for flag, name in model_switches.items():
                    if flag in active:
                        logger.warning(
                            "%s in the launch pane disables prompt caching for its model family",
                            name,
                        )
                if check_socket and cli_version < (2, 1, 224):
                    logger.info(
                        "Claude Code %s for %s is too old for the inbox socket, using paste",
                        version.group(),
                        self.terminal_id,
                    )
                    return await asyncio.to_thread(self._disable_socket_for_launch, profile)
                return command
            await asyncio.sleep(min(0.1, deadline - time.monotonic()))
        if required:
            raise ProviderError(unreadable)
        logger.warning("Claude Code version probe timed out for %s, using paste", self.terminal_id)
        return await asyncio.to_thread(self._disable_socket_for_launch, profile)

    @staticmethod
    def _command_args(command: Optional[str]) -> List[str]:
        """The arguments of *command* after shell quoting, or none if it cannot be split."""
        if not command:
            return []
        try:
            return shlex.split(command)
        except ValueError:
            return []

    @staticmethod
    def _command_bypasses_permissions(command: str) -> bool:
        """True when *command* starts Claude Code with ``--dangerously-skip-permissions``.

        This is what decides whether CAO touches ``~/.claude/settings.json`` at
        all (#1781), and it reads the command :meth:`_build_claude_command`
        produced rather than repeating that method's permission-mode rules, so
        the two cannot drift apart. The match is on a whole argument, after the
        shell quoting ``shlex.join`` applied, so text that merely mentions the
        flag (a name, a path) does not count. A command that cannot be split is
        treated as not asking for it: leaving the file alone is the safe answer.
        """
        return BYPASS_PERMISSIONS_FLAG in ClaudeCodeProvider._command_args(command)

    @staticmethod
    def _command_asks_for_bypass_mode(command: Optional[str]) -> bool:
        """True when *command* starts Claude Code in bypass mode, either way it can.

        That is ``--dangerously-skip-permissions``, or ``--permission-mode
        bypassPermissions`` (a profile's ``permissionMode``). Both end at the same
        "Bypass Permissions mode" dialog, so this decides whether that dialog is
        one this launch can have caused. It is deliberately wider than
        :meth:`_command_bypasses_permissions`, which only decides the settings write.
        """
        args = ClaudeCodeProvider._command_args(command)
        return BYPASS_PERMISSIONS_FLAG in args or any(
            flag == "--permission-mode" and value == "bypassPermissions"
            for flag, value in zip(args, args[1:])
        )

    @staticmethod
    def _bypass_dialog_on_screen(screen: str) -> bool:
        """True when the "Bypass Permissions mode" dialog is what *screen* ends with."""
        return ClaudeCodeProvider._bypass_dialog_cursor_option(screen) is not None

    @staticmethod
    def _bypass_dialog_cursor_option(screen: str) -> Optional[str]:
        """The option the choice cursor is on, when the bypass dialog is what *screen* ends with.

        *screen* is the rendered viewport. The "Yes, I accept" option must be among its
        last non-blank rows, with the choice cursor on that option or on the one above
        it, and the title must be above it. The title is searched in the whole
        viewport and may be wrapped over two adjacent rows, because a narrow pane splits
        "WARNING: Claude Code running in Bypass Permissions mode". The same words in
        scrollback, in a file preview, or in a shell banner do not have that shape at
        the bottom. Returns ``"No, exit"`` or ``"Yes, I accept"``, or ``None`` when the
        dialog is not there.
        """
        plain = re.sub(ANSI_CODE_PATTERN, "", screen)
        rows = [row for row in plain.split("\n") if row.strip()]
        for index in range(max(len(rows) - _BYPASS_DIALOG_ROWS_BELOW_OPTION, 0), len(rows)):
            if not re.search(BYPASS_PROMPT_PATTERN, rows[index]):
                continue
            # The option is among the last rows (the range above), so only the dialog's
            # own footer can follow it: a preview of these words printed higher up has
            # a prompt box under it.
            if not ClaudeCodeProvider._bypass_title_above(rows[:index]):
                continue
            for candidate in rows[max(index - 1, 0) : index + 1]:
                option = ClaudeCodeProvider._bypass_option_with_cursor(candidate)
                if option is not None:
                    return option
        return None

    @staticmethod
    def _bypass_dialog_mismatch(screen: str) -> Optional[str]:
        """Why *screen* shows the bypass dialog's option but not a dialog CAO answers.

        ``None`` when no viewport row holds the option words (the phrase is only in
        scrollback, which is deliberately left alone). Otherwise a short description of
        the last such row's surroundings. It states counts and yes/no facts only, never
        screen text, so the log line stays bounded and carries nothing the user typed.
        """
        plain = re.sub(ANSI_CODE_PATTERN, "", screen)
        rows = [row for row in plain.split("\n") if row.strip()]
        found = [i for i, row in enumerate(rows) if re.search(BYPASS_PROMPT_PATTERN, row)]
        if not found:
            return None
        index = found[-1]
        below = len(rows) - 1 - index
        title = ClaudeCodeProvider._bypass_title_above(rows[:index])
        cursor = any(
            ClaudeCodeProvider._bypass_option_with_cursor(row) is not None
            for row in rows[max(index - 1, 0) : index + 1]
        )
        return (
            f"the option row has {below} non-blank rows below it "
            f"(at most {_BYPASS_DIALOG_ROWS_BELOW_OPTION - 1} are allowed), "
            f"the WARNING title is {'above it' if title else 'not above it'}, "
            f"a choice cursor is {'on' if cursor else 'not on'} the option"
        )

    @staticmethod
    def _bypass_title_above(rows: List[str]) -> bool:
        """True when *rows* hold the dialog's title, on one row or wrapped over two."""

        def is_title(text: str) -> bool:
            return BYPASS_DIALOG_WARNING_WORD in text and BYPASS_DIALOG_MODE_WORDS in text

        for index, row in enumerate(rows):
            if is_title(row):
                return True
            if index + 1 < len(rows):
                first, second = row.rstrip(), rows[index + 1].lstrip()
                # Wrapped at a space, or (a hard wrap) in the middle of a word.
                if is_title(first + " " + second) or is_title(first + second):
                    return True
        return False

    @staticmethod
    def _bypass_option_with_cursor(row: str) -> Optional[str]:
        """The option of the dialog's list that the choice cursor is on in *row*, if any.

        ``❯ No, exit`` and ``❯ 2. Yes, I accept`` (a numbered rendering) both count.
        """
        text = row.lstrip()
        if text[:1] not in tuple(BYPASS_DIALOG_CURSOR_GLYPHS):
            return None
        text = text[1:].lstrip()
        number = re.match(r"\d+\. ?", text)
        if number:
            text = text[number.end() :]
        for option in BYPASS_DIALOG_OPTION_WORDS:
            if text.startswith(option):
                return option
        return None

    @staticmethod
    def _ensure_skip_bypass_prompt_setting() -> None:
        """Add ``skipDangerousModePermissionPrompt: true`` to settings if it is missing.

        Claude Code (v2.1.41+) shows a bypass permissions confirmation dialog
        on every launch with ``--dangerously-skip-permissions`` unless
        ``skipDangerousModePermissionPrompt: true`` is persisted in
        ``~/.claude/settings.json``. CAO already uses the flag intentionally,
        so the confirmation is redundant and blocks initialization.

        Only called for a launch whose command carries that flag (see
        :meth:`_command_bypasses_permissions`). It is the user's own file, so
        it is touched as little as possible:

        * A key that is already there, ``false`` included, is left alone. The
          startup handler answers the dialog when it appears.
        * A file that exists but cannot be read, is not valid JSON, or is not a
          JSON object is never written: it is the user's data and CAO cannot
          tell what it would be discarding. Only a missing file counts as empty.
        * A read-only file is left alone too: one with no write bit in its mode (root
          included), or one the user running CAO cannot write.
        * A file holding a number that cannot be written back as JSON, such as ``1e400``
          (Python reads it as infinity) or an integer of more than 4300 digits (Python
          refuses to convert it), is left alone too. Claude Code reads those numbers
          fine, so it shows no error (``claude_code_complains=False``).
        * A symlink (a dotfiles manager's) is followed: the target is replaced
          and the link stays.
        * The file is read and written as UTF-8 whatever the locale says, and
          non-ASCII values are kept as they are.

        Whatever goes wrong here costs one warning, never the file's content, and
        the launch goes on. For a file CAO leaves alone because it is unusable, Claude
        Code reports the same fault itself (a "Settings Error" dialog that CAO does
        not answer, so the terminal waits for a person), except the overflow case
        above, where it shows no error and the startup handler answers the bypass
        dialog; for a failed write the bypass dialog is the only consequence, and
        the startup handler answers it.
        """
        try:
            ClaudeCodeProvider._add_skip_bypass_prompt_key()
        except _SettingsUnusable as e:
            if e.claude_code_complains:
                logger.warning(
                    "Not changing ~/.claude/settings.json: %s. Claude Code reads the same file "
                    "and shows its own settings error at startup, which waits for a person: "
                    "fix the file.",
                    e,
                )
            else:
                logger.warning(
                    "Not changing ~/.claude/settings.json: %s. "
                    "Claude Code will ask about bypass mode itself; CAO answers it.",
                    e,
                )
        except OSError as e:
            # A link into a read-only place (a managed dotfile) used to be
            # replaced by a plain file; it is followed now, so a target that
            # cannot be written must not fail the launch over a convenience.
            logger.warning(
                "Could not update ~/.claude/settings.json (%s). "
                "Claude Code will ask about bypass mode itself; CAO answers it.",
                type(e).__name__,
            )

    @staticmethod
    def _add_skip_bypass_prompt_key() -> None:
        """The read-modify-write behind :meth:`_ensure_skip_bypass_prompt_setting`.

        Raises :class:`_SettingsUnusable` for a file it must not rewrite, and
        lets a write failure propagate, so nothing here publishes a fallback.

        After the async conversion, N concurrent inits may run this
        read-modify-write in N threads. ``_SETTINGS_WRITE_LOCK`` serializes
        our own threads (in-process only: a second cao-server process, or
        Claude Code itself, writing between our read and ``os.replace`` is
        still a last-writer-wins lost update); ``os.replace`` only guarantees
        no torn reads for anything outside CAO.
        """
        link_path = Path.home() / ".claude" / "settings.json"
        with _SETTINGS_WRITE_LOCK:
            settings: dict = {}
            existing_mode: Optional[int] = None
            try:
                existing_mode = stat.S_IMODE(os.stat(link_path).st_mode)
                with open(link_path, encoding="utf-8") as f:
                    loaded = json.load(
                        f, parse_constant=_reject_non_json_constant, parse_int=_parse_json_int
                    )
            except FileNotFoundError:
                # Absent (or a link to nothing): nothing to lose, start empty.
                existing_mode = None
            except OSError as e:
                raise _SettingsUnusable(f"it could not be read ({type(e).__name__})") from None
            except (ValueError, RecursionError) as e:  # not JSON, not text, nested too deep
                raise _SettingsUnusable(f"it is not valid JSON ({type(e).__name__})") from None
            else:
                if not isinstance(loaded, dict):
                    raise _SettingsUnusable("it is not a JSON object")
                settings = loaded

            if "skipDangerousModePermissionPrompt" in settings:
                return

            # Write through a symlink to its target, so a managed dotfile stays
            # a link; the temp file sits beside the target for an atomic replace.
            settings_path = link_path.resolve()
            # os.replace ignores the target's mode, so a file the user made read-only
            # would be replaced, and its old mode put back, without a word. Root passes
            # os.access(W_OK) for any file, so a mode with no write bit counts too.
            if existing_mode is not None and (
                not existing_mode & 0o222 or not os.access(settings_path, os.W_OK)
            ):
                raise _SettingsUnusable("it is read-only", claude_code_complains=False)

            settings["skipDangerousModePermissionPrompt"] = True
            try:
                try:
                    text = json.dumps(settings, indent=2, ensure_ascii=False, allow_nan=False)
                    text.encode("utf-8")
                except UnicodeEncodeError:
                    # A lone surrogate escape in a value (legal JSON) cannot be UTF-8 text;
                    # keep it as the escape it was.
                    text = json.dumps(settings, indent=2, allow_nan=False)
            except ValueError:
                # A valid number such as 1e400 loads as inf, which JSON cannot write
                # back: the file would stop being JSON. Claude Code reads the number
                # fine, so it shows no settings error; leave the file as it is.
                raise _SettingsUnusable(
                    "it holds a number too large to write back as JSON (such as 1e400)",
                    claude_code_complains=False,
                ) from None
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            # PID-suffixed so a stale tmp file from a prior crashed process
            # can never collide with -- or be clobbered by -- this write.
            tmp_path = settings_path.with_suffix(f".json.tmp.{os.getpid()}")
            try:
                # Preserve the existing file's mode (or default to 0600 for a
                # freshly-created settings file, since it may carry `env`/
                # `apiKeyHelper` secrets) -- the tmp file would otherwise pick
                # up the process umask (typically 0644) and os.replace would
                # make the target adopt that on every launch that toggles
                # this flag.
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write(text)
                os.chmod(tmp_path, existing_mode if existing_mode is not None else 0o600)
                os.replace(tmp_path, settings_path)
            except BaseException:
                # An exception between tmp-file creation and the replace
                # (e.g. a chmod/disk-full failure) would otherwise orphan
                # the tmp file indefinitely.
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                raise
        logger.info("Set skipDangerousModePermissionPrompt in ~/.claude/settings.json")

    async def _handle_startup_prompts(
        self,
        idle_gap: Optional[float] = None,
        outer_timeout: Optional[float] = None,
        command: Optional[str] = None,
    ) -> None:
        """Answer startup prompts that may appear before the REPL is ready.

        Claude Code may show up to three prompts during startup:

        1. **Bypass permissions confirmation** (``--dangerously-skip-permissions``)
           – shows "Yes, I accept" as option 2; requires ``Down`` + ``Enter``.
           ``_ensure_skip_bypass_prompt_setting`` adds the setting that hides it,
           but only when the key is missing and the file can be used, so a user
           who set it to ``false`` sees the dialog and this handler answers it
           (Claude Code itself then records ``true``). It is answered only when
           the launch asked for bypass mode (*command* carries the flag or
           ``--permission-mode bypassPermissions``) and the dialog is on the
           visible screen now (:meth:`_bypass_dialog_on_screen`); the phrase in
           scrollback, a file preview or a shell banner is not the dialog.
        2. **Workspace trust dialog** – shows "Yes, I trust this folder" (or "Yes, I trust this
           repository" in a git worktree).
           Older releases preselect "Yes"; v2.1.250 preselects "No, exit".
           The handler moves to "Yes" only when needed, then presses ``Enter``.
        3. **Bedrock model-upgrade nudge** – offers to repoint a pinned
           ``ANTHROPIC_*_MODEL`` at a newer default. DECLINED with ``Esc``, and
           this is the one prompt here that is not auto-accepted. Its default
           selection is "1. Yes", so the blind ``Enter`` that clears the other two
           would silently rewrite the deployment's model pins and restart the CLI
           mid-init. Declining is also the only safe answer without asking the
           operator: the pins may be deliberate (cost, or an account entitled to
           4.6 but not to the newer model the probe found on some other tier),
           and CAO cannot tell an intentional pin from a stale one. ``Esc`` maps
           to the dialog's own cancel path, which persists the refusal in
           ``bedrockDeclinedUpgrades``, so it is asked at most once per
           tier-transition rather than on every launch.

        Note that only the FIRST of these is prevented by config. The trust
        dialog and the upgrade nudge are dismissed here, at the TUI, because
        both are keyed on state this provider does not own — the trust dialog on
        the working directory, the nudge on which models the account can invoke.

        Idle-gap semantics (see issue #400): a cold or containerized start can
        render these dialogs LATE and in sequence, past the old fixed ~20s
        window. Instead of a total-window budget, ``idle_gap`` is the maximum
        quiet stretch tolerated BETWEEN prompts: the loop keeps polling and
        resets the idle timer every time it answers a prompt, exiting only once
        no new prompt appears for ``idle_gap`` seconds. Total runtime is still
        hard-capped by ``outer_timeout`` so a wedged start cannot hang init
        indefinitely.

        The idle-gap exit is gated on having handled at least one prompt.
        ``last_prompt_time`` has no real "last prompt" to measure from until
        the FIRST one arrives, so treating the handler's start time as if it
        were one let a first dialog later than ``idle_gap`` (e.g. issue #400's
        own cold-node-plus-gateway-connect scenario) get missed entirely — the
        loop would exit at the idle-gap boundary having never seen it. Before
        any prompt has been observed, only ``outer_timeout`` can end the loop;
        the idle-gap clock starts only once a prompt has actually been handled.
        On a fresh launch the version banner also starts that clock (it proves
        Claude Code is drawing), so a screen that never shows a two-rail
        composer, such as the older one-separator TUI, ends one ``idle_gap``
        after the banner instead of at ``outer_timeout``. Each dialog answered
        after the banner resets the clock as usual.

        This method is awaited directly from initialize(), which runs on
        cao-server's single asyncio event loop. Every tmux-backed call here
        is offloaded via ``asyncio.to_thread`` and every sleep is
        ``asyncio.sleep`` (see #451): a blocking ``time.sleep``/subprocess
        exec here would freeze the WHOLE OS thread, serializing every other
        in-flight request for as long as this loop ran.

        Args:
            idle_gap: Seconds of no-new-prompt quiet that ends the loop. Defaults
                to the ``startup_prompt_handler_timeout`` setting.
            outer_timeout: Hard cap (seconds) on total handler runtime. Defaults
                to the ``provider_init_timeout`` setting; initialize() passes the
                per-profile-resolved value so a containerized profile's longer
                init budget also governs this handler.
            command: The command this launch runs. Without it, no launch is known
                to have asked for bypass mode, so the bypass dialog is not answered.
        """
        if idle_gap is None:
            idle_gap = get_server_settings()["startup_prompt_handler_timeout"]
        if outer_timeout is None:
            outer_timeout = get_server_settings()["provider_init_timeout"]
        outer_deadline = time.monotonic() + outer_timeout
        read_retry_available = True

        async def read_history(**options: Any) -> str:
            nonlocal read_retry_available
            read = get_backend().get_history
            try:
                return await asyncio.to_thread(read, self.session_name, self.window_name, **options)
            except TerminalReplyTimeoutError:
                # herdr-app waits up to 10 seconds each for the terminal lookup and screen read.
                if not read_retry_available or outer_deadline - time.monotonic() < 20:
                    raise
                read_retry_available = False
                return await asyncio.to_thread(read, self.session_name, self.window_name, **options)

        last_prompt_time = time.monotonic()
        any_prompt_handled = False
        # Fresh launch only: the banner was seen, so the idle-gap clock runs even
        # before any prompt is handled (see the docstring).
        banner_clock_started = False
        asked_for_bypass = self._command_asks_for_bypass_mode(command)
        bypass_accepted = False
        bypass_mismatch_logged = False
        bypass_mismatch_polls = 0  # consecutive polls that saw the words in an unknown shape
        trust_accepted = False
        # Keyed on the matched title ("Newer Opus model available"), not a bool:
        # one nudge can be shown PER TIER, so a single flag would swallow the
        # second and third and leave init blocked behind an unanswered dialog.
        # Keying on the title also stops the dismissed dialog's own text, which
        # stays in the capture buffer, from being answered again forever.
        upgrade_declined: set[str] = set()
        while True:
            now = time.monotonic()
            if now >= outer_deadline:
                logger.warning("Startup prompt handler hit provider_init_timeout outer cap")
                return
            if (any_prompt_handled or banner_clock_started) and now - last_prompt_time >= idle_gap:
                if not any_prompt_handled:
                    logger.info(
                        "Terminal %s: Claude Code banner shown but no composer drawn within "
                        "%ss; leaving readiness to wait_until_status",
                        self.terminal_id,
                        idle_gap,
                    )
                return  # no new prompt within the idle gap — startup settled

            output = await read_history()
            if not output:
                await asyncio.sleep(1.0)
                continue

            clean_output = re.sub(ANSI_CODE_PATTERN, "", output)

            # 1) Handle bypass permissions prompt (before or after the trust prompt,
            #    by version). Only act once — the text stays in the buffer after
            #    dismissal. The phrase alone is not enough (#1781): the launch must
            #    have asked for bypass mode, and the dialog must be what the screen
            #    shows now, read from the viewport and not from the history above
            #    it. The viewport is only read when the history has the phrase.
            bypass_cursor_on: Optional[str] = None
            bypass_mismatched_now = False
            if (
                not bypass_accepted
                and asked_for_bypass
                and re.search(BYPASS_PROMPT_PATTERN, clean_output)
            ):
                viewport = await read_history(visible_only=True)
                bypass_cursor_on = self._bypass_dialog_cursor_option(viewport)
                if bypass_cursor_on is None:
                    mismatch = self._bypass_dialog_mismatch(viewport)
                    bypass_mismatched_now = mismatch is not None
                    # The words are on the screen but not in a shape CAO answers. A dialog
                    # that is half drawn fails one poll and passes the next, so say so only
                    # when two polls in a row fail, and once: otherwise the launch just
                    # waits out provider_init_timeout in silence.
                    if mismatch is not None and bypass_mismatch_polls >= 1:
                        if not bypass_mismatch_logged:
                            bypass_mismatch_logged = True
                            logger.warning(
                                "Terminal %s: the screen shows the bypass permissions words, "
                                "but CAO did not answer them: %s. If this is Claude Code's "
                                "dialog, answer it by hand.",
                                self.terminal_id,
                                mismatch,
                            )
            bypass_mismatch_polls = bypass_mismatch_polls + 1 if bypass_mismatched_now else 0
            if bypass_cursor_on is not None:
                from cli_agent_orchestrator.services.status_monitor import status_monitor

                logger.info("Bypass permissions prompt detected, auto-accepting")
                # The cursor starts on "No, exit": Down moves it to "Yes, I accept", then
                # Enter. A cursor already on "Yes, I accept" gets Enter only; a Down there
                # could wrap the list round to "No, exit" (as the trust branch avoids too).
                if bypass_cursor_on != BYPASS_DIALOG_OPTION_WORDS[1]:
                    status_monitor.notify_input_sent(self.terminal_id)
                    await asyncio.to_thread(
                        get_backend().send_special_key,
                        self.session_name,
                        self.window_name,
                        "Down",
                    )
                    await asyncio.sleep(0.5)
                status_monitor.notify_input_sent(self.terminal_id)
                await asyncio.to_thread(
                    get_backend().send_special_key, self.session_name, self.window_name, "Enter"
                )
                bypass_accepted = True
                any_prompt_handled = True
                last_prompt_time = time.monotonic()  # reset idle timer — trust prompt may follow
                await asyncio.sleep(1.0)
                continue

            # 2) Handle workspace trust prompt.
            #    Guarded and `continue`d rather than returned: the trust dialog is
            #    not necessarily the LAST one — the model-upgrade nudge below
            #    renders after it — and returning here left that nudge sitting
            #    unanswered until init timed out. The guard is what makes the
            #    `continue` safe, since the accepted dialog's text stays in the
            #    capture buffer and would otherwise be re-answered every second.
            if not trust_accepted and re.search(TRUST_PROMPT_PATTERN, clean_output):
                from cli_agent_orchestrator.services.status_monitor import status_monitor

                logger.info("Workspace trust prompt detected, auto-accepting")
                # Claude Code used to preselect "Yes", but v2.1.250 changed the
                # default to "No, exit". Inspect the latest matching option line
                # so we remain compatible with both layouts. The prompt's prior
                # rendering can remain in scrollback, hence rfind rather than
                # examining the first occurrence. Both labels count: the folder row and the
                # repository row (2.1.354 in a git worktree).
                trust_pos = [m.start() for m in re.finditer(TRUST_PROMPT_PATTERN, clean_output)][-1]
                line_start = clean_output.rfind("\n", 0, trust_pos) + 1
                line_end = clean_output.find("\n", trust_pos)
                if line_end == -1:
                    line_end = len(clean_output)
                trust_line = clean_output[line_start:line_end]
                yes_selected = (
                    re.search(r"[>❯]", trust_line[: trust_pos - line_start]) is not None
                    or "No, exit" not in clean_output
                )
                if not yes_selected:
                    status_monitor.notify_input_sent(self.terminal_id)
                    await asyncio.to_thread(
                        get_backend().send_special_key,
                        self.session_name,
                        self.window_name,
                        "Down",
                    )
                    await asyncio.sleep(0.5)
                status_monitor.notify_input_sent(self.terminal_id)
                await asyncio.to_thread(
                    get_backend().send_special_key, self.session_name, self.window_name, "Enter"
                )
                trust_accepted = True
                any_prompt_handled = True
                last_prompt_time = time.monotonic()  # reset — upgrade nudge may follow
                await asyncio.sleep(1.0)
                continue

            # 3) Decline the Bedrock model-upgrade nudge. Checked BEFORE the
            #    banner below because this dialog renders in place of the banner,
            #    not alongside it — the REPL only draws once it is answered.
            #    finditer, not search: a second tier's nudge renders BELOW the
            #    already-answered first one, which stays in the capture buffer.
            #    re.search would keep returning that stale first title, find it
            #    in upgrade_declined, and skip — leaving the live dialog
            #    unanswered until init timed out. The LAST unanswered match is
            #    taken because the live dialog is the bottom-most one.
            title = next(
                (
                    m.group(0)
                    for m in reversed(list(re.finditer(MODEL_UPGRADE_PROMPT_PATTERN, clean_output)))
                    if m.group(0) not in upgrade_declined
                ),
                None,
            )
            if title is not None:
                from cli_agent_orchestrator.services.status_monitor import status_monitor

                logger.info("Model upgrade nudge detected (%s), declining", title)
                # Choose the numbered "No" option directly. The dialog advertises
                # Esc as cancel, but a live elastic-worker run showed Esc leaving
                # this prompt standing while typing "2" dismissed it immediately.
                # The prompt is a stable two-choice migration dialog whose own
                # rendered contract names "1. Yes" and "2. No"; selecting the
                # explicit negative choice also persists Claude's decision.
                status_monitor.notify_input_sent(self.terminal_id)
                await asyncio.to_thread(
                    get_backend().send_keys, self.session_name, self.window_name, "2"
                )
                upgrade_declined.add(title)
                any_prompt_handled = True
                last_prompt_time = time.monotonic()  # reset — another tier may follow
                await asyncio.sleep(1.0)
                continue

            # 4) Claude Code fully started: the EMPTY composer is drawn.
            #    A fresh launch is ready only once the input box is on screen
            #    (bare ❯ or its ``Try "..."`` placeholder between two rails;
            #    extract_current_composer returns "" for exactly that). The
            #    version banner alone is not ready: on a first run Claude Code
            #    draws "Welcome to Claude Code" / "Claude Code v…" BEFORE the
            #    folder-trust dialog, so returning on the banner left that dialog
            #    unanswered and init timed out behind it. Keep polling and
            #    answering the dialogs above until the composer shows. The echoed
            #    launch command cannot pass this check either: its quoted "> "
            #    lines have no rail above AND below them (the reason the old bare
            #    IDLE_PROMPT_PATTERN check was removed), and no dialog above has
            #    a prompt row right under its top rail. If no composer ever shows,
            #    the loop ends one idle gap after the banner (or at its cap when
            #    no banner shows either), and wait_until_status() remains the
            #    real readiness gate. The banner is never the ready signal here:
            #    it only starts the idle-gap clock, so a screen without a two-rail
            #    composer (the older one-separator TUI) does not wait out the
            #    whole cap. A resumed session keeps its own rule below.
            if not self._resume_session_id:
                if self.extract_current_composer(clean_output) == "":
                    logger.info("Claude Code started (composer drawn)")
                    self._startup_ready_seen = True
                    return
                if (
                    not banner_clock_started
                    and not any_prompt_handled
                    and re.search(STARTUP_BANNER_PATTERN, clean_output)
                ):
                    banner_clock_started = True
                    last_prompt_time = time.monotonic()
                await asyncio.sleep(1.0)
                continue

            # A resumed session still counts the banner as ready, as before.
            if re.search(STARTUP_BANNER_PATTERN, clean_output):
                logger.info("Claude Code started without prompts")
                self._startup_ready_seen = True
                return

            # 5) A resumed session's ready screen (#1277). Claude Code draws a
            #    ``--resume`` conversation in the alternate screen, which has no
            #    scrollback, so once the conversation is longer than one screen
            #    the banner above has scrolled off it and never matches: every
            #    such launch ran to the outer cap. What a resumed REPL does show
            #    at the bottom is its EMPTY composer box (a rule, a bare prompt
            #    glyph, a rule; NEW_TUI_BOX_PATTERN), captured live on 2.1.322
            #    (test/providers/fixtures/claude_code_1277_resumed_ready_*.txt).
            #    The echoed launch command cannot satisfy it (no rules around a
            #    bare prompt), and neither can a choice dialog ("❯ No, exit" is
            #    not an empty prompt); every dialog above is also checked first
            #    in the same pass. Only a resume uses this check; a fresh launch
            #    uses the composer check in step 4.
            if self._resume_session_id and NEW_TUI_BOX_PATTERN.search(clean_output):
                logger.info("Resumed Claude Code session ready (composer drawn)")
                self._startup_ready_seen = True
                return

            await asyncio.sleep(1.0)

    async def _prepare_telemetry(
        self, profile: Optional["AgentProfile"], base_settings: Optional[str]
    ) -> Optional[str]:
        """Keep the launch settings whether or not the shell accepts telemetry.

        :param profile: The profile loaded for this launch.
        :param base_settings: Inline JSON for the Stop hook and supported inbox socket.
        :returns: The private settings path, or None to keep the inline settings.
        """
        pane = (self.session_name, self.window_name)
        return await telemetry_launch.prepare_claude(
            self.terminal_id,
            self._agent_profile,
            lambda: get_backend().get_pane_shell(*pane),
            lambda: get_backend().get_pane_working_directory(*pane),
            contained=profile is not None and profile.container is not None,
            base_settings=base_settings,
        )

    async def initialize(self) -> bool:
        """Start Claude Code and wait for its first ready screen.

        :returns: True when the CLI is ready.
        :raises TimeoutError: The shell or CLI failed to initialize in time.
        :raises ProviderError: The launch profile or required controls are invalid.
        """
        from cli_agent_orchestrator.services.status_monitor import status_monitor

        # Load the profile once so the per-profile provider_init_timeout override
        # (if any) governs every wait below, and reuse it for the command build
        # so the profile is not read from disk twice.
        self._init_started_at = datetime.now(timezone.utc)
        self._startup_ready_seen = False
        profile = self._load_profile()
        init_timeout = self.get_init_timeout(profile)

        # Wait for shell prompt to appear in the tmux window
        if not await wait_for_shell(self.terminal_id, timeout=init_timeout):
            raise TimeoutError(f"Shell initialization timed out after {init_timeout}s")

        # #1277: remember which process is the shell, so a busy start can be
        # told apart from a pane whose ``claude`` exited (see
        # _busy_with_evidence_of_real_work). Best-effort: no reading only means
        # a busy start is never accepted, the pre-#1277 behaviour.
        if get_backend().foreground_shows_start:
            self._launch_shell = await asyncio.to_thread(self._read_pane_command)

        # Build properly escaped command string
        command = await asyncio.to_thread(self._build_claude_command, profile)
        command = await self._check_context_launch(command, init_timeout, profile)

        # Prevent the bypass permissions dialog from appearing (settings-based
        # fix), but only when this command can show it, and never by replacing a
        # settings file that could not be read (#1781).
        # This does blocking file I/O (~/.claude/settings.json read+write)
        # directly on the event loop this coroutine runs on -- small in
        # practice, but offloaded for the same reason as the calls below (#451).
        if self._command_bypasses_permissions(command):
            await asyncio.to_thread(self._ensure_skip_bypass_prompt_setting)

        # Send Claude Code command using the backend. Arm the StatusMonitor
        # stickiness gate so the launching command can drive a fresh
        # PROCESSING transition past any stale ready latch. Offloaded to a
        # thread (see _handle_startup_prompts' own docstring, #451) so this
        # single subprocess exec can't add to the same event-loop-blocking
        # pileup under concurrent session creation.
        # Keep the telemetry shell step out of the context and permission checks.
        unset, separator, invocation = command.partition("; ")
        args = shlex.split(invocation)
        base_settings = args[-1] if args[-2:-1] == ["--settings"] else None
        telemetry_settings = await self._prepare_telemetry(profile, base_settings)
        launch_command = command
        if telemetry_settings:
            if base_settings:
                args[-1] = telemetry_settings
            else:
                args.extend(["--settings", telemetry_settings])
            telemetry_check = telemetry_launch.check_line(self.terminal_id)
            launch_command = f"{unset}{separator}{telemetry_check}{shlex.join(args)}"
        status_monitor.notify_input_sent(self.terminal_id)
        await asyncio.to_thread(
            get_backend().send_keys, self.session_name, self.window_name, launch_command
        )

        # Handle startup prompts (bypass permissions + workspace trust).
        # Pass the resolved timeout as the outer cap so a containerized profile's
        # longer init budget also governs the startup-prompt handler.
        await self._handle_startup_prompts(outer_timeout=init_timeout, command=command)

        # Wait for Claude Code prompt to be ready.
        # Accept IDLE, COMPLETED, and WAITING_USER_ANSWER — some CLI versions show a startup
        # message that get_status() interprets as a completed response.
        # The StatusMonitor push pipeline (FifoReader -> get_status(buffer))
        # drives wait_until_status; it only fires once the provider's own
        # get_status returns IDLE/COMPLETED on Claude-rendered content, so the
        # old stale-zsh-prompt false-IDLE guard is no longer needed.
        #
        # WAITING_USER_ANSWER added to this accept-set on purpose. Before this change, ANY
        # interactive choice-type prompt this file doesn't explicitly dismiss (bypass/trust above)
        # was structurally indistinguishable from a genuinely hung/broken launch: both left the
        # terminal sitting outside {IDLE, COMPLETED} until init_timeout, at which point
        # `create_terminal`'s own except-block tore the whole session down (kill_session, FIFO
        # stop, DB row deleted) -- so the operator never even got a CHANCE to see and answer it.
        # Confirmed live and 100% reproducible on an unpatched build via
        # CLAUDE_CODE_FORCE_FULLSCREEN_UPSELL=1. WAITING_USER_ANSWER is CAO's own existing,
        # positive-evidence-only status (never a default/fallback -- see get_status()'s own
        # WAITING_USER_ANSWER_PATTERN check above), so accepting it here cannot make initialize()
        # return early on a blank/still-launching terminal the way accepting UNKNOWN would.
        if not await wait_until_status(
            self.terminal_id,
            {TerminalStatus.IDLE, TerminalStatus.COMPLETED, TerminalStatus.WAITING_USER_ANSWER},
            timeout=init_timeout,
            polling_interval=1.0,
        ):
            # Bare TimeoutError here, not TerminalInputBlockedError (round-3 review fix,
            # call-me-ram): this is the genuine "never reached any recognized status" case --
            # IDLE/COMPLETED/WAITING_USER_ANSWER all missed within the timeout window. The
            # keep-worker-alive signal for a *recognized* WAITING_USER_ANSWER prompt no longer
            # needs to flow through this raise site as of the round-2 fix -- it now comes from
            # send_input's own guard (ClaudeCodeProvider.blocks_orchestrated_input_while_waiting_user_answer),
            # which fires independently of what exception initialize() raises. Keeping this
            # fallback a TimeoutError instead restores main's clean teardown for a genuinely
            # broken/unrecognized launch, rather than leaving an unreapable worker alive in
            # UNKNOWN status that answer_user_prompt would hard-refuse to touch (it only accepts
            # WAITING_USER_ANSWER) and that no watchdog reaps.
            if not await asyncio.to_thread(self._busy_with_evidence_of_real_work):
                raise TimeoutError(f"Claude Code initialization timed out after {init_timeout}s")
            # #1277: the supervisor is up and running a turn somebody started in
            # its pane. Failing init here tore its session down, workers and all.
            # The deadline is not extended: this is one read at the same deadline.
            logger.warning(
                "Claude Code terminal %s is PROCESSING at the %ss init deadline with "
                "evidence of real work (input after a ready screen, or a recorded CAO "
                "call); treating it as started instead of failing init",
                self.terminal_id,
                init_timeout,
            )

        # The status wait fires as soon as the input box RENDERS, but the Ink
        # renderer drops keystrokes for a beat after that — "box rendered" is
        # not "box accepting input". Gate on actual input readiness so the
        # first paste does not race the widget (best effort: a False return
        # proceeds anyway rather than failing init).
        await self.wait_until_input_ready()

        await asyncio.to_thread(self._share_launch_shell_with_input_guard)
        if telemetry_settings:
            await telemetry_launch.settle(self.terminal_id, self._agent_profile)

        self._initialized = True
        return True

    def _share_launch_shell_with_input_guard(self) -> None:
        """Let CAO refuse input once this pane is back at its shell.

        The guard in ``terminal_service`` refuses input while the pane's
        foreground process has the name in ``shell_baseline``. That is only
        right if a running Claude shows another name, and it does not always: a
        ``claude`` that is a bash script which does not ``exec`` the real program
        shows ``bash`` for its whole life. So this runs once Claude is ready and
        compares the two names. If they are equal, or one could not be read, the
        guard stays off and input is delivered as before.

        The name stays the one of this launch. If a person later starts Claude
        again in the pane through such a script, its input is refused, as for
        Codex.
        """
        current = self._read_pane_command()
        if self._launch_shell and current and current != self._launch_shell:
            self.shell_baseline = self._launch_shell
            return
        logger.info(
            "Terminal %s: the pane's foreground process is %s with Claude Code running and was "
            "%s before the launch; CAO cannot tell from it when Claude Code exits, so input "
            "is not checked for that",
            self.terminal_id,
            current,
            self._launch_shell,
        )

    def _busy_with_evidence_of_real_work(self) -> bool:
        """At the readiness deadline: is this a working supervisor, not a failed start?

        True only when BOTH hold (#1277):

        * the terminal's current status is PROCESSING; and
        * real work demonstrably started:
          - real input reached the pane: the startup handler saw the REPL's
            ready screen during this init (``_startup_ready_seen``), and CAO
            sends nothing after that, so a running turn came from the pane; or
          - the terminal made a CAO call the server recorded: a launch record
            naming it as the caller (``assign``/``handoff``) or an ephemeral
            profile it owns (``create_ephemeral_agent``).

        and ``claude`` is still the pane's foreground process
        (``_claude_still_in_pane``): a stale PROCESSING screen over a pane that
        is back at its shell is never accepted.

        PROCESSING alone is not enough: CAO's own launch keystrokes arm the
        PROCESSING transition. Any failure to read either signal answers False,
        so the launch fails exactly as it did before. Synchronous (status and DB
        reads); initialize() runs it through ``asyncio.to_thread``.
        """
        from cli_agent_orchestrator.clients.database import terminal_has_recorded_cao_call
        from cli_agent_orchestrator.services.status_monitor import status_monitor

        try:
            if status_monitor.get_status(self.terminal_id) != TerminalStatus.PROCESSING:
                return False
            since = self._init_started_at
            evidence = self._startup_ready_seen or (
                since is not None and terminal_has_recorded_cao_call(self.terminal_id, since)
            )
            return evidence and self._claude_still_in_pane()
        except Exception:
            logger.warning(
                "Could not check %s for evidence of real work at the init deadline",
                self.terminal_id,
                exc_info=True,
            )
            return False

    def _read_pane_command(self) -> Optional[str]:
        """The pane's foreground process name, or None when it cannot be read."""
        try:
            command = get_backend().get_pane_current_command(self.session_name, self.window_name)
        except Exception:
            logger.warning(
                "Could not read the foreground process of %s", self.terminal_id, exc_info=True
            )
            return None
        return command if isinstance(command, str) and command else None

    def _claude_still_in_pane(self) -> bool:
        """Is something other than the pre-launch shell in the pane's foreground?

        The same comparison Codex and Kiro use for their exit-to-shell checks
        (current foreground command against the shell read before launch). Fails
        closed: with no pre-launch reading, or no current one, CAO cannot tell
        ``claude`` from the shell and answers False.
        """
        if self._launch_shell is None:
            logger.warning(
                "Terminal %s: no pre-launch shell reading; not accepting a busy start",
                self.terminal_id,
            )
            return False
        current = self._read_pane_command()
        if current is None or current == self._launch_shell:
            logger.warning(
                "Terminal %s: the pane's foreground process is %s (the shell was %s); "
                "not accepting a busy start",
                self.terminal_id,
                current,
                self._launch_shell,
            )
            return False
        return True

    async def wait_until_input_ready(self, timeout: float = 5.0) -> bool:
        """Settle-check readiness gate for the Ink input box.

        The new-TUI input box matching NEW_TUI_BOX_PATTERN appears one render
        pass before the widget accepts keystrokes. Require the rendered pane
        content to be STABLE across two consecutive captures ~0.5s apart (and
        still showing the input box) before declaring input-ready. A changing
        pane means Ink is still painting startup content (banner, tips, MCP
        status), during which the first keystrokes get dropped.

        Uses capture-pane (rendered screen) rather than the pipe-pane buffer:
        stability of the RENDERED output is the actual readiness signal.
        """
        poll = 0.5
        deadline = time.monotonic() + timeout
        previous: Optional[str] = None
        while time.monotonic() < deadline:
            try:
                current = get_backend().get_history(
                    self.session_name, self.window_name, tail_lines=40
                )
            except Exception as exc:  # backend hiccup: don't fail init for the gate
                logger.warning("input-ready settle check capture failed: %s", exc)
                return False
            if (
                previous is not None
                and current == previous
                and NEW_TUI_BOX_PATTERN.search(strip_terminal_escapes(current))
            ):
                logger.debug("input-ready settle check passed for %s", self.terminal_id)
                return True
            previous = current
            await asyncio.sleep(poll)
        logger.warning(
            "input-ready settle check timed out after %.1fs for %s; proceeding anyway",
            timeout,
            self.terminal_id,
        )
        return False

    @staticmethod
    def _without_session_name_rule(lines: List[str]) -> List[str]:
        """``lines`` without a trailing session-name rule and the blank rows above it.

        A named session draws "──────── <name> ─" as the last row under a dialog.
        All pages of one AskUserQuestion call keep the height of the tallest page,
        and the padding goes under the footer, above that rule: a page shorter
        than an earlier one has blank rows there that no ``rstrip`` can reach.
        Returns ``lines`` unchanged when the last non-blank row is anything else,
        so an idle input box (whose last rule is plain) is not touched.
        """
        last = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip()), None)
        if last is None or not _SESSION_NAME_RULE_PATTERN.match(lines[last]):
            return lines
        while last > 0 and not lines[last - 1].strip():
            last -= 1
        return lines[:last]

    @staticmethod
    def _review_answers_page_at_bottom(rows: List[str]) -> bool:
        """Whether escape-free screen rows end in AskUserQuestion's "Review your answers" page.

        Structure, blank rows dropped first:

        - "1. Submit answers" directly followed by "2. Cancel", each alone on its
          row, within the last ``_REVIEW_ANSWERS_CHOICES_BOTTOM_ROWS`` rows, and
          exactly one of the two carrying the selection cursor. A numbered list an
          agent wrote has no cursor; a live Select always has exactly one.
        - the heading "Review your answers", alone on a row, above them, with no
          rule and no tab row between: the search goes up from the choices and
          stops at the dialog's own top, however many rows the answers take.
        - below them no prompt row and no response marker: either means the screen
          has moved on and the page is transcript, not a live dialog. The
          session-name rule a named session draws under the page is neither.

        ``rows`` is a bounded read (the visible screen, or the last 50 lines on
        herdr), and the page is not bounded, so the read can start below the
        heading: inside the answers, with the heading, the tab row and the rule
        above them all cut off. When the search reaches the first row of
        ``rows`` having met none of the three, the dialog's top was never in
        the read, and the answer is True: a missed page gets a message typed
        into it and its Enter submits a person's answers, while a wrong True
        only holds a message. A read that does show the dialog's top (a tab row
        or a rule) and no heading under it is still not the page.
        """
        region = [ln for ln in rows if ln.strip()]
        floor = max(len(region) - _REVIEW_ANSWERS_CHOICES_BOTTOM_ROWS + 1, 1)
        for i in range(len(region) - 1, floor - 1, -1):
            submit = REVIEW_ANSWERS_SUBMIT_PATTERN.match(region[i - 1])
            cancel = REVIEW_ANSWERS_CANCEL_PATTERN.match(region[i])
            if submit and cancel:
                break
        else:
            return False
        if bool(submit.group("cursor")) == bool(cancel.group("cursor")):
            return False
        for row in reversed(region[: i - 1]):
            if REVIEW_ANSWERS_HEADING_PATTERN.match(row):
                break
            if _ASK_TAB_ROW_PATTERN.match(row) or re.match(r"[ \t]*─{20,}", row):
                return False
        # No ``else``: running off the top of a read that never showed the
        # dialog's top is a page taller than the read. See the docstring.
        return not any(
            _PROMPT_ROW_PATTERN.match(ln) or EXTRACTION_RESPONSE_PATTERN.search(ln)
            for ln in region[i + 1 :]
        )

    @staticmethod
    def _user_answer_dialog_at_bottom(output: str, raw_output: Optional[str] = None) -> bool:
        """Whether escape-free pane text ends in a dialog only a user may answer.

        The one definition of the AskUserQuestion / permission / plan-approval
        detection, shared by ``get_status``'s buffer path and
        ``shows_user_answer_dialog`` so the two cannot drift.

        ``raw_output`` is the same read before its escapes were stripped, when the caller
        has it (``get_status`` does; ``shows_user_answer_dialog`` reads a rendered pane and
        does not). The footer rule anchors to a line start, and a raw pipe-pane stream draws
        the rows of a dialog with cursor moves and no newline between them, so the footer is
        searched in the raw text with those moves turned into newlines.
        """
        # Anchor dialog detection to the bottom region only. Dialog chrome is
        # always rendered at the bottom; matching the full buffer false-positives
        # on stale scrollback containing "↑/↓ to navigate" (issue #405).
        # A named session's rule under the dialog, and the padding a shorter page
        # leaves above it, would push the footer out of the windows below (#896).
        lines = ClaudeCodeProvider._without_session_name_rule(output.split("\n"))
        bottom_region = "\n".join(lines[-_DIALOG_BOTTOM_LINES:])
        # AskUserQuestion footer can be pushed down by notes-hint, error banner,
        # or IDE status line — use a 6-line anchor.
        # Deliberately asymmetric window sizes (round-3 review, gutosantos82): the trust/bypass
        # exclusion below reads the last 15 rows while the WAITING match itself reads only the
        # last 6 (``dialog_rows[-6:]``). Both windows are cut from the SAME list of non-blank
        # rows (``dialog_rows``), so the exclusion window is a strict superset of the match
        # window however many blank rows the buffer ends in. This is fail-closed, not a bug --
        # a trust/bypass dialog can only ever be excluded MORE often, never less, so it can't
        # accidentally let a real trust/bypass dialog through as WAITING_USER_ANSWER. (The 15
        # lines of ``bottom_region`` keep blank rows; with 13 or more of them the trust row fell
        # outside it while the footer was still in the match window.)
        #
        # The raw stream draws the rows of a dialog with cursor moves and no newline between
        # them ("3. No" and the footer arrive as one run), and the footer pattern anchors to a
        # line start. So the rows are read from text with those row moves turned into newlines,
        # the same helper the approval bridge reads the stream with. The session-name rule a
        # named session draws under a dialog (and the padding above it) is dropped first, so it
        # cannot push the footer out of either window (#896).
        footer_source = output if raw_output is None else raw_output
        dialog_rows = [
            r
            for r in ClaudeCodeProvider._without_session_name_rule(
                plain_screen_text(footer_source).split("\n")
            )
            if r.strip()
        ]
        dialog_window = "\n".join(dialog_rows[-_DIALOG_BOTTOM_LINES:])

        if (
            not re.search(TRUST_PROMPT_PATTERN, dialog_window)
            and not re.search(BYPASS_PROMPT_PATTERN, dialog_window)
            # Same reason as trust/bypass: _handle_startup_prompts declines this
            # one itself, so surfacing it as WAITING_USER_ANSWER would ask an
            # operator to answer a dialog that is about to answer itself. Its
            # footer is "Enter to confirm · Esc to cancel", which the WAITING
            # match below would otherwise hit.
            and not re.search(MODEL_UPGRADE_PROMPT_PATTERN, dialog_window)
        ):
            # AskUserQuestion: "↑/↓ to navigate" in bottom chrome (last 6 lines).
            # Known residual: agent prose containing this exact string in the
            # 6-line footer window of an idle prompt will false-positive as
            # WAITING. Full fix needs structural composer detection (out of scope).
            # There is no unrecognised-footer warning on this path: a raw row can be many
            # rows merged.
            if ClaudeCodeProvider._footer_waiting(dialog_rows[-6:]):
                return True
            # Plan-approval: "Would you like to proceed?" with no nav footer.
            # Guard against dismissed dialog in scrollback: only classify as
            # WAITING if option markers appear AFTER the plan text AND neither
            # a separator (────) nor a response marker (⏺/●) follows them —
            # either indicates the agent proceeded past the dialog.
            plan_match = re.search(PLAN_APPROVAL_PATTERN, bottom_region)
            if plan_match:
                after_plan = bottom_region[plan_match.end() :]
                has_option_markers = re.search(r"^\s*(?:[❯>]\s*)?\d+\.", after_plan, re.MULTILINE)
                sep_after_plan = re.search(r"─{20,}", after_plan)
                response_after_options = False
                if has_option_markers:
                    last_option = None
                    for m in re.finditer(r"^\s*(?:[❯>]\s*)?\d+\.", after_plan, re.MULTILINE):
                        last_option = m
                    if last_option:
                        after_options = after_plan[last_option.end() :]
                        # EXTRACTION_RESPONSE_PATTERN (not RESPONSE_PATTERN):
                        # the newest TUI's response marker is ● which
                        # RESPONSE_PATTERN deliberately excludes, and its
                        # effort-footer lookahead keeps a "● high · /effort"
                        # line from counting as dismissal evidence.
                        response_after_options = bool(
                            EXTRACTION_RESPONSE_PATTERN.search(after_options)
                        )
                if has_option_markers and not sep_after_plan and not response_after_options:
                    return True
            # AskUserQuestion "Review your answers": no footer either (#896).
            if ClaudeCodeProvider._review_answers_page_at_bottom(lines):
                return True
        return False

    def get_status(self, output: str) -> TerminalStatus:
        """Get Claude Code status.

        Two detection paths:

        1. Native path (herdr backend): get_native_status() returns the full
           herdr agent state as a TerminalStatus. When non-None, buffer reads are
           skipped entirely. The only ambiguous case is IDLE -- herdr reports "idle"
           both before any task has been dispatched and after a task completed when
           the user focuses the tab (resetting "done" to "idle"). _task_dispatched
           (set by mark_input_received() on first send_input()) disambiguates:
           IDLE + _task_dispatched=True -> COMPLETED, otherwise -> IDLE.

        2. Buffer path (tmux backend, or herdr backend returning None): runs
           structural regex analysis over the rolling pipe-pane buffer supplied
           by the StatusMonitor push pipeline (FifoReader -> EventBus ->
           StatusMonitor). Uses a "thinking-before-separator" check as the
           primary PROCESSING indicator, plus position-based fallbacks. This
           path never reads tmux itself -- the buffer is passed in as ``output``.

        See: https://github.com/awslabs/cli-agent-orchestrator/issues/104
        """
        # Native status (herdr): when the backend knows agent state, trust it and
        # skip buffer reads. Tmux returns None -- falls through to buffer analysis.
        native = self._resolve_native_status(output)
        if native is not None:
            return native

        # herdr never pushes a buffer (pipe_pane is a no-op there); read live
        # pane content instead of falling through to "no output" on every call.
        output = self._resolve_buffer(output)
        if not output:
            return TerminalStatus.UNKNOWN

        # The StatusMonitor feeds the RAW pipe-pane buffer (cursor-positioning
        # escapes, in-place redraws, OSC titles) — not a tmux-rendered snapshot.
        # Strip escapes / normalize cursor moves to newlines so the structural
        # checks below see clean, line-oriented text. On already-clean input
        # (unit fixtures, capture-pane output) this is a near no-op.
        raw_output = output
        output = strip_terminal_escapes(output)
        if not output.strip():
            return TerminalStatus.UNKNOWN

        # Issue #407: content-based staleness guard. The tmux sliding window
        # (-S -200) is NOT monotonically growing — Ink composer-collapse and
        # short-line eviction can shrink it. Instead of raw length, compare a
        # hash of the tail region: while unchanged since mark_input_received,
        # the screen hasn't updated yet → PROCESSING.
        if self._input_generation > 0 and self._snapshot_tail_hash is not None:
            current_hash = self._tail_hash(output, self._TAIL_HASH_LINES)
            if current_hash == self._snapshot_tail_hash:
                return TerminalStatus.PROCESSING

        # PRIMARY PROCESSING check: walk backwards from the *last* separator.
        _sep_re = re.compile(r"(?:\x1b\[[0-9;]*m)*\u2500{20,}")
        _sep_positions = [m.start() for m in _sep_re.finditer(output)]
        # If a completion summary ("✻ <Verb>ed for Ns") appears AFTER the last
        # separator, the newest TUI has repainted the finished turn BOXLESS below
        # the last box's bottom border (its own separators flattened out of the
        # cleaned buffer). The spinner still sitting above that separator is then
        # stale, so suppress the spinner-before-separator walk and let the
        # COMPLETED branch win. During genuine processing nothing but the footer
        # follows the last separator, so this never hides a live turn.
        _boxless_completion_tail = False
        if _sep_positions:
            _tail = output[_sep_positions[-1] :]
            _last_summary = None
            for _m in _iter_spinner_matches(GET_STATUS_COMPLETION_PATTERN, _tail):
                if "Waiting" in _m.group(0):
                    continue  # background-wait line, not a completion summary (GH #392)
                _last_summary = _m
            # The summary only marks the turn finished if no LIVE spinner
            # renders after it. Claude prints interim summaries mid-turn
            # ("✻ Pondered for 8s") and then keeps working — e.g. a handoff
            # MCP call shows "● Calling cao-mcp-server…" with a fresh
            # "✢ Misting… (33s · ↑ 332 tokens)" spinner below the interim
            # summary. Treating that tail as completed mis-reports an active
            # MCP call as COMPLETED (and the StatusMonitor ready-latch then
            # pins it until the next input).
            _after_summary = _tail[_last_summary.end() :] if _last_summary else ""
            if (
                _last_summary is not None
                and not AFTER_SUMMARY_SPINNER_PATTERN.search(_after_summary)
                and not REDUCED_MOTION_SPINNER_PATTERN.search(_after_summary)
            ):
                _boxless_completion_tail = True
        if _sep_positions and not _boxless_completion_tail:
            pre_sep_lines = output[: _sep_positions[-1]].rstrip("\n").split("\n")
            for line in reversed(pre_sep_lines):
                if SEPARATOR_WALK_SPINNER_PATTERN.search(
                    line
                ) or REDUCED_MOTION_SPINNER_PATTERN.search(line):
                    return TerminalStatus.PROCESSING  # spinner before another separator
                if _sep_re.search(line):
                    break  # hit another separator first -- spinner is from a completed task

        # Find the LAST occurrence of each marker for fallback position checks.
        last_processing = None
        for spinner in _iter_spinner_matches(PROCESSING_PATTERN, output):
            last_processing = spinner

        last_idle = None
        for m in re.finditer(IDLE_PROMPT_PATTERN, output):
            last_idle = m

        last_response = None
        for m in re.finditer(RESPONSE_PATTERN, output):
            last_response = m

        # New-TUI completion summary ("✻ Sautéed for 1s"): the newest Claude Code
        # drops the ⏺ marker and shows this past-tense summary above the ❯ box
        # after a finished turn.
        last_completion = None
        for summary in _iter_spinner_matches(GET_STATUS_COMPLETION_PATTERN, output):
            if "Waiting" in summary.group(0):
                continue  # background-wait line, not a completion summary (GH #392)
            last_completion = summary

        # FALLBACK PROCESSING: spinner visible AND no separator follows it yet
        if last_processing and not re.search(r"\u2500{20,}", output):
            if last_idle is None or last_processing.start() > last_idle.start():
                return TerminalStatus.PROCESSING

        if self._user_answer_dialog_at_bottom(output, raw_output):
            return TerminalStatus.WAITING_USER_ANSWER

        # New Claude Code TUI PROCESSING: the input prompt is BOXED between two
        # separators, and the live spinner renders on the line DIRECTLY ABOVE the
        # box's top border — where the structural "spinner-before-separator" walk
        # above cannot see it (it breaks at the box's top separator). Anchor to
        # the box that actually CONTAINS the last ❯ prompt, then require a spinner
        # on the freshest non-blank line immediately above it. This rejects two
        # false positives the prior "spinner anywhere + any box" gate allowed:
        #   1. a stale spinner left above a response by an interrupted/finished
        #      turn (the line above the box is the response, not the spinner), and
        #   2. a mid-buffer separator-framed region (e.g. a markdown blockquote)
        #      that is not the real input box (it does not contain the last ❯).
        # Older builds (no box) fall through to the legacy ⏺-based logic unchanged.
        input_box = None
        if last_idle is not None:
            for box_start, box_end in _iter_new_tui_boxes(output):
                if box_start <= last_idle.start() < box_end:
                    input_box = (box_start, box_end)
        if input_box is not None:
            # Walk up from the box to the newest conversation row: footer chrome
            # ("⎿ Tip: …" hints and the rows they WRAP onto — PR #975 review,
            # P2-2 — blanks, the GH #459 own-line effort footer) and the status
            # area (the task list's indented checkbox rows, an indented
            # queued-message row — PR #975 review, P2-1) render BETWEEN the
            # live spinner and the box's top border, so checking only the
            # lines directly above the box misses an active spinner (false
            # COMPLETED during MCP calls, or IDLE once fix #1 above stops the
            # footer from false-matching COMPLETED via
            # EXTRACTION_RESPONSE_PATTERN). _newest_conversation_row is the one
            # definition of that row, shared with get_status_from_screen.
            above_lines = output[: input_box[0]].rstrip("\n").split("\n")
            newest_row = self._newest_conversation_row(above_lines)
            if newest_row is not None and (
                NEW_TUI_BOX_SPINNER_PATTERN.search(newest_row)
                or REDUCED_MOTION_SPINNER_PATTERN.search(newest_row)
            ):
                return TerminalStatus.PROCESSING
            # No spinner is drawn while text streams; see NEW_TUI_BOX_SUMMARY_PATTERN.
            if self._turn_still_in_flight("raw", above_lines):
                return TerminalStatus.PROCESSING

        # COMPLETED: the finished turn left output behind — a "✻ <Verb>ed for Ns"
        # completion summary OR a start-of-line response marker (legacy ⏺ or the
        # newest TUI's ●) — and the input prompt is visible. This is reached only
        # AFTER all the PROCESSING checks above, so any spinner still in the
        # rolling buffer is a STALE frame, not the live turn; no spinner-freshness
        # guard is applied here. (Such a guard wrongly pinned a finished turn at
        # IDLE when the newest TUI clipped the completion summary's duration —
        # "✻ Crunched for " — or rendered the summary on a · / * glyph frame that
        # COMPLETION_SUMMARY_PATTERN excludes; the ● response marker is the robust
        # fallback.) The ● is matched at line start only, so the mid-line
        # footer indicator "… esc to interrupt ● high · /effort" is never
        # counted. The footer's own-line variant ("● high · /effort" at
        # column 0) starts at line start too — that case is excluded by the
        # negative lookahead in EXTRACTION_RESPONSE_PATTERN, not by the
        # line-start anchor (GH #459).
        last_sol_response = None
        for m in re.finditer(EXTRACTION_RESPONSE_PATTERN, output):
            last_sol_response = m

        # BACKGROUND TASK still running (GH #392): the newest TUI prints the
        # turn's text response, shows an idle ❯ box, and renders
        # "✻ Waiting for N dynamic workflow(s) to finish" — a frame that looks
        # COMPLETED to the signature check below while work continues. Two
        # containment guards (review-hardened):
        # 1. Region: the live wait line renders just above the input box, i.e.
        #    within the last few lines of the rolling buffer — restrict the
        #    match to the buffer's final 20 lines so response-body text higher
        #    up can never trigger it.
        # 2. Recency: honor the wait line only while it is the NEWEST activity
        #    marker — once the task finishes, Claude prints a fresh response
        #    and/or completion summary BELOW it, re-enabling the normal
        #    COMPLETED path (a stale wait line can never pin PROCESSING).
        tail_region_start = len(output) - len("\n".join(output.split("\n")[-20:]))
        last_bg_wait = None
        for m in BACKGROUND_WAIT_PATTERN.finditer(output, tail_region_start):
            last_bg_wait = m
        if last_bg_wait is not None and not any(
            marker.start() > last_bg_wait.start()
            for marker in (last_completion, last_response, last_sol_response)
            if marker is not None
        ):
            return TerminalStatus.PROCESSING

        if last_idle is not None and (
            last_completion is not None
            or last_sol_response is not None
            or last_response is not None
        ):
            # Issue #407 paste-echo guard: when tail-hash differs but the
            # extracted last-response text matches the snapshot, block COMPLETED
            # unless the response marker count changed (proving new activity).
            if self._input_generation > 0 and self._snapshot_last_response is not None:
                current_response = self._extract_last_response_text(output)
                if current_response == self._snapshot_last_response:
                    clean = self._strip_effort_footer_lines(re.sub(ANSI_CODE_PATTERN, "", output))
                    current_count = len(list(re.finditer(r"[⏺●]\s+", clean)))
                    if current_count == self._snapshot_response_count:
                        return TerminalStatus.PROCESSING
            return TerminalStatus.COMPLETED

        # IDLE: shell prompt visible but no response yet (e.g. just initialized).
        if last_idle:
            return TerminalStatus.IDLE

        return TerminalStatus.UNKNOWN

    @staticmethod
    def _newest_conversation_row(above_lines: List[str]) -> Optional[str]:
        """The newest conversation row above the input box, where conversation
        excludes blank rows, chrome rows ("⎿ Tip: …", the effort footer, the
        tmux notices), THEIR WRAPPED CONTINUATIONS, and status-area rows
        (indented task-list and queued-message rows) — or None when nothing else
        sits above the box. This is the only row the live spinner can be on, and
        the row the end-of-turn summary lands on — and it is the ONLY definition
        of that row: both detector paths (get_status's input-box walk and
        get_status_from_screen) must go through this helper, never re-decide
        what counts as conversation (PR #975 review, P2-1 and P2-2; guarded by
        test_busy_pattern_settled_output_guard.py).

        One row shape is ambiguous in isolation (P2-2). A row indented to the ⎿
        text column (CHROME_CONTINUATION_ROW_PATTERN) is either the wrap of the
        "⎿ Tip: …"/"⎿ $ cmd" line above it — chrome, skip it — or a response's
        indented code block, which IS conversation and IS the newest row. The
        two render identically; only what sits above decides. So the walk keeps
        the first such row it meets (from the bottom) as a CANDIDATE and carries
        on up: a ⎿ row clears the candidate, because the rows below it were its
        wrap; a conversation row hands the candidate back, because the rows
        below it were a code block; and if the walk runs off the top the
        candidate is all there is. Later continuations do not replace the
        candidate, so a multi-row code block still reports its newest row.
        """
        candidate: Optional[str] = None
        for line in reversed(above_lines):
            if NEW_TUI_BOX_CHROME_PATTERN.match(line):
                candidate = None
                continue
            if (
                not line.strip()
                or EFFORT_FOOTER_LINE_PATTERN.match(line)
                or STATUS_AREA_ROW_PATTERN.match(line)
            ):
                continue
            if CHROME_CONTINUATION_ROW_PATTERN.match(line):
                if candidate is None:
                    candidate = line
                continue
            return candidate if candidate is not None else line
        return candidate

    @classmethod
    def _turn_ended_above_box(cls, above_lines: List[str]) -> bool:
        """True when the newest conversation line above the input box is the
        end-of-turn summary. Blank rows and box chrome are skipped on the way up.
        """
        newest = cls._newest_conversation_row(above_lines)
        return newest is not None and NEW_TUI_BOX_SUMMARY_PATTERN.match(newest) is not None

    def _turn_still_in_flight(self, path: str, above_lines: List[str]) -> bool:
        """After a dispatch, a box without the summary as its newest line above is
        a running turn, until a frame first seen TURN_END_GRACE_S ago comes back
        unchanged. ``path`` keeps the two detectors' frame clocks apart.

        The clock is per frame, not per path. The "screen" path is fed by two
        views of the same pane: the PYTE_SCREEN_ROWS-tall composite on every
        poll and the pane-height capture-pane read of the stale re-check (#558).
        The composite can hold rows the real pane has since cleared (a hook
        spinner, a slash-command hint), so the two views need not agree on the
        newest rows, and a single last-frame clock that each view restarts never
        reaches the grace period while a waiter polls. Each distinct frame keeps
        the time it was first seen; a view whose frame has not changed for the
        grace period falls back regardless of what the other view shows. A
        streaming answer and a retry countdown produce a new frame on every
        repaint, so their frames never age. The newest TURN_END_GATE_ROWS
        non-blank rows above the box are the frame, so a view's height does not
        enter into it either.
        """
        if not self._task_dispatched:
            return False
        if self._turn_ended_above_box(above_lines):
            self._turn_gate_frames.pop(path, None)
            return False
        newest = [ln.strip() for ln in above_lines if ln.strip()][-TURN_END_GATE_ROWS:]
        frame = "\n".join(newest)
        now = self._turn_gate_clock()
        seen = self._turn_gate_frames.setdefault(path, {})
        first_seen = seen.get(frame)
        if first_seen is None:
            seen[frame] = now
            while len(seen) > TURN_END_GATE_FRAMES:
                del seen[min(seen, key=seen.__getitem__)]
            return True
        if now - first_seen < TURN_END_GRACE_S:
            return True
        logger.info(
            "claude_code %s: no end-of-turn summary above the input box on a frame "
            "first seen %.0fs ago; falling back to the legacy ready verdict",
            self.terminal_id,
            now - first_seen,
        )
        return False

    # Opt in to pyte rendered-screen detection (gated by CAO_PYTE_STATUS). The
    # detector below is tuned for a COMPOSITED viewport, not the raw stream.
    supports_screen_detection = True
    # The raw rolling window never holds this TUI's input box mid-turn (GH #865).
    status_recheck_uses_screen = True

    @staticmethod
    def _has_idle_prompt_box(rows: List[str]) -> bool:
        """True when ``rows`` show the idle prompt box: a ``❯`` row with a ``────`` rail within
        two rows above and below it. A permission or choice dialog REPLACES this box, so a
        footer-looking line above one is text the agent printed, not a dialog."""
        rows = [r.rstrip() for r in rows if r.strip()]
        rails = [i for i, r in enumerate(rows) if re.search(r"─{8,}", r)]
        for i, r in enumerate(rows):
            if re.search(r"^[ \t]*[>❯](?:[\s\xa0]|$)", r) and (
                any(0 < i - k <= 2 for k in rails) and any(0 < k - i <= 2 for k in rails)
            ):
                return True
        return False

    @classmethod
    def _footer_waiting(cls, rows: List[str]) -> bool:
        """Whether ``WAITING_USER_ANSWER_PATTERN`` matches a row with no idle prompt box below it.

        A line that is exactly a footer, quoted in a code block of the agent's answer, matches the
        pattern by itself. A real dialog has no prompt box beneath it, so a box under the last
        matching row means the line was printed text.
        """
        matched = [i for i, r in enumerate(rows) if re.search(WAITING_USER_ANSWER_PATTERN, r)]
        if not matched:
            return False
        return not cls._has_idle_prompt_box(rows[matched[-1] + 1 :])

    @classmethod
    def _choice_dialog_shape(cls, rows: List[str]) -> Optional[str]:
        """The last row of a choice dialog, else None.

        A choice dialog has a cursor on one of at least two numbered rows, is not the prompt box,
        has NO idle prompt box anywhere on screen (a dialog replaces it), and ends in a hint line
        made of ``·``-separated hints (the last two rows joined when a narrow pane wrapped the
        footer so that its last row has no ``·``). The shape alone is not a status rule: with the box on
        screen, a numbered brief echoed as ``❯ 1. ...`` has the same rows.
        """
        rows = [r.rstrip() for r in rows if r.strip()]
        cursor_rows = [i for i, r in enumerate(rows) if _CHOICE_CURSOR_ROW.match(r)]
        if not cursor_rows or cls._has_idle_prompt_box(rows):
            return None
        cursor = cursor_rows[-1]
        if len([r for r in rows[cursor:] if _CHOICE_ROW.match(r)]) < 2:
            return None
        last = rows[-1].strip()
        if _RAIL_ROW.match(last) or _CHOICE_ROW.match(last):
            return None
        if "·" in last:
            return last
        # A hint line has a "·". A footer a narrow pane wrapped after its last "·" (or inside
        # its last hint) ends in a row without one: ``esc to cancel`` alone, or ``to cancel``.
        # The footer is then the row above, which has a "·", and this one joined.
        above = rows[-2].strip() if len(rows) >= 2 else ""
        if "·" in above and not _RAIL_ROW.match(above) and not _CHOICE_ROW.match(above):
            return f"{above} {last}"
        return None

    @classmethod
    def _wrapped_or_cut_footer(cls, rows: List[str]) -> bool:
        """A choice dialog whose footer was wrapped or cut by a narrow pane.

        ``tab to amend · ctrl+x r to report unwanted`` / ``prompt · esc to cancel`` has neither
        phrase pair on one row, and ``... report unwanted pr…`` is cut. What survives is the
        choice-dialog shape and a last row in which ``esc to cancel`` or ``tab to amend`` is a
        whole ``·``-separated segment (a trailing ``…`` ignored).
        """
        last = cls._choice_dialog_shape(rows)
        if last is None:
            return False
        return any(_is_footer_segment(seg) for seg in last.split("·"))

    def _warn_unrecognised_footer(self, rows: List[str], whole: str) -> None:
        """Log once per footer when a choice dialog ends in a footer no pattern recognises.

        Screen path only: a raw row may be many rows merged, and its text can be a user's own.
        Skipped while an idle prompt box is on screen, for a footer a pattern knows, and for the
        dialogs that have their own handling (plan approval, trust, bypass, model upgrade). At
        most 32 footers are remembered and 120 characters of each are logged, so a status line
        that changes under an echoed numbered brief cannot fill the log or the set.
        """
        if len(self._warned_footers) >= _WARNED_FOOTERS_MAX:
            return
        footer = self._choice_dialog_shape(rows)
        if footer is None:
            return
        footer = footer[:_WARNED_FOOTER_CHARS]
        if footer in self._warned_footers:
            return
        if re.search(WAITING_USER_ANSWER_PATTERN, footer) or any(
            re.search(known, whole)
            for known in (
                PLAN_APPROVAL_PATTERN,
                TRUST_PROMPT_PATTERN,
                BYPASS_PROMPT_PATTERN,
                MODEL_UPGRADE_PROMPT_PATTERN,
            )
        ):
            return
        self._warned_footers.add(footer)
        logger.warning(
            "[claude_code] terminal=%s: numbered choices with a cursor and an unrecognised "
            "footer %r; not reporting waiting_user_answer. If this is a permission dialog, "
            "WAITING_USER_ANSWER_PATTERN needs the new wording.",
            self.terminal_id,
            footer,
        )

    def get_status_from_screen(self, screen_lines: List[str]) -> TerminalStatus:
        """Detect status from a pyte-composited viewport (escape-free rows).

        Anchors on the bottom of the rendered screen — exactly what a human
        sees — rather than scanning a raw redraw stream. The StatusMonitor only
        calls this on settled / rising-edge frames (quiescence debounce), so it
        does not need to tolerate mid-repaint frames.

        Precedence: a live spinner in the bottom region wins (PROCESSING); then
        the Ink selection footer (WAITING_USER_ANSWER); then, if the BOXED input
        prompt is visible, COMPLETED when a response/completion-summary is on
        screen above it, else IDLE.

        The prompt must be the real input box — a ``❯``/``>`` line adjacent to a
        ``────`` separator — NOT any line containing ``> ``. During launch the
        echoed command (whose system-prompt text contains ``> ``) would
        otherwise read as an idle prompt and declare the terminal ready before
        Claude's TUI has even rendered, breaking init (observed live).
        """
        rows = [ln.rstrip() for ln in screen_lines if ln.strip()]
        if not rows:
            return TerminalStatus.UNKNOWN
        joined = "\n".join(rows)
        bottom = rows[-25:]

        # Real input box: a prompt line with a "────" rail BOTH within 2 rows
        # above AND within 2 rows below — the "──── / ❯ / ────" box Claude pins
        # to the bottom of the viewport. Located first because the spinner scan
        # below is scoped to it.
        sep_idx = [i for i, ln in enumerate(rows) if re.search(r"─{8,}", ln)]
        # Prompt line: ❯/> followed by whitespace OR alone at end-of-line. The
        # bare-glyph case matters because rows are rstrip()ed: an EMPTY prompt
        # box renders as "❯" + pyte's space padding, which rstrip reduces to a
        # bare "❯" that IDLE_PROMPT_PATTERN (glyph + whitespace) cannot match.
        # We deliberately do NOT require the prompt line to be empty — a ready
        # box carries placeholder text (❯ Try "fix typecheck errors").
        prompt_idx = [i for i, ln in enumerate(rows) if re.search(r"[>❯](?:[\s\xa0]|$)", ln)]
        # Require BOTH rails, not just one nearby separator: during launch the
        # echoed "> " system-prompt quote can land within 2 rows of a single
        # early-painted ──── rule, which a one-sided adjacency misread as a ready
        # prompt (premature IDLE on init — the first task then hits a not-ready
        # agent). The real box always has a rail above AND below the prompt.
        boxed_rows = [
            pi
            for pi in prompt_idx
            if any(0 < pi - si <= 2 for si in sep_idx) and any(0 < si - pi <= 2 for si in sep_idx)
        ]
        box_top = max(si for si in sep_idx if 0 < boxed_rows[-1] - si <= 2) if boxed_rows else None

        # Live spinner: "✻ <gerund>… (…)" — the boxed-prompt spinner or a bare
        # spinner line. Visible in a composited frame ⇒ genuinely working.
        #
        # Use ONLY the gerund-first NEW_TUI_BOX_SPINNER_PATTERN, not the looser
        # NEW_TUI_SPINNER_PATTERN. The loose pattern ([glyph][^\n]*ing…) is
        # documented (see its definition) as too permissive precisely because
        # its glyph class includes the markdown bullets "·"/"*", so a settled
        # response bullet ending in a gerund + ellipsis ("* …after deploying…")
        # in the bottom region reads as a live spinner — a false PROCESSING that
        # then latches and starves InboxService (delivers only on IDLE/COMPLETED).
        # The raw get_status() path already switched to the tight pattern for the
        # same reason; the screen path must match.
        #
        # GH #974: with the box on screen, only the NEWEST conversation row above
        # it can be the live spinner — the TUI draws the spinner under everything
        # the turn has printed so far, with only non-conversation rows (blank
        # rows, chrome rows and the rows they WRAP onto — PR #975 review P2-2 —
        # and the STATUS AREA: task-list rows and queued messages, PR #975
        # review P2-1) between it and the box. A conversation
        # row higher up is history, whatever it looks like: a finished response's
        # own duration parenthetical ("● Done. The fix is in place… (3m 12s)") is
        # the same text as a reduced-motion spinner row, and only its position
        # tells them apart. Scanning every bottom row for ANY match let that
        # settled row pin PROCESSING until it scrolled off, so
        # _wait_for_completion burned its whole budget as a timeout; stopping on
        # a status-area row instead hid a live spinner and reported a working
        # agent completed. _newest_conversation_row is the one definition of the
        # row, shared with the raw path's input-box walk in get_status(). Without
        # a box (launch, a full-screen dialog) nothing has settled yet, so the
        # whole bottom region is scanned as before.
        if box_top is not None:
            newest = self._newest_conversation_row(rows[:box_top])
            spinner_rows = [newest] if newest is not None else []
        else:
            spinner_rows = bottom
        if any(
            NEW_TUI_BOX_SPINNER_PATTERN.search(ln) or REDUCED_MOTION_SPINNER_PATTERN.search(ln)
            for ln in spinner_rows
        ):
            return TerminalStatus.PROCESSING

        if (
            (
                footer_waiting_on_screen(bottom)
                # The "Review your answers" page has no footer (#896); the same
                # structural check the raw path and the herdr pane check run.
                or self._review_answers_page_at_bottom(rows)
            )
            and not re.search(TRUST_PROMPT_PATTERN, joined)
            and not re.search(BYPASS_PROMPT_PATTERN, joined)
            and not re.search(MODEL_UPGRADE_PROMPT_PATTERN, joined)
        ):
            return TerminalStatus.WAITING_USER_ANSWER
        self._warn_unrecognised_footer(bottom, joined)

        # Background task still running (GH #392): "✻ Waiting for N dynamic
        # workflow(s)…" has no spinner ellipsis, so the spinner check above
        # misses it, while the response + boxed-prompt signature below would
        # read COMPLETED. Checked AFTER the Ink selection footer on purpose: a
        # permission prompt co-rendering with a wait line must surface as
        # WAITING_USER_ANSWER (a security gate the user has to answer), never
        # be masked as "working" — mirrors the raw path's precedence.
        #
        # The wait line is NOT always cleared on the finished repaint: Claude
        # Code 2.1.347 leaves "✻ Waiting for 1 background agent to finish" in
        # the transcript, then prints the finished agent, the reply and a new
        # end-of-turn summary below it. So, like the raw path's recency guard,
        # honour only the LAST wait line in the bottom region, and only while
        # no response row (⏺/●) or end-of-turn summary sits below it. Rows
        # below the input box (footer, agent panel, own-line effort footer) are
        # not conversation and are not checked for response rows.
        #
        # With several background agents, 2.1.348 prints NO new wait line when
        # one of them finishes: "● Agent … finished" and the reply land below
        # the original "Waiting for 2 background agents" line while the other
        # agent still runs (real captures in TestScreenStaleBackgroundWaitLine).
        # The agent panel below the box still lists that agent, so a wait line
        # in the bottom region stays live while the panel shows a running
        # agent row.
        bottom_start = len(rows) - len(bottom)
        wait_idx = [
            bottom_start + i for i, ln in enumerate(bottom) if BACKGROUND_WAIT_PATTERN.search(ln)
        ]
        if wait_idx:
            last_wait = wait_idx[-1]
            end = box_top if box_top is not None and box_top > last_wait else len(rows)
            if not any(
                EXTRACTION_RESPONSE_PATTERN.match(ln) or NEW_TUI_BOX_SUMMARY_PATTERN.match(ln)
                for ln in rows[last_wait + 1 : end]
            ):
                return TerminalStatus.PROCESSING
            if boxed_rows and any(
                BACKGROUND_AGENT_PANEL_ROW_PATTERN.match(ln) for ln in rows[boxed_rows[-1] + 1 :]
            ):
                return TerminalStatus.PROCESSING

        if box_top is not None:
            # No spinner is drawn while text streams; see NEW_TUI_BOX_SUMMARY_PATTERN.
            if self._turn_still_in_flight("screen", rows[:box_top]):
                return TerminalStatus.PROCESSING
            if re.search(
                GET_STATUS_COMPLETION_PATTERN, joined
            ) or EXTRACTION_RESPONSE_PATTERN.search(joined):
                return TerminalStatus.COMPLETED
            return TerminalStatus.IDLE

        return TerminalStatus.UNKNOWN

    @property
    def paste_submit_delay(self) -> float:
        # The newest Claude Code Ink TUI needs noticeably longer than the 0.3s
        # default to settle a bracketed paste before an Enter counts as "submit"
        # rather than a literal newline; a too-early Enter is swallowed and the
        # message sits unsubmitted in the prompt box (observed on Claude Code with
        # the "/effort" + shift+tab bypass UI). 2.0s is conservative.
        return 2.0

    @property
    def accepts_input_while_processing(self) -> bool:
        """Claude Code's Ink TUI buffers pasted input during processing.

        Only true after initialization completes — during startup the REPL
        isn't ready to accept input even though get_status() sees PROCESSING.
        """
        return self._initialized

    @property
    def blocks_orchestrated_input_while_waiting_user_answer(self) -> bool:
        """Claude Code's Ink Select/choice dialogs consume pasted text as the answer.

        initialize() now succeeds (rather than timing out) when startup lands on a
        recognized choice-prompt, classifying it WAITING_USER_ANSWER instead of
        tearing the session down (see the WAITING_USER_ANSWER acceptance in
        initialize() above). Without this override, the deferred-init path
        (_schedule_deferred_init -> dispatch_input(initial_message)) would proceed
        straight through dispatch_input's guard (services/terminal_service.py;
        send_input is a thin wrapper over it) — which
        only fires when this property is True — and paste the assigned task text
        plus Enter into the live widget, auto-confirming whichever option happens
        to be highlighted. That is exactly the "auto-answer a prompt a human should
        see" behavior issue #538 deliberately rejected; pre-#539 the same scenario
        at least ended in a clean teardown + notification rather than a silent
        wrong answer. Opting in here (matching antigravity_cli/hermes) makes
        send_input raise TerminalInputBlockedError instead, so
        _schedule_deferred_init's existing WAITING_USER_ANSWER handling leaves the
        worker alive for answer_user_prompt rather than auto-pasting into it.
        """
        return True

    def shows_user_answer_dialog(self, pane_text: str) -> bool:
        """Whether a fresh pane read ends in a dialog that would swallow a paste (#896).

        Runs the buffer path's detection rather than ``get_status_from_screen``:
        it is the only one that knows the plan-approval dialog (#405), and its
        6-line footer window is the tighter of the two against agent prose that
        merely quotes a footer. A rendered pane pads the rows under the TUI with
        blanks, which the buffer path never sees, so they are dropped first to
        keep the footer inside that window. The shared helper then drops a named
        session's rule and the padding above it. Trust, bypass and model-upgrade
        dialogs stay excluded, as in ``get_status``: ``initialize`` answers those.
        """
        clean = strip_terminal_escapes(pane_text).rstrip()
        if not clean:
            return False
        return self._user_answer_dialog_at_bottom(clean)

    def mark_input_received(self) -> None:
        """Capture content-based snapshots for the staleness guard (issue #407).

        Uses tail-hash instead of raw length because the tmux sliding window
        is not monotonically growing.
        """
        output = get_backend().get_history(self.session_name, self.window_name) or ""
        self._snapshot_tail_hash = self._tail_hash(output, self._TAIL_HASH_LINES)
        self._snapshot_last_response = self._extract_last_response_text(output)
        clean = self._strip_effort_footer_lines(re.sub(ANSI_CODE_PATTERN, "", output))
        self._snapshot_response_count = len(list(re.finditer(r"[⏺●]\s+", clean)))
        self._input_generation += 1
        self._turn_gate_frames.clear()
        super().mark_input_received()

    def get_idle_pattern_for_log(self) -> str:
        """Return Claude Code IDLE prompt pattern for log files."""
        return IDLE_PROMPT_PATTERN_LOG

    # Start-of-line idle prompt for extraction: ❯ or > at the beginning of a line
    # (after optional ANSI codes).  Mid-line ">" in Java generics, git diffs, HTML
    # etc. must NOT trigger the stop condition.
    _SOL_IDLE_RE = re.compile(r"^\s*(?:\x1b\[[0-9;]*m)*[>❯](?:\x1b\[[0-9;]*m)*[\s\xa0]")

    batches_inbox_messages = True

    # The boxed input prompt's rail (the "────" lines above and below ❯).
    _COMPOSER_RAIL_RE = re.compile(r"─{8,}")
    # The prompt row inside the box: the glyph, then a space / NBSP (the TUI
    # renders "❯\xa0"), then the first row of the text; or the bare glyph.
    # The indent before the text is possessive: ``.*`` would take any blanks it
    # gave back, so splitting them differently can never change the match.
    _COMPOSER_PROMPT_RE = re.compile(r"^[ \t]*[>❯](?:[ \t\xa0]++(.*)|[ \t\xa0]*)$")
    # Placeholder the empty box shows: ❯ Try "fix typecheck errors". Without colours a
    # one-line draft that is exactly Try "..." looks the same, and reads as empty too.
    _COMPOSER_PLACEHOLDER_RE = re.compile(r'^Try "[^"]*"$')

    def extract_current_composer(self, rendered_pane: str) -> Optional[str]:
        """Return the text sitting unsubmitted in the boxed ❯ prompt, if the box is on screen.

        Issue #78 (PR #1004 review, P2-1): the inbox recovery can only send the
        bare Enter that submits a paste whose Enter was swallowed when the
        provider can read its own composer; without this method claude_code
        had no recovery at all and the next inbox message was pasted on top of
        the first ({MSG1}{MSG2}).

        The composer is everything between the box's two rails: the ❯ row
        (minus the glyph) plus the indented continuation rows a wrapped or
        multi-line paste occupies (real captures: fixtures/COMPOSER_FIXTURES.md).
        Transcript echoes of earlier prompts sit ABOVE the top rail and are
        never included. Returns "" for an empty box (bare ❯ or the
        ``Try "..."`` placeholder) and None when no box is on screen -- a
        mid-turn frame has no composer to read, and guessing one from
        transcript text is exactly what ``_message_visible_in_box`` forbids.

        Also None for an AskUserQuestion in a named session with the cursor on
        "Chat about this" (#1502): the session-name rule under the dialog makes
        that row look boxed. The dialog check alone is not enough, because it is
        also True for a draft that quotes a dialog footer. The input box carries
        the session name on its top rail, not on the bottom one.
        """
        rows = rendered_pane.splitlines()
        rails = [index for index, row in enumerate(rows) if self._COMPOSER_RAIL_RE.search(row)]
        if len(rails) < 2:
            return None
        top, bottom = rails[-2], rails[-1]
        if _SESSION_NAME_RULE_PATTERN.match(rows[bottom]) and self.shows_user_answer_dialog(
            rendered_pane
        ):
            return None
        body = rows[top + 1 : bottom]
        prompt_index = next((index for index, row in enumerate(body) if row.strip()), None)
        # The ❯ row must sit right under the top rail (one blank row tolerated,
        # as in NEW_TUI_BOX_PATTERN); anything else between two rails is not
        # the input box.
        if prompt_index is None or prompt_index > 1:
            return None
        match = self._COMPOSER_PROMPT_RE.match(body[prompt_index])
        if match is None:
            return None
        first = (match.group(1) or "").strip()
        if self._COMPOSER_PLACEHOLDER_RE.match(first):
            first = ""
        continuation = [row.strip() for row in body[prompt_index + 1 :] if row.strip()]
        token = re.fullmatch(r"\[Pasted text #\d+ \+(\d+) lines\]", first)
        if token and not continuation:
            return ComposerPasteToken(first, int(token.group(1)), "newlines")
        return "\n".join([first] + continuation).strip()

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Extract Claude's final response message using the ⏺/● response marker."""
        # Find all matches of the response pattern (legacy ⏺ or newest-TUI ●).
        matches = list(re.finditer(EXTRACTION_RESPONSE_PATTERN, script_output))

        if not matches:
            raise ValueError("No Claude Code response found - no ⏺/● pattern detected")

        # Get the last match (final answer)
        last_match = matches[-1]
        start_pos = last_match.end()

        # Extract everything after the last marker until:
        # 1. A start-of-line idle prompt (❯ or >) — the definitive boundary
        # 2. A separator line (the box border above the input prompt)
        # 3. A completion stat line ("✻ Sautéed for 14s" / "✻ Worked for 3s") —
        #    the newest TUI renders this between the response and the prompt box.
        # Using start-of-line anchor avoids false stops on ">" inside
        # response content (Java generics, git diffs, HTML tags, etc.).
        remaining_text = script_output[start_pos:]

        # Split by lines and extract response
        lines = remaining_text.split("\n")
        response_lines = []

        for line in lines:
            clean_line = re.sub(ANSI_CODE_PATTERN, "", line).strip()
            if self._SOL_IDLE_RE.match(line):
                break
            # Match full-width Claude UI separator (20+ U+2500 dashes spanning the line).
            # Table borders also contain ──── runs but always pair with other box-drawing
            # chars (corners, intersections U+2501-U+257F). Claude's separator uses only
            # U+2500 dashes plus optional text — no other box-drawing chars present.
            if re.search(r"─{20,}", clean_line) and not re.search("[━-╿]", clean_line):
                break
            if re.search(COMPLETION_SUMMARY_PATTERN, clean_line):
                break
            # GH #459 follow-up: the exclusion lookahead in
            # EXTRACTION_RESPONSE_PATTERN stops the own-line effort footer from
            # being mistaken for a SECOND response marker, but does nothing
            # about the footer's own text once collection has started from an
            # earlier, real marker — that footer line would otherwise be
            # appended verbatim as trailing garbage on the extracted answer.
            # clean_line is already ANSI-stripped, so this matches on the
            # footer's plain-text shape regardless of surrounding SGR codes.
            if EFFORT_FOOTER_LINE_PATTERN.match(clean_line):
                break

            response_lines.append(clean_line)

        if not response_lines or not any(line.strip() for line in response_lines):
            raise ValueError("Empty Claude Code response - no content found after ⏺/●")

        # Join lines and clean up
        final_answer = "\n".join(response_lines).strip()
        # Remove ANSI codes from the final message
        final_answer = re.sub(ANSI_CODE_PATTERN, "", final_answer)
        return final_answer.strip()

    def exit_cli(self) -> str:
        """Get the command to exit Claude Code."""
        return "/exit"

    def cleanup(self) -> None:
        """Clean up Claude Code provider."""
        self._initialized = False
        if self._messaging_socket_path:
            try:
                self._messaging_socket_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove Claude Code socket: %s", exc)
            self._messaging_socket_path = None
        # Remove temp files created during initialization
        tmp_dir = CAO_HOME_DIR / "tmp"
        for suffix in (".prompt", ".mcp.json"):
            tmp_file = tmp_dir / f"{self.terminal_id}{suffix}"
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
